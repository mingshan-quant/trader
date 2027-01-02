"""所有输入均为合成，不连接交易所。"""
import json
from datetime import UTC, datetime
from threading import Event
from unittest.mock import Mock
import pytest
from ops.risk import beat, halt


@pytest.fixture
def lane(tmp_path,monkeypatch):
    at = int(datetime(2030,4,1,tzinfo=UTC).timestamp())
    now,ex,ft = [at-6],Mock(),Mock()
    monkeypatch.setattr("time.time",lambda: now[0])
    ex.fapiPublicGetTime.side_effect = lambda: {"serverTime":now[0]*1000}
    ex.fapiPrivateV2GetAccount.return_value = dict(multiAssetsMargin=False,totalMarginBalance="1000",
        totalWalletBalance="1000",availableBalance="1000",positions=[],ignore="forbidden")
    for call in (ex.fapiPrivateGetIncome,ex.fapiPrivateGetOpenOrders,ex.fapiPrivateGetOpenAlgoOrders,
                 ex.fapiPrivateV3GetPositionRisk,ft.status):
        call.return_value=[]
    ft.show_config.return_value=dict(state="running",dry_run=False,margin_mode="isolated")
    ft.health.side_effect=lambda: {"last_process_ts": now[0]}
    with halt.Guard(tmp_path,ex,ft) as guard:
        assert guard.step(init=True)=="initialized"
        now[0]=at
        ex.reset_mock()
        yield guard,ex,ft,now


def step(g):
    state=g.step()
    g.share(state)
    g.publisher.join(2)
    assert not g.publisher.is_alive()
    return state


def test_read_once(lane):
    g,ex,ft,now=lane
    assert step(g)=="ready"
    for call in (ex.fapiPrivateV2GetAccount,ex.fapiPrivateGetOpenOrders,ex.fapiPrivateGetOpenAlgoOrders,
                 ex.fapiPrivateV3GetPositionRisk,ft.status):
        call.assert_called_once_with()
    assert "forbidden" not in (g.root/".guard-beat").read_text()
    assert json.loads((g.root/".guard-beat").read_text())["data"]["tip"]==g.tip.read_text()
    base=day_start(g,now[0]*1000)
    g.__exit__()
    now[0]+=6
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"]="1010"
    with halt.Guard(g.root,ex,ft) as restart:
        assert step(restart)=="ready"
        assert published(restart)["days"]==[[base,base]]


def test_second_read_uses_its_own_balance(lane):
    g,ex,ft,now=lane
    b=ex.fapiPrivateV2GetAccount
    b.return_value["positions"]=[dict(symbol="A00USDT",positionAmt=".1",isolated=True)]
    ex.fapiPrivateV3GetPositionRisk.return_value=[dict(symbol="A00USDT",positionAmt=".1",positionSide="BOTH",markPrice="100",entryPrice="99.90")]
    assert step(g)=="hold"
    assert json.loads((g.root/".guard-beat").read_bytes())["data"]["positions"][0]["entryPrice"]=="99.90"
    del ex.fapiPrivateV3GetPositionRisk.return_value[0]["entryPrice"]
    now[0]+=6
    b.side_effect=[dict(b.return_value,totalMarginBalance="750",availableBalance="3",positions=[]),
                   dict(b.return_value,availableBalance="999")]
    assert step(g)=="hold" and b.call_count==3
    report=json.loads((g.root/".guard-beat").read_bytes())["data"]
    assert "entryPrice" not in report["positions"][0]
    assert report["balance"]["availableBalance"]=="999" and report["until"]==0


def test_no_publish_cannot_block_halt(lane,monkeypatch):
    g,ex,ft,now=lane
    monkeypatch.setattr(beat,"replace_file",Mock(side_effect=OSError))
    assert step(g)=="ready" and not (g.root/".guard-beat").exists()
    now[0]+=6
    ft.status.return_value=[{"trade_id":1}]
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"]="799"
    assert step(g)=="halt" and ft.forceexit.called and (g.root/"halt").exists()


def test_same_beat_weight_before_key_check(lane,monkeypatch):
    g,ex,ft,now=lane
    ex.last_request_url="https://fapi.binance.com/fapi/v3/positionRisk"
    ex.last_response_headers={"Date":"Mon, 01 Apr 2030 00:00:00 GMT","X-MBX-USED-WEIGHT-1M":"147",
                              "X-other":"forbidden"}
    def check():
        ex.last_request_url="https://api.binance.com/sapi/v1"
        ex.last_response_headers={"X-MBX-USED-WEIGHT-1M":"42"}
        return True
    monkeypatch.setattr(g,"key_allowed",check)
    assert step(g)=="ready"
    filename=g.root/".guard-beat"
    raw=filename.read_text()
    assert "forbidden" not in raw
    assert json.loads(raw)["data"]["balance"]["meter"]==[now[0]*1000,{"x-mbx-used-weight-1m":147}]
    now[0]+=6
    assert step(g)=="ready" and "meter" not in json.loads(filename.read_bytes())["data"]["balance"]


@pytest.mark.parametrize("case",["前日才读","晚了12秒","当天已经续账"])
def test_no_invented_day(lane,case):
    g,ex,ft,now=lane
    if case=="前日才读":
        ex.fapiPublicGetTime.side_effect=[{"serverTime":now[0]*1000-1},{"serverTime":now[0]*1000+1}]
    if case=="晚了12秒": now[0]+=12
    if case=="当天已经续账":
        assert g.step()=="ready"
        now[0]+=6
    assert step(g)=="ready"
    assert published(g) is None


def test_stalled_handoff_never_delays_exit(lane,monkeypatch):
    g,ex,ft,now=lane
    entered,release=Event(),Event()
    def stalled(*args):
        entered.set()
        release.wait(3)
    monkeypatch.setattr(beat,"replace_file",stalled)
    try:
        g.share(g.step())
        thread=g.publisher
        assert entered.wait(1) and thread.is_alive()
        now[0]+=6
        ft.status.return_value=[{"trade_id":1}]
        ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"]="799"
        result=g.step()
        g.share(result)
        assert result=="halt" and (g.root/"halt").exists() and ft.forceexit.called
        assert thread is g.publisher and thread.is_alive()
    finally:
        release.set()
        g.publisher.join(2)


def published(g):
    row=json.loads((g.root/".guard-beat").read_bytes())["data"]
    assert row["tip"]==g.tip.read_text()
    return row["balance"]["daily"]


def day_start(g,start):
    base=dict(ms=start,sure=True,value="1",born=start-6000)
    assert published(g)==dict(days=[[base,base]],now=base)
    return base


def test_daily_recovery(lane):
    g,ex,ft,now=lane
    start=now[0]*1000
    assert step(g)=="ready"
    base=day_start(g,start)
    account=ex.fapiPrivateV2GetAccount.return_value
    account["totalMarginBalance"]="980"
    now[0]+=6
    step(g)
    now[0]+=6
    account["totalMarginBalance"]="1000"
    g.__exit__()
    with halt.Guard(g.root,ex,ft) as resumed:
        assert step(resumed)=="ready"
        assert published(resumed)==dict(days=[[base,dict(base,ms=start+6000,value="49/50")]],
                                        now=dict(base,ms=start+12000))


def test_daily_transfer(lane):
    g,ex,_,now=lane
    start=now[0]*1000
    step(g)
    for i,(amt,wallet) in enumerate([("-500","500"),("500","1000")],1):
        now[0]+=6
        ex.fapiPrivateGetIncome.return_value=[dict(asset="USDT",incomeType="TRANSFER",tranId=i,
                                                  time=now[0]*1000-1000,income=amt)]
        ex.fapiPrivateV2GetAccount.return_value.update(totalWalletBalance=wallet,totalMarginBalance=wallet)
        step(g)
        day=published(g)
        assert day["days"][0][1]["ms"]==start and day["now"]["value"]=="1"


@pytest.mark.parametrize("cause",["跨界采样","缺拍","间隔","摘要","划转待核","写不进"])
def test_daily_unknown(lane,monkeypatch,cause):
    g,ex,ft,now=lane
    start=now[0]*1000
    if cause=="跨界采样":
        ex.fapiPublicGetTime.side_effect=[{"serverTime":start-1},{"serverTime":start+1}]
    step(g)
    ex.fapiPublicGetTime.side_effect=lambda: {"serverTime":now[0]*1000}
    if cause in ("缺拍","写不进"):
        now[0]+=6
        if cause=="缺拍":
            g.step()
        else:
            with monkeypatch.context() as m:
                m.setattr(beat,"replace_file",Mock(side_effect=OSError))
                assert step(g)=="ready"
                beat.replace_file.assert_called_once()
    if cause=="摘要": (g.root/".guard-beat").write_text("{}")
    if cause=="划转待核":
        ex.fapiPrivateGetIncome.return_value=[dict(asset="USDT",incomeType="INTERNAL_TRANSFER",
                                                   tranId=1,time=start+5000,income="-500")]
        ex.fapiPrivateV2GetAccount.return_value.update(totalWalletBalance="500",totalMarginBalance="500")
    now[0]+=12 if cause=="间隔" else 6
    for _ in range(2):
        step(g)
        assert published(g) is None
        now[0]+=6
    if cause in ("缺拍","写不进"):
        ft.status.return_value=[{"trade_id":1}]
        ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"]="799"
        assert step(g)=="halt" and (g.root/"halt").exists() and ft.forceexit.called


def test_prior_balance(lane):
    from email.utils import formatdate

    g, ex, _, now = lane
    step(g)
    before = published(g)
    now[0] += 6
    ex.last_request_url = "https://fapi.binance.com/fapi/v3/positionRisk"
    ex.last_response_headers = {"Date": formatdate(now[0]+1, usegmt=True), "X-MBX-USED-WEIGHT-1M": "12"}
    pos = dict(symbol="A00USDT", positionAmt="0.2", isolated=True)
    acc = ex.fapiPrivateV2GetAccount.return_value
    acc.update(positions=[pos], totalWalletBalance="999.996", totalMarginBalance="988")
    ex.fapiPrivateV3GetPositionRisk.return_value = [pos]
    step(g)
    record = beat._last(g.root, g.tip.read_text())
    record["balance"]["day_wait"] = dict(day=before, wallet="1000")
    beat.save(g.root/".guard-beat", record)
    ex.fapiPrivateGetIncome.return_value = [dict(asset="USDT", symbol="A00USDT", tranId=1,
        incomeType="COMMISSION", time=now[0]*1000+286, income="-.004")]
    now[0] += 6
    acc["totalMarginBalance"] = "1000.196"
    step(g)
    day = published(g)
    if not day or day["days"][-1][1]["value"] != "247/250":
        pytest.fail("记录不符", pytrace=False)


@pytest.mark.parametrize("case", ["单笔", "低点", "缺回执", "无时刻", "混合"])
def test_daily_sample(lane, case):
    from email.utils import formatdate
    from fractions import Fraction

    g, ex, _, now = lane
    assert step(g) == "ready"
    base = published(g)["now"]
    now[0] += 6
    ms = now[0]*1000 + 286
    ex.last_request_url = "https://fapi.binance.com/fapi/v3/positionRisk"
    if case != "无时刻":
        ex.last_response_headers = {"Date": formatdate(now[0]+1, usegmt=True), "X-MBX-USED-WEIGHT-1M": "12"}
    pos = dict(symbol="A00USDT", positionAmt="0.2", isolated=True)
    account = ex.fapiPrivateV2GetAccount.return_value
    account.update(positions=[pos], totalWalletBalance="999.996",
                   totalMarginBalance="988" if case == "低点" else "1000.196")
    ex.fapiPrivateV3GetPositionRisk.return_value = [pos]
    assert step(g) == "hold" and published(g) is None
    fee = dict(asset="USDT", symbol="A00USDT", tranId=1, incomeType="COMMISSION", time=ms, income="-.004")
    bills = [] if case == "缺回执" else [fee]
    if case == "混合":
        bills.extend([dict(fee, tranId=2, incomeType="FUNDING_FEE", income="-.003"),
                      dict(fee, tranId=3, incomeType="TRANSFER", income=".003")])
    ex.fapiPrivateGetIncome.return_value = bills
    now[0] += 6
    account["totalMarginBalance"] = "1000.196"
    step(g)
    day = published(g)
    if case in ("单笔", "低点"):
        low = dict(base, ms=ms, value="247/250") if case == "低点" else base
        assert day["days"] == [[base, low]]
        assert Fraction(day["now"]["value"]) == Fraction(1000196, 1000000)
    else:
        assert day is None


def test_grant_cycle(lane, monkeypatch):
    import fcntl
    g, _, _, now = lane
    journal, writer = g.root / "journal.ndjson", g.root / ".writer"
    def held(reader):
        try: fcntl.flock(reader, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError: return True
        fcntl.flock(reader, fcntl.LOCK_UN)
        return False
    assert step(g) == "ready"
    prior = writer.read_bytes()
    with journal.open("rb") as first:
        assert held(first)
        now[0] += 6
        with monkeypatch.context() as m:
            m.setattr(g.writer, "truncate", Mock(side_effect=OSError))
            assert step(g) == "hold"
        assert writer.read_bytes() == prior and int(prior) > now[0]
        with journal.open("rb") as second:
            assert not held(first) and not held(second)
        now[0] += 6
        assert step(g) == "ready" and int(writer.read_bytes()) > int(prior)
        with journal.open("rb") as current:
            assert not held(first) and held(current)
            g.__exit__()
            assert not held(current)


@pytest.mark.parametrize("phase", ["busy", "write", "short"])
def test_grant_recovery(lane, monkeypatch, phase):
    import fcntl
    g, _, _, now = lane
    assert step(g) == "ready"
    now[0] += 6
    lock = fcntl.flock
    def acquire(file, mode):
        if getattr(file, "name", None) == str(g.root / "journal.ndjson"):
            assert mode & fcntl.LOCK_NB
            raise BlockingIOError
        return lock(file, mode)
    with monkeypatch.context() as m:
        if phase == "busy": m.setattr(fcntl, "flock", acquire)
        elif phase == "short": m.setattr(g.writer, "write", Mock(return_value=0))
        else: m.setattr(g.writer, "write", Mock(side_effect=OSError))
        assert step(g) == "hold"
    assert not (g.root / ".writer").read_bytes()
    with (g.root / "journal.ndjson").open("rb") as reader:
        lock(reader, fcntl.LOCK_SH | fcntl.LOCK_NB)
    now[0] += 6
    assert step(g) == "ready"


@pytest.mark.parametrize("why", ["未核", "余额读不到", "超额退单", "部分成交"])
def test_defend_even_if_no_entry(lane, why):
    g, ex, ft, _ = lane
    buy = dict(symbol="A00USDT", side="BUY", orderId=17, type="LIMIT", timeInForce="GTX",
               reduceOnly=False, status="PARTIALLY_FILLED", price="100", origQty=".1", executedQty=".02")
    sell = dict(symbol="A00USDT", type="MARKET", side="SELL", orderId=31, reduceOnly=True,
                status="NEW", origQty=".01", executedQty=".02" if why == "超额退单" else "0")
    config = json.loads(halt.Path("user_data/config-production.public.json").read_text())
    tag = next(iter(config["撤下"]))
    ft.show_config.return_value["strategy"] = config["strategy"]
    ft.status.return_value = [dict(pair="A00/USDT:USDT", amount=".02", trade_id=1, is_short=False,
                                   leverage=config.get("逐笔止损", {}).get(tag, {}).get("杠杆", 1),
                                   enter_tag=tag, orders=[dict(order_id="17", is_open=True)])]
    ex.fapiPrivateGetOpenOrders.return_value = [buy, sell]
    held = dict(symbol="A00USDT", positionAmt=".02", positionSide="BOTH", markPrice="100")
    ex.fapiPrivateV3GetPositionRisk.return_value = [held]
    balance = ex.fapiPrivateV2GetAccount
    balance.return_value["positions"] = [dict(symbol="A00USDT", positionAmt=".02", isolated=True)]
    if why == "未核": (g.root/"continuity").touch()
    if why == "余额读不到": balance.side_effect = TimeoutError
    assert step(g) == "hold"
    data = json.loads((g.root/".guard-beat").read_text())["data"]
    assert not data["until"] and not data["stops"]
    assert data["positions"] == [held]
    assert data["orders"] == [buy, sell]
    assert data["trades"] == ft.status.return_value


def test_beat_hands_over_only_configured_tags(lane, monkeypatch):
    g, ex, ft, now = lane
    config = json.loads(halt.Path("user_data/config-production.public.json").read_text())
    config["撤下"] = {"合成": {"天": 0}}
    read = halt.Path.read_text
    monkeypatch.setattr(halt.Path, "read_text", lambda p, *a, **kw: json.dumps(config)
                        if p.name in ("config-production.public.json", "config.json") else read(p, *a, **kw))
    ft.status.return_value = [dict(trade_id=i, strategy=config["strategy"], enter_tag=tag, orders=[])
                              for i, tag in enumerate(("合成", "未登记"), 1)]
    g.__exit__()
    with halt.Guard(g.root, ex, ft) as restarted:
        now[0] += 6
        assert step(restarted) == "hold"
        rows = json.loads((g.root/".guard-beat").read_text())["data"]["trades"]
        assert rows[0].get("enter_tag") == "合成" and "enter_tag" not in rows[1]
