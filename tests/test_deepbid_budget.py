"""全部是合成计数和文件。无交易所、行情或交易账户。"""
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
import json
from pathlib import Path
import subprocess
import sys

import pytest

from user_data.deepbid_budget import Budget, limits, need, shape


W = "x-mbx-used-weight-1m"
O = "x-mbx-order-count-10s"
M = "x-mbx-order-count-1m"
AT = datetime(2040, 1, 2, 3, 4, 5, tzinfo=UTC)
RULES = [
    dict(rateLimitType="REQUEST_WEIGHT", interval="MINUTE", intervalNum=1, limit=100),
    dict(rateLimitType="ORDERS", interval="SECOND", intervalNum=10, limit=20),
    dict(rateLimitType="ORDERS", interval="MINUTE", intervalNum=1, limit=60)]
PARAMS = dict(limit=1000, symbol="DUMMY")
ENDPOINT = ("fapi", "klines", PARAMS)


def packet(t=AT, w=95):
    return {"Date":format_datetime(t), W.upper():str(w), O:"11", M:"35"}


def plan(t=AT):
    pending = {"guard":{W:1,O:0,M:0}, "freqtrade":{W:1,O:5,M:10}}
    return dict(at=int(t.timestamp()*1000), owners=list(pending), pending=pending, rateLimits=RULES,
                costs={"klines":{shape(PARAMS):{W:3}}})


def fixture_budget(root, clock):
    """这些边界用例注入可调整的预留量，不给交易模块装测试清单。"""
    def load(service):
        p = json.loads((Path(root)/".budget-plan.json").read_bytes())[service]
        owners,queued,caps = p["owners"],p["pending"],limits(p["rateLimits"])
        need({"guard","freqtrade"}<=set(owners)==set(queued) and len(owners)==len(queued))
        need(all(set(row)==set(caps) and all(type(v) is int and v>=0 for v in row.values()) for row in queued.values()))
        return dict(p,limits=caps,reserve={k:sum(row[k] for row in queued.values()) for k in caps})
    return Budget(root, clock, load, None)


def install(folder, p):
    (folder/".budget-plan.json").write_text(json.dumps({"fapi":p}))


def test_no_probe_or_unknown_cost(tmp_path):
    b = fixture_budget(tmp_path, lambda:AT)
    assert not b.reserve(*ENDPOINT)
    install(tmp_path,plan())
    assert not b.reserve(*ENDPOINT)  # 只有 limit 不能发。
    assert not b.observe("fapi",200,{"Date":format_datetime(AT), "limit":"100"})
    assert not b.reserve(*ENDPOINT)
    assert b.observe("fapi",200,packet())
    assert not b.reserve("fapi","klines",dict(PARAMS,limit=1500))
    assert not b.reserve("fapi","order",{})
    assert b.reserve(*ENDPOINT)


@pytest.mark.parametrize("why", ["guard", "少进程", "少窗口", "重复窗口", "缺成本", "时刻", "伪整数"])
def test_no_owner_or_bad_plan(tmp_path,why):
    b = fixture_budget(tmp_path, lambda:AT)
    p = plan()
    if why == "guard":
        del p["pending"]["guard"]
        p["owners"].remove("guard")
    if why == "少进程": p["owners"].append("replay")
    if why == "少窗口": p["pending"]["freqtrade"].pop(O)
    if why == "重复窗口": p["rateLimits"] = RULES + [RULES[1]]
    if why == "缺成本": p["costs"].clear()
    if why == "时刻": p["at"] -= 13000
    if why == "伪整数": p["pending"]["guard"][W] = True
    install(tmp_path,p)
    b.observe("fapi",200,packet())
    assert not b.reserve(*ENDPOINT)


def test_two_processes_one_last_request_and_restart(tmp_path):
    install(tmp_path,plan())
    b = fixture_budget(tmp_path, lambda:AT)
    b.observe("fapi",200,packet())
    # CI 在候选目录执行主线用例，子进程也要读取同一份夹具。
    code = """import sys
sys.path.insert(0, sys.argv[3])
from test_deepbid_budget import fixture_budget
from datetime import datetime
b = fixture_budget(sys.argv[1],lambda:datetime.fromisoformat(sys.argv[2]))
input()
print(b.reserve("fapi","klines",dict(limit=1000,symbol="DUMMY")) or "")
"""
    jobs = [subprocess.Popen([sys.executable,"-B","-c",code,str(tmp_path), AT.isoformat(), str(Path(__file__).resolve().parent)],
                             stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True) for _ in range(2)]
    for job in jobs:
        job.stdin.write("go\\n")
        job.stdin.flush()
    tickets = [job.communicate(timeout=10)[0].strip() for job in jobs]
    assert all(p.returncode==0 for p in jobs)
    ticket, = [v for v in tickets if v]
    assert b.snapshot()[1] == {W:5,O:5,M:10}
    assert not b.reserve(*ENDPOINT)
    b.finish(ticket,200,packet(w=98))
    assert b.snapshot()[1][W]==2
    assert not b.reserve(*ENDPOINT)


def test_delayed_header_cannot_lower_meter_and_timestamp_cannot_cross_window(tmp_path):
    now = [AT]
    b = Budget(tmp_path,lambda:now[0],lambda _:dict(plan(now[0]),limits=limits(RULES),reserve={W:2,O:5,M:10}),lambda *_:{W:3})
    assert b.observe("fapi",200,packet(w=97))
    assert b.observe("fapi",200,packet(t=AT-timedelta(seconds=1),w=2))
    assert not b.reserve(*ENDPOINT)
    now[0] += timedelta(seconds=6)
    with pytest.raises(ValueError):
        b.snapshot()
    # 同一权重窗口内订单已换窗。读账户计数仍仅核本次 GET 的请求权重。
    assert not b.reserve(*ENDPOINT)
    now[0] += timedelta(minutes=1)
    assert not b.reserve(*ENDPOINT)
    assert b.observe("fapi",200,{"Date":format_datetime(now[0]),W:"3"})
    assert b.reserve("fapi","rateLimit/order",{})
    with pytest.raises(ValueError):
        b.snapshot()


@pytest.mark.parametrize("status", [None, 200, 500])
def test_ambiguous_debit_not_refunded(tmp_path,status):
    install(tmp_path,plan())
    b = fixture_budget(tmp_path,lambda:AT)
    b.observe("fapi",200,packet())
    b.finish(b.reserve(*ENDPOINT),status,{})
    assert not fixture_budget(tmp_path,lambda:AT).reserve(*ENDPOINT)


def test_archive_is_not_fapi_and_retry_survives_restart(tmp_path):
    now = [AT]
    b = fixture_budget(tmp_path,lambda:now[0])
    archive = ("archive","archive",{})
    # 没有交易接口证据时允许按原限速读公共归档，交易接口仍不可用。
    b.finish(b.reserve(*archive),200,{})
    assert not b.reserve(*ENDPOINT)
    install(tmp_path,plan())
    b.observe("fapi",200,packet(w=20))
    b.finish(b.reserve(*ENDPOINT),429,{"Retry-After":"30"})
    assert not fixture_budget(tmp_path,lambda:AT).reserve(*ENDPOINT)
    b.finish(b.reserve(*archive),403,{})
    now[0] += timedelta(seconds=31)
    install(tmp_path,plan(now[0]))
    b.observe("fapi",200,packet(t=now[0],w=20))
    assert b.reserve(*ENDPOINT) and not b.reserve(*archive)


def test_unchanged_counter_cannot_release_another_request(tmp_path):
    install(tmp_path,plan())
    b = fixture_budget(tmp_path,lambda:AT)
    b.observe("fapi",200,packet())
    ticket = b.reserve(*ENDPOINT)
    b.finish(ticket,200,packet())  # 回执有同秒旧值，不能直接放回三单位。
    assert not b.reserve(*ENDPOINT)
    counters,required = b.snapshot()
    assert max(h[W] for _,h in counters if W in h)==95 and required[W]==5


def test_429_while_sqlite_locked_remains_blocked(tmp_path, monkeypatch):
    import sqlite3
    b = fixture_budget(tmp_path,lambda:AT)
    install(tmp_path,plan())
    b.observe("fapi",200,packet(w=20))
    ticket = b.reserve(*ENDPOINT)
    db = sqlite3.connect(b.path)
    try:
        db.execute("BEGIN IMMEDIATE")
        with monkeypatch.context() as m:
            real = sqlite3.connect
            m.setattr(sqlite3,"connect",lambda path,**kw:real(path,timeout=0))
            with pytest.raises(sqlite3.OperationalError):
                b.finish(ticket,429,{"Retry-After":"60"})
    finally:
        db.close()
    restarted = fixture_budget(tmp_path,lambda:AT)
    assert not restarted.reserve(*ENDPOINT)
    with pytest.raises(ValueError):
        restarted.snapshot()


def test_refusal_with_no_space_keeps_preallocated_latch_closed(tmp_path,monkeypatch):
    from pathlib import Path
    b = fixture_budget(tmp_path,lambda:AT)
    install(tmp_path,plan())
    b.observe("fapi",200,packet(w=20))
    ticket = b.reserve(*ENDPOINT)
    with monkeypatch.context() as m:
        def full(*args,**kwargs):
            raise OSError(28,"full")
        m.setattr(Path,"touch",full)
        with pytest.raises(OSError):
            b.finish(ticket,429,{"Retry-After":"60"})
    assert not fixture_budget(tmp_path,lambda:AT).reserve(*ENDPOINT)


@pytest.fixture
def writers_budget(tmp_path):
    now = [AT]
    writers = {"freqtrade":dict(epoch="ft",seq=11,issued=8,confirmed=5),
               "guard":dict(epoch="g",seq=9,issued=5,confirmed=4)}
    b = Budget(tmp_path, lambda:now[0],lambda _:dict(plan(now[0]),limits=limits(RULES),reserve={W:2,O:5,M:10}),
               lambda *_:{W:1}, writers=lambda _:writers)
    def beat(seconds, *,extra=None,response=True):
        now[0] = AT+timedelta(seconds=seconds)
        h = {"Date":format_datetime(now[0]),W:"40"}
        b.observe("fapi",200,h)
        ticket = b.reserve("fapi","rateLimit/order",{})
        assert ticket
        b.finish(ticket,200 if response else None,dict(h,**{W:"41"},**(extra or {})) if response else {})
    return b,writers,beat


def test_order_bound_counts_guard_and_unanswered_from_previous_window(writers_budget):
    b,rows,beat = writers_budget
    beat(0)
    with pytest.raises(ValueError): b.proof()
    rows["guard"].update(seq=10,issued=8,confirmed=6)
    rows["freqtrade"].update(seq=12,issued=10,confirmed=10)
    beat(60)  # HTTP Date 只有秒，不能证明从首拍末尾至今已满 60 秒。
    with pytest.raises(ValueError): b.proof()
    beat(61)
    seen,needed,bounds = b.proof()
    t = int(AT.timestamp()*1000)
    assert seen == [(t+61000,{W:41})] and needed == {W:3,O:5,M:10}  # 同一权重窗的 41 未再增长。
    assert bounds == {O:[t+61000,t+999,9],M:[t+61000,t+999,9]}
    with pytest.raises(ValueError): b.snapshot()
    # 下一笔发出但回执不明。新读立即计入，不能复用旧上界。
    rows["guard"].update(seq=11,issued=14)
    assert b.proof()[2][O][-1]==15
    rows["guard"].update(seq=12,issued=15)
    with pytest.raises(ValueError): b.proof()
    beat(122)
    assert b.proof()[2][O][-1]==9  # 超过最长窗口，本应确认而未确认的 9 仍不能退回。


@pytest.mark.parametrize("case",["缺守护","换写者","漏记","退号","回退","非整数","零头","多写者"])
def test_order_bound_cannot_replace_missing_coverage(writers_budget,case):
    b,rows,beat = writers_budget
    beat(0)
    g = rows["guard"]
    if case=="缺守护": del rows["guard"]
    if case=="换写者": g.update(epoch="new")
    if case=="漏记": g.update(issued=7)
    if case=="退号": g.update(seq=8)
    if case=="回退": g.update(seq=12,issued=4)
    if case=="非整数": g.update(seq=True)
    if case=="零头": g.update(seq=10,confirmed=6)
    if case=="多写者": rows["other"] = g
    beat(61)
    with pytest.raises(ValueError): b.proof()
    if case=="换写者":
        beat(122)
        assert b.proof()[2][M][-1]==4


def test_meter_priority_and_disagreement(writers_budget):
    b,_,beat = writers_budget
    beat(0)
    beat(61,extra={O:"2"})
    seen,_,bounds = b.proof()
    assert list(bounds)==[M] and any(h=={O:2} for _,h in seen)
    beat(62,extra={O:"5"})
    with pytest.raises(ValueError): b.proof()
    beat(63,extra={O:"5",M:"7"})
    assert b.proof()[2]=={}


def test_only_response_after_reading_writers_can_anchor(writers_budget):
    b,_,beat = writers_budget
    beat(0,response=False)
    beat(61)
    with pytest.raises(ValueError): b.proof()
    beat(122)
    assert b.proof()[2][O][-1]==4
    beat(127,response=False)
    with pytest.raises(ValueError): b.proof()  # 已跨 10 秒窗口，旧拍不能借权重头刷新。


def test_lost_writer_totals_do_not_drop_unanswered_orders(writers_budget):
    b,rows,beat = writers_budget
    beat(0)
    beat(61)
    assert b.proof()[2][M][-1]==4
    del rows["guard"]
    beat(62)
    rows["guard"] = dict(epoch="empty",seq=1,issued=0,confirmed=0)
    beat(63)
    beat(124)
    with pytest.raises(ValueError): b.proof()
    rows["guard"].update(seq=20,issued=8,confirmed=8)
    beat(185)
    with pytest.raises(ValueError): b.proof()
    beat(186,extra={O:"2",M:"4"})
    assert b.proof()[2]=={}  # 实际原始计数仍能独立证明。


@pytest.fixture
def funding_budget(tmp_path):
    from user_data.deepbid_budget import production_budget
    (tmp_path/"rules.json").write_text(json.dumps([AT.isoformat(),dict(symbols=[{}],rateLimits=RULES)]))
    now = [AT]
    def restart():
        return production_budget(tmp_path,lambda: now[0])
    return now,restart


FUNDING = ("fapi","fundingInfo",{})


@pytest.mark.parametrize("delay,first", [(0,301), (7.4,308)])
def test_date_only_funding_completion(funding_budget,delay,first):
    # 60 张票里只有一张收到无权重头的成功回执。保留其余 59 张，等满五分钟才放回这一张。
    now,restart = funding_budget
    b = restart()
    assert b.observe("fapi",200,packet(w=2))
    tickets = [b.reserve(*FUNDING) for _ in range(60)]
    assert all(tickets) and not b.reserve(*FUNDING)
    for t in tickets[1:]: b.finish(t,None,{})
    now[0] = AT+timedelta(seconds=delay)
    b.finish(tickets[0],200,{"Date":format_datetime(AT,usegmt=True)})
    with b.state("fapi") as s:
        assert s["seen"][W] == [int(AT.timestamp()*1000),2]
        assert list(s["funding"].values()).count(None)==59
    for seconds in (first-1,first):
        now[0] = AT+timedelta(seconds=seconds)
        b = restart()
        assert not b.reserve(*FUNDING)  # 不能靠本机钟或无计量头回执刷新权重证据。
        assert b.observe("fapi",200,packet(now[0],w=3))
        assert bool(b.reserve(*FUNDING)) == (seconds==first)
    assert not b.reserve(*FUNDING)


@pytest.mark.parametrize("status,date,other,delay", [
    (None,0,{},0), (500,0,{},0), (200,None,{},0), (200,"bad",{},0),
    (200,-1,{},0), (200,1,{},0), (200,0,{},13), (200,0,{W.upper():"bad"},0),
    (200,0,{"Retry-After":"60"},0), (429,0,{"Retry-After":"60"},0)])
def test_unconfirmed_funding_remains_charged(funding_budget,status,date,other,delay):
    now,restart = funding_budget
    b = restart()
    assert b.observe("fapi",200,packet(w=2))
    ticket = b.reserve(*FUNDING)
    now[0] += timedelta(seconds=delay)
    if date is not None:
        other = dict(other,date=date if isinstance(date,str) else format_datetime(AT+timedelta(seconds=date)))
    b.finish(ticket,status,other)
    if "Retry-After" in other: assert not restart().reserve(*FUNDING)
    now[0] += timedelta(minutes=6)
    b = restart()
    assert b.observe("fapi",200,packet(now[0],w=3))
    assert b.reserve(*FUNDING)
    with b.state("fapi") as s: assert s["funding"][ticket] is None


def test_funding_weight_header_and_other_reads_keep_original_rules(funding_budget):
    now,restart = funding_budget
    b = restart()
    assert b.observe("fapi",200,packet(w=2))
    ticket = b.reserve(*FUNDING)
    now[0] += timedelta(seconds=1)
    b.finish(ticket,200,packet(now[0],w=6))
    b.finish(b.reserve("fapi","premiumIndex",{}),200,{"Date":format_datetime(now[0])})
    with b.state("fapi") as s:
        stamp = int(now[0].timestamp()*1000)
        assert s["funding"]=={ticket:stamp+999}
        assert s["seen"][W]==[stamp,6] and s["debit"][W][1]==10


@pytest.fixture
def live_windows(tmp_path):
    from user_data.deepbid_budget import production_budget
    root = tmp_path/"deepbid"
    root.mkdir()
    rows = [dict(row,limit=n) for row,n in zip(RULES,(2400,300,1200))]
    (root/"rules.json").write_text(json.dumps([AT.isoformat(),dict(symbols=[{}],rateLimits=rows)]))
    now = [AT.replace(second=59)]
    return now,lambda strict=False:production_budget(root,lambda:now[0],require_writers=strict)


@pytest.mark.parametrize("end",["中断","超时","确认"])
def test_weight_at_second_59_survives_restart(live_windows,end):
    now,restart = live_windows
    b = restart()
    read = ("fapi","premiumIndex",{})
    b.observe("fapi",200,packet(now[0],300))
    ticket = b.reserve(*read)
    assert ticket
    if end=="超时": b.finish(ticket,None,{})
    if end=="确认": b.finish(ticket,200,packet(now[0],310))
    now[0] += timedelta(seconds=1)
    b = restart()
    b.observe("fapi",200,packet(now[0],590))
    # 590 已用 + 1800 预留 + 10 新请求刚好满。旧单没回音还有 10。
    assert bool(b.reserve(*read)) == (end=="确认")
    if end!="确认":
        now[0] += timedelta(minutes=1)
        b.observe("fapi",200,packet(now[0],580))
        b.finish(b.reserve(*read),200,packet(now[0],590))
        assert b.proof()[1][W]==1810  # 旧票仍计，新票已在本窗头中。


@pytest.mark.parametrize("unseen",[0,147,148,151,None])
def test_raw_order_counts_leave_room_for_unanswered_writes(live_windows,unseen):
    now,restart = live_windows
    b = restart(True)
    if unseen is not None:
        b.writers = lambda _:{k:dict(epoch=k,seq=200,issued=100,confirmed=100-n)
                              for k,n in (("guard",unseen//2),("freqtrade",unseen-unseen//2))}
    b.observe("fapi",200,{"Date":format_datetime(now[0]),W:"65"})
    ticket = b.reserve("fapi","rateLimit/order",{})
    b.finish(ticket,200,dict(packet(now[0],66),**{O:"3",M:"9"}))
    # 真实计数只管已入窗的单。两写者从首拍就读不到，也不能补零。
    if unseen is None or 3+150+unseen>300:
        with pytest.raises(ValueError): b.proof()
    else:
        seen,required,bounds = b.proof()
        assert not bounds and {k:v for _,h in seen for k,v in h.items()}=={W:66,O:3,M:9}
        assert required[O]==150+unseen and required[M]==600+unseen


def test_order_bound_already_includes_unanswered(writers_budget):
    b,_,beat = writers_budget
    beat(0)
    beat(61,extra={O:"2"})
    _,needed,bounds = b.proof()
    assert needed[O]==9 and needed[M]==10 and bounds[M][-1]==4


@pytest.mark.parametrize("fault",["尚未启动","记录破损","读不到"])
def test_deployed_writers_required_before_first_order_probe(live_windows,fault):
    now,restart = live_windows
    b = restart(True)
    b.observe("fapi",200,packet(now[0],60))
    if fault=="记录破损": b.writers = lambda _:{"guard":{}, "freqtrade":{}}
    if fault=="读不到":
        def denied(_): raise PermissionError
        b.writers = denied
    with pytest.raises(ValueError): b.proof()
    assert b.reserve("fapi","premiumIndex",{})  # 只读不靠写单记录


@pytest.mark.parametrize("unseen",[1,80])
def test_seen_writers_cannot_be_forgotten_by_reopening(live_windows,unseen):
    now,restart = live_windows
    b = restart()
    b.observe("fapi",200,packet(now[0],60))
    assert b.proof()[1][O]==150
    b.writers = lambda _:{k:dict(epoch=k,seq=80,issued=unseen,confirmed=0) for k in ("guard","freqtrade")}
    if unseen==1:
        assert b.proof()[1][O]==152
    else:
        with pytest.raises(ValueError): b.proof()
    with pytest.raises(ValueError): restart().proof()


def test_timeout_does_not_charge_next_confirmed_request_twice(live_windows):
    now,restart = live_windows
    b = restart()
    read = ("fapi","premiumIndex",{})
    b.observe("fapi",200,packet(now[0],300))
    b.finish(b.reserve(*read),None,{})
    b = restart()
    assert b.proof()[1][W]==610
    b.finish(b.reserve(*read),200,packet(now[0],310))
    assert b.proof()[1][W]==610  # 已用 310，另有一票仍未确认。
