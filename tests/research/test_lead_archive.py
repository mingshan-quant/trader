import csv
from datetime import datetime, timezone
import gzip
import io
import json
from pathlib import Path
import subprocess
from urllib.error import HTTPError

import pytest

from ops.research.lead_sources import archive_daily as daily, collect
from ops.research.lead_sources.archive import Archive


T = 1799539200000  # 2027-01-10 UTC
DAY = daily.DAY


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(collect, 'ROOT', tmp_path)
    monkeypatch.setattr(collect, 'now', lambda: T)
    db = Archive(tmp_path / 'public.sqlite')
    yield db
    db.close()


def market(question='Will Iran reach a deal?', number=73, **kw):
    return dict(id=str(number), question=question, active=True, closed=False,
                acceptingOrders=True, outcomes='["Yes", "No"]',
                updatedAt=datetime.fromtimestamp(T/1000-60, timezone.utc).isoformat(),
                endDate=datetime.fromtimestamp(T/1000+3600, timezone.utc).isoformat(),
                bestBid=.38, bestAsk=.42, volumeNum=1274) | kw


def result(*markets):
    return {'events': [{'markets': list(markets)}]}


def table(store, cat):
    rows = next(daily.bundles(store.db, T+DAY))[1][cat]
    return list(csv.DictReader(io.StringIO(gzip.decompress(daily.encode(cat, rows)).decode())))


def test_same_topic_different_markets_are_separate_columns(store, monkeypatch):
    options = [market('Cuba declares war?', 75, volumeNum=99999),
               market('Iran tomorrow?', 76, closed=True), market(bestBid=None),
               market('Will Iran reopen?', 77, volumeNum=23)]
    changing = iter([market(), market('Will Iran join peace talks?', 82)])

    def get(url):
        assert url.startswith('https://gamma-api.polymarket.com/public-search?q=Iran&')
        return json.dumps(result(*options, next(changing))).encode(), None, T

    monkeypatch.setattr(collect, 'get', get)
    collect.odds(store, ('Iran',))
    collect.odds(store, ('Iran',))
    a, b = table(store, daily.ODDS)
    assert a['topic'] == '伊朗' and a['market_id'] == '73'
    assert a['question'] == 'Will Iran reach a deal?' and int(a['expiry_ms']) == T+3600000
    assert float(a['bid']) == .38 and float(a['ask']) == .42 and float(a['volume']) == 1274
    assert int(a['source_ms']) == T-60000 and int(a['received_ms']) == T
    assert a['failed'] == a['stale'] == '0'
    assert float(a['yes_73']) == float(b['yes_82']) == .4
    assert a['yes_82'] == b['yes_73'] == ''


def test_first_party_failure_keeps_a_row_and_honors_refusal(store, monkeypatch):
    calls = []

    def refused(url):
        calls.append(url)
        raise HTTPError(url, 403, 'no', None, None)

    monkeypatch.setattr(collect, 'get', refused)
    collect.odds(store)
    assert len(calls) == 1
    rows = table(store, daily.ODDS)
    assert {r['topic'] for r in rows} == {'以色列', '伊朗', '霍尔木兹'}
    for r in rows:
        assert r['failed'] == r['stale'] == '1'
        assert r['source_ms'] == r['bid'] == '' and int(r['received_ms']) == T


def test_missed_poll_is_not_deduplicated(store, monkeypatch):
    monkeypatch.setattr(collect, 'get', lambda url: (json.dumps(result(market())).encode(), None, T))
    collect.odds(store, ('Hormuz',))
    monkeypatch.setattr(collect, 'now', lambda: T + 300000)
    collect.odds(store, ('Hormuz',))
    assert [row['failed'] for row in table(store, daily.ODDS)] == ['1','1']


def test_relabel_legacy_without_dropping_prices(store):
    cuba = ['US x Cuba effective ceasefire continues?', 'Cuba declares state of war?']
    for key, title in enumerate([*cuba, 'Fed decision?']):
        store.add('panel.odds', 'probability', 'rate' if key == 2 else 'war',
                  T, T, key, dict(question=title, value=.24))
    assert collect.correct_topics(store) == 2
    assert collect.correct_topics(store) == 0
    rows = table(store, daily.ODDS)
    assert [x['topic'] for x in rows] == ['古巴', '古巴', 'rate']
    assert [x['question'] for x in rows[:2]] == cuba
    assert all(float(x['yes']) == .24 and not x['bid'] for x in rows)
    assert sum(k.startswith('yes_legacy') for k in rows[0]) == 3


def test_estimates_stale_and_no_wallet_address(store):
    at = T - 20*60000
    person = '0x' + 'b' * 40
    coin = dict(whales={'at': at}, loans={'at': at, 'large': [{'price': 3, 'address': person}]},
                points=[dict(kind=k, price=10, owner=person) for k in ('whale','loan','estimate')],
                interests={'binance': {'time': at}}, extras={'events': {'value': []}})
    doc = dict(generated=T, coins={'ETH': coin,'BTC': coin}, risk={'odds': [], 'news': []})
    collect.snapshots(store, json.dumps(doc), T)
    assert table(store, daily.CHAIN)[0]['stale'] == '0'
    assert table(store, daily.WHALES)[0]['stale'] == '1'
    estimates = store.db.execute("select data from observations where provider='panel.binance'").fetchall()
    assert estimates and all(json.loads(x)['label'] == '估算' and not json.loads(x)['trainable'] for x, in estimates)
    assert not store.db.execute("select 1 from observations where kind='liquidation' or instr(data,?)", (person,)).fetchall()
    assert all('estimate' not in str(x) for x in table(store, daily.CHAIN))


def test_dashboard_fetch_failure(store, monkeypatch):
    def offline(*args):
        raise TimeoutError
    monkeypatch.setattr(collect, 'get', offline)
    collect.panel(store)
    for cat in (daily.CHAIN, daily.WHALES, daily.NEWS):
        assert all(x['failed'] == x['stale'] == '1' for x in table(store, cat))


def test_daily_upload_preserves_previous_format_and_checks_readback(tmp_path, store):
    store.add('panel.odds','probability','war',T,T,'k',dict(question='Cuba war?',value=.43))
    files = {'README.md': b'old', '汇总.csv': b'unchanged'}
    writes = []
    corrupt = False

    def run(cmd, **kwargs):
        assert cmd[0] == 'rclone' and 'drive.file' in cmd
        if cmd[1] == 'lsjson':
            response = json.dumps([dict(Path=k, Hashes={'md5':daily.md5(v)}) for k,v in files.items()]).encode()
        elif cmd[1] == 'cat':
            response = files[cmd[2].split(':',1)[1]] + (b'x' if corrupt and cmd[2].endswith('.gz') else b'')
        else:
            assert cmd[1]=='copyto' and cmd[3].startswith('test:按来源时刻/')
            name = cmd[3].split(':',1)[1]
            data = Path(cmd[2]).read_bytes()
            if name in files:
                assert name.endswith('汇总.csv') and data.startswith(files[name])
            writes.append(name)
            files[name] = data
            response = b''
        return subprocess.CompletedProcess(cmd, 0, response, b'')

    drive = daily.Drive('test', runner=run)
    out = tmp_path / 'new'
    for _ in range(2):
        daily.run(store.db, out, T+DAY, drive)
    assert len(writes) == 3
    assert files['README.md'] == b'old' and files['汇总.csv'] == b'unchanged'
    corrupt = True
    with pytest.raises(ValueError, match='MD5'):
        daily.run(store.db, out, T+8*DAY, drive, prune=True)
    assert list(out.rglob('*.csv.gz'))


def test_only_real_fills_for_training(store):
    from ops.research.lead_sources.run import SCHEDULE
    from ops.research.lead_sources.stream import packets
    assert dict(SCHEDULE)['collect.py'] == 300
    store.add('panel.okx','snapshot','ETH',T,T,1,dict(levels=[{'kind':'okx'}]))
    collect.correct_topics(store)
    assert store.last('panel.okx','estimate','ETH',T) is None
    assert store.last('panel.okx','snapshot','ETH',T) is None
    assert json.loads(store.db.execute("select data from observations").fetchone()[0])['label'] == '估算'
    event=dict(e='forceOrder',o=dict(s='ETHUSDT',T=T,S='BUY',p='11',q='1',ap='12',z='1',X='FILLED'))
    kind,symbol,at,key,fields=next(packets('binance',event,T))
    store.add('binance',kind,symbol,at,T,key,fields)
    assert store.last('binance','liquidation',symbol,T)['data']['avg_fill_px']=='12'
    assert store.last('bybit','liquidation',symbol,T) is None
    assert not list(daily.bundles(store.db,T+DAY))


def test_stale_quote_kept_without_training(store, monkeypatch):
    t=T-100*60000
    old=market(updatedAt=datetime.fromtimestamp(t/1000,timezone.utc).isoformat())
    monkeypatch.setattr(collect,'get',lambda url: (json.dumps(result(old)).encode(),None,T))
    collect.odds(store,('Iran',))
    row,=table(store,daily.ODDS)
    assert row['stale']=='1' and row['failed']=='0'
    assert store.last('panel.odds','probability','伊朗',T) is None


def test_real_liquidations_stay_local_until_seven_days(store):
    for provider in daily.VENUES:
        for at in (T-1,T):
            store.add(provider,'liquidation','ETH',at,at,at,dict(quantity=1))
    store.add('panel.chain','snapshot','ETH',T-1,T-1,'k',dict(levels=[]))
    assert daily.prune_liquidations(store.db,T+7*DAY) == dict.fromkeys(daily.VENUES,1)
    assert store.db.execute("select count(*) from observations").fetchone()[0] == 4
    assert set(next(daily.bundles(store.db,T+DAY))[1]) == {daily.CHAIN}


@pytest.mark.parametrize('subject,irrelevant,valid', [
    ('Iran', 'Will Iran win the World Cup?', 'Will the US launch airstrikes on Iran?'),
    ('Iran', 'Iran leadership change by Friday?', 'Iran agrees to a cease-fire by Friday?'),
    ('Israel', 'Israel drafts a new NBA striker?', 'Israel withdraws from Lebanon?'),
    ('Israel', 'Israeli striker signs a new deal?', 'Israel begins peace negotiations?'),
    ('Hormuz', 'Hormuz wins a tennis match?', 'Strait of Hormuz traffic returns to normal?'),
    ('Iran', 'Iran talks about sports?', 'US and Iran hold talks?'),
])
def test_topic_before_volume(subject, irrelevant, valid):
    high = market(irrelevant, 50, volumeNum=100000)
    low = market(valid, 55, volumeNum=1)
    assert collect.choose(result(high, low),subject,T)['market_id'] == '55'
    with pytest.raises(ValueError, match='无对应盘口'):
        collect.choose(result(high),subject,T)


def test_each_key_has_its_first_value_every_utc_day(store):
    for n, t in enumerate([T-2, T-1, T, T+1]):
        for symbol in ('BTC','ETH'):
            store.add('panel.chain','snapshot',symbol,t,t,n,dict(levels=[]))
        store.add('panel.odds','probability','Iran',t,t,n,
                  dict(market_id='73', question='Will Iran reach a deal?',value=.42))
    data = list(daily.bundles(store.db,T+DAY))
    assert len(data)==2
    for (date,group), received in zip(data,(T-2,T),strict=True):
        assert [r[2] for r in group[daily.CHAIN]] == [received,received]
        assert [r[2] for r in group[daily.ODDS]] == [received]


def test_repeated_snapshot_crosses_day(store):
    oil = dict(time=T-5000,value=73.25,source='Hyperliquid xyz',kind='oil',label='原油',ttl=5400000)
    raw = json.dumps(dict(generated=T-1000, coins={}, risk=dict(news=[],oil=oil)))
    for at in (T-1,T,T+1):
        collect.snapshots(store,raw,at)
    assert store.db.execute("SELECT count(*) FROM observations WHERE provider='panel.oil'").fetchone()[0] == 2
    for _,group in daily.bundles(store.db,T+DAY):
        rows = list(csv.DictReader(io.StringIO(gzip.decompress(daily.encode('原油',group['原油'])).decode())))
        assert len(rows)==1 and float(rows[0]['value']) == 73.25
        assert int(rows[0]['source_ms']) == T-5000
        assert rows[0]['provider']=='Hyperliquid xyz'


def test_data_starts_at_utc_midnight(store):
    t = int(datetime(2027,1,2,tzinfo=timezone.utc).timestamp()*1000)
    assert not store.add('panel.oil','quote','',t-1,t-1,'a',dict(value=70))
    assert store.add('panel.oil','quote','',t,t,'b',dict(value=70))


def test_daily_archive_runs_once_after_utc_boundary(tmp_path,monkeypatch):
    from ops.research.lead_sources import run
    monkeypatch.setattr(run, 'ROOT', tmp_path)
    calls = []

    class Job:
        def __init__(self, args, **kwargs):
            calls.append(args)

        def poll(self):
            return 0

    monkeypatch.setattr(run.subprocess,'Popen',Job)
    children = {}
    for at in (T+301000,T+304000,T+3600000):
        run.archive(children,at/1000)
    assert len(calls)==1 and calls[0][2].endswith('archive_daily.py')
    assert '--db' in calls[0] and '--out' in calls[0] and '--expire' in calls[0]
    assert '--remote' not in calls[0]
    run.archive({},(T+4800000)/1000)
    assert len(calls)==1
    run.archive({},(T+DAY+301000)/1000)
    assert len(calls)==2
