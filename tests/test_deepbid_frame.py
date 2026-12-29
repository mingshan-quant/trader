"""同一拍的守护、净值账、原始回执交给已有 Feed。"""
from decimal import Decimal as D
from unittest.mock import Mock

import pytest
from test_beat import lane as lane, step
from test_deepbid_feed import env as env, AT, S, PAIR, pending
from user_data.deepbid_feed import Frame


def link(g,env):
    def receipt(tip,ms):
        return dict(tip=tip,ms=ms,exited={},limits={S:True},other={})
    frame=Frame(g.root,receipt)
    env.feed.account=frame
    env.feed.allowed=frame.permitted
    return frame


def test_same_beat(lane,env):
    g,ex,ft,now=lane
    assert step(g)=="ready"
    frame=link(g,env)
    f=env.feed
    assert f.nav(AT)==(D(1),D(1))
    b=f.plan(AT,{})[0][PAIR]
    assert f.permit(AT,b,{})
    a=frame()
    assert a.current() and a.budget(AT,{})[2:]==(D(200),D(1000))
    now[0]+=6
    assert step(g)=="ready" and not a.current()
    assert not f.permit(AT,b,{})
    g.__exit__()
    assert not frame.permitted()


@pytest.mark.parametrize("why",["过期","日初缺","净值变","错拍","回执缺","限额缺","已平缺","他仓缺","未核","指纹","写失败","主账损","全停","缺余额"])
def test_no_new_risk(lane,env,why,monkeypatch):
    g,ex,ft,now=lane
    if why=="缺余额": del ex.fapiPrivateV2GetAccount.return_value["availableBalance"]
    assert step(g)=="ready"
    frame=link(g,env)
    f=env.feed
    r=frame.receipts
    if why=="过期": now[0]+=13
    if why=="日初缺": (g.root/".deepbid-day").unlink()
    if why=="净值变":
        def changed(tip,ms):
            now[0]+=6
            step(g)
            return r(tip,ms)
        frame.receipts=changed
    if why=="错拍": frame.receipts=lambda tip,ms:r(tip,ms-1)
    if why=="回执缺": frame.receipts=Mock(side_effect=TimeoutError)
    if why in ("限额缺","已平缺","他仓缺"):
        missing={"限额缺":"limits","已平缺":"exited","他仓缺":"other"}[why]
        frame.receipts=lambda tip,ms:{k:v for k,v in r(tip,ms).items() if k!=missing}
    if why=="未核": (g.root/"continuity").touch()
    if why=="指纹": g.tip.write_text("0"*64)
    if why=="写失败":
        monkeypatch.setattr("ops.risk.beat.replace_file",Mock(side_effect=OSError))
        now[0]+=6
        assert step(g)=="ready"
    if why=="主账损": g.journal.write_bytes(b"{}")
    if why=="全停": (g.root/"halt").touch()
    assert not f.plan(AT,{})[0]


@pytest.mark.parametrize("why",["未核","缺回执","余额读不到","超额退单","日初缺","全停"])
def test_defend_even_if_no_entry(lane,env,why):
    g,ex,ft,now=lane
    b,x=pending(env)
    x.receive(b.key,"PARTIALLY_FILLED",".02",[("a",AT,".02")])
    a=env.account
    buy=dict(a.orders[0],price=str(b.price),origQty=str(b.quantity),status="PARTIALLY_FILLED",executedQty=".02")
    ft.status.return_value=[dict(a.trades[0],amount=".02",trade_id=1)]
    ex.fapiPrivateGetOpenOrders.return_value=[buy,dict(symbol=S,type="MARKET",side="SELL",orderId=31,
        reduceOnly=True,status="NEW",origQty=".01",executedQty="0")]
    ex.fapiPrivateV3GetPositionRisk.return_value=[dict(symbol=S,positionAmt=".02",positionSide="BOTH",markPrice="100")]
    ex.fapiPrivateV2GetAccount.return_value["positions"]=[dict(symbol=S,positionAmt=".02",isolated=True)]
    if why=="未核": (g.root/"continuity").touch()
    if why=="余额读不到": ex.fapiPrivateV2GetAccount.side_effect=TimeoutError
    if why=="超额退单": ex.fapiPrivateGetOpenOrders.return_value[-1]["executedQty"]=".02"
    assert step(g)=="hold"
    frame=link(g,env)
    if why=="缺回执": frame.receipts=Mock(side_effect=TimeoutError)
    if why=="日初缺": (g.root/".deepbid-day").unlink()
    if why=="全停": (g.root/"halt").touch()
    state=env.feed.state(AT,x)
    assert state["position"]==D(".02") and state["mark"]==100 and not state["covered"]
    assert state["pending"]==(None if why=="超额退单" else D(".01"))
    assert state["exited"] is None and not state["matched"] and state["halted"]==(why=="全停")
    assert not env.feed.permit(AT,b,{b.key:x})


@pytest.mark.parametrize("sold",[".02",".01",None])
def test_only_accounted_exit_releases(lane,env,sold):
    g,ex,ft,now=lane
    b,x=pending(env)
    x.receive(b.key,"CANCELED",".02",[("a",AT,".02")])
    assert step(g)=="ready"
    frame=link(g,env)
    r=frame.receipts
    frame.receipts=lambda tip,ms:dict(r(tip,ms),exited={} if sold is None else {b.key:sold})
    state=env.feed.state(AT,x)
    assert state["matched"]==(sold==".02")
    assert state["exited"]==(None if sold is None else D(sold))


def test_lost_day_allows_state_but_not_entry(lane,env,monkeypatch):
    from ops.risk import beat
    g,ex,ft,now=lane
    put=beat.replace_file
    def write(path,data):
        if path.name==".deepbid-day": raise OSError
        put(path,data)
    monkeypatch.setattr(beat,"replace_file",write)
    assert step(g)=="ready"
    frame=link(g,env)
    assert frame().nav and not frame().day and not env.feed.plan(AT,{})[0]
    with pytest.raises(ValueError): env.feed.nav(AT)


def test_day_crossed_during_read_is_unknown(lane,env):
    g,ex,ft,now=lane
    t=now[0]*1000
    ex.fapiPublicGetTime.side_effect=[dict(serverTime=t-1),dict(serverTime=t)]
    assert step(g)=="ready"
    frame=link(g,env)
    assert not frame().day and not env.feed.plan(AT,{})[0]
