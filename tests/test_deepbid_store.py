"""FT 原生 SQLite 决策记录，重启完整性；不接行情或账户。"""
from datetime import datetime,timezone,timedelta
from decimal import Decimal as D
from unittest.mock import Mock

import pytest
from freqtrade.persistence import Trade, init_db
from sqlalchemy import text

from user_data.deepbid_live import Bid,Desk,Intent

AT=datetime(2026,12,30,tzinfo=timezone.utc)
B=Bid("AAVE/USDT:USDT",AT,1,D(100),D(75),D(".01"),D(".07"),D(7))


def make():
    return Desk(Mock(return_value=True))


def test_durable(tmp_path):
    init_db(f"sqlite:///{tmp_path}/trades.sqlite")
    d=make()
    x=Intent(B)
    d.save(x)
    x.sent=True
    x.order_id="4"
    x.trade_id=7
    x.receive(B.key,"PARTIALLY_FILLED",".01",[("1",AT,".01")])
    x.protection(AT+timedelta(seconds=5),".01",False,100,0,unanswered="s7")
    d.save(x)
    Trade.session.remove()
    y=make().history[B.key]
    assert y==x
    assert y.protection(AT+timedelta(seconds=30),".01",False,100,0).reduce==D(".01")
    with pytest.raises(Exception): d.save(Intent(B))
    Trade.session.rollback()
    assert make().history[B.key]==x


def test_inconsistent_decision_id(tmp_path):
    init_db(f"sqlite:///{tmp_path}/trades.sqlite")
    make().save(Intent(B))
    Trade.session.execute(text("UPDATE deepbid SET decision='bad'"))
    Trade.commit()
    with pytest.raises(ValueError,match="委托号不符"): make()


def test_unknown_send_blocks_next_hour(tmp_path):
    init_db(f"sqlite:///{tmp_path}/trades.sqlite")
    d=make()
    x=Intent(B,sent=True)
    d.save(x)
    d=make()
    later=Bid(B.pair,AT+timedelta(hours=1),1,B.price,B.stop,B.step,B.quantity,B.stake)
    d.bids={B.pair:later}
    assert d.candidate(B.pair,later.hour) is None
    assert d.candidate(B.pair,AT) is None
