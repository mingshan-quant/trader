"""只用临时目录、真实文件锁和本机替身，不访问交易所。"""
import fcntl
from io import BytesIO
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from requests import Request, Response
from requests.adapters import HTTPAdapter

from user_data.deepbid_sent import Writer, install, writers


@pytest.mark.parametrize("brief", [True, False])
def test_reader_probe_during_restart(tmp_path, monkeypatch, brief):
    root = tmp_path / "risk"
    shared = tmp_path / "deepbid"
    owner = Writer(root, "guard")
    owner.record("issued", 2)  # 两笔未回音，重启不能冲掉。
    owner.file.close()
    other = Writer(tmp_path / "deepbid-sent", "freqtrade")
    with other.file, owner.seal.open("rb") as probe:
        flock = fcntl.flock
        flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
        collisions = []
        def race(fd, flags):
            assert flags & fcntl.LOCK_NB
            try:
                flock(fd, flags)
            except BlockingIOError:
                if flags & fcntl.LOCK_EX:
                    collisions.append(1)
                    if brief: flock(probe, fcntl.LOCK_UN)
                raise
        monkeypatch.setattr(fcntl, "flock", race)
        if brief:
            restarted = Writer(root, "guard")
            with restarted.file:
                row = writers(shared)["guard"]
                assert row["epoch"] != owner.row["epoch"] and row["seq"] > owner.row["seq"]
                assert (row["issued"], row["confirmed"]) == (2, 0)
        else:
            with pytest.raises(BlockingIOError): Writer(root, "guard")
            assert not owner.seal.exists()
            flock(probe, fcntl.LOCK_UN)
            with pytest.raises((ValueError, OSError)): Writer(root, "guard")
        assert 0 < len(collisions) <= 3


def test_open_failure_cannot_certify_an_unrecorded_cancel(tmp_path, monkeypatch):
    root = tmp_path / "deepbid-sent"
    first = Writer(root, "freqtrade")
    first.file.close()
    transport = Mock(return_value=SimpleNamespace(status_code=200), recorded=False)
    monkeypatch.setattr(HTTPAdapter, "send", transport)
    original = os.open
    def busy(path, *a, **kw):
        if Path(path) == root / ".sent-freqtrade": raise PermissionError
        return original(path, *a, **kw)
    with monkeypatch.context() as m:
        m.setattr(os, "open", busy)
        with pytest.raises(PermissionError): install(root, "freqtrade")
        req = Request("DELETE", "https://fapi.binance.com/fapi/v1/order").prepare()
        assert HTTPAdapter().send(req).status_code == 200
        transport.assert_called_once()
    with pytest.raises((ValueError, OSError)): Writer(root, "freqtrade")


def test_two_fresh_starts_before_first_write(tmp_path, monkeypatch):
    root = tmp_path / "risk"
    original = os.pwrite
    def overlap(fd, data, at):
        with pytest.raises(BlockingIOError): Writer(root, "guard")
        return original(fd, data, at)
    with monkeypatch.context() as m:
        m.setattr(os, "pwrite", overlap)
        first = Writer(root, "guard")
    first.file.close()
    with pytest.raises((ValueError, OSError)): Writer(root, "guard")


def test_failed_competitor_during_reader_probe(tmp_path, monkeypatch):
    root = tmp_path / "risk"
    owner = Writer(root, "guard")
    other = Writer(tmp_path / "deepbid-sent", "freqtrade")
    flock = fcntl.flock
    def probe(file, flags):
        if getattr(file, "name", None) == str(root / ".sent-guard"):
            with monkeypatch.context() as m:
                m.setattr(fcntl, "flock", flock)
                with pytest.raises(BlockingIOError): Writer(root, "guard")
        return flock(file, flags)
    with owner.file, other.file:
        monkeypatch.setattr(fcntl, "flock", probe)
        with pytest.raises((ValueError, OSError)): writers(tmp_path / "deepbid")
        assert not owner.seal.exists()


MARGIN = "https://fapi.binance.com/fapi/v1/marginType"
ISOLATED = b"symbol=SYNTHUSDT&marginType=ISOLATED"
UNCHANGED = b'{"code":-4046,"msg":"No need to change margin type."}'


def margin_reply(writer, *, url=MARGIN, method="POST", body=ISOLATED, code=400,
                 content=UNCHANGED, retries=0, stream=False, after=False, other=False):
    request = Request(method,url,data=body).prepare()
    reply = Response()
    reply.request = request.copy() if other else request
    reply.url,reply.status_code,reply.raw = request.url,code,BytesIO(content)
    if after: reply.headers["Retry-After"]="10"
    adapter = HTTPAdapter(max_retries=retries)
    send = Mock(return_value=reply)
    assert writer.attempt(send,adapter,request,stream=stream) is reply
    send.assert_called_once_with(adapter,request,stream=stream)
    assert reply.status_code==code
    return reply


def test_isolated_already_set_finishes_only_this_attempt(tmp_path):
    from datetime import UTC, datetime
    from email.utils import format_datetime
    import json
    from user_data.deepbid_budget import production_budget, WEIGHT
    root = tmp_path/"deepbid"
    root.mkdir()
    now = datetime(2032,1,1,tzinfo=UTC)
    rows = [dict(rateLimitType=k,interval=unit,intervalNum=size,limit=n) for k,unit,size,n in
            (("REQUEST_WEIGHT","MINUTE",1,2400),("ORDERS","SECOND",10,300),("ORDERS","MINUTE",1,1200))]
    (root/"rules.json").write_text(json.dumps([now.isoformat(),dict(symbols=[{}],rateLimits=rows)]))
    guard = Writer(tmp_path/"risk","guard")
    ft = Writer(tmp_path/"deepbid-sent","freqtrade")
    with guard.file,ft.file:
        for _ in range(151):
            reply = margin_reply(ft)
            assert reply.content==UNCHANGED
        assert ft.row["issued"]==ft.row["confirmed"]==151
        margin_reply(ft,retries=2)
        assert (ft.row["issued"],ft.row["confirmed"])==(154,152)
        b = production_budget(root,lambda:now,require_writers=True)
        short = "x-mbx-order-count-10s"
        b.observe("fapi",200,{"Date":format_datetime(now),WEIGHT:"310",short:"148","x-mbx-order-count-1m":"200"})
        seen,required,_ = b.proof()
        assert required[short]==152 and any(h=={WEIGHT:310} for _,h in seen)
        b.observe("fapi",200,{"Date":format_datetime(now),short:"149"})
        with pytest.raises(ValueError): b.proof()


@pytest.mark.parametrize("changes",[
    dict(url=MARGIN.replace("marginType","order")), dict(url=MARGIN.replace("marginType","algoOrder")),
    dict(method="DELETE"), dict(body=b"symbol=SYNTHUSDT&marginType=CROSSED"),
    dict(body=ISOLATED+b"&marginType=ISOLATED"), dict(url=MARGIN+"?marginType=CROSSED"),
    dict(code=403), dict(code=408), dict(code=418), dict(code=429), dict(code=503),
    dict(stream=True), dict(after=True), dict(other=True),
    dict(content=b'{"code":-4047}'), dict(content=b'{"code":-4046'),
    dict(content=b'{"code":-4047,'+UNCHANGED[1:]), dict(content=UNCHANGED.replace(b"-4046",b"-4046.0")),
])
def test_no_other_margin_ack_or_stream_consumption(tmp_path,changes):
    ft = Writer(tmp_path/"deepbid-sent","freqtrade")
    with ft.file:
        reply = margin_reply(ft,**changes)
        if "content" not in changes: assert reply.raw.tell()==0
        assert (ft.row["issued"],ft.row["confirmed"])==(1,0)


def test_margin_ack_never_confirms_an_earlier_timeout(tmp_path):
    ft = Writer(tmp_path/"deepbid-sent","freqtrade")
    with ft.file:
        timed = Request("POST",MARGIN,data=ISOLATED).prepare()
        with pytest.raises(TimeoutError):
            ft.attempt(Mock(side_effect=TimeoutError),HTTPAdapter(),timed)
        margin_reply(ft)
        reduced = Request("POST","https://fapi.binance.com/fapi/v1/order",data="reduceOnly=true").prepare()
        close = Mock(return_value=SimpleNamespace(status_code=200))
        assert ft.attempt(close,HTTPAdapter(),reduced).status_code==200
        close.assert_called_once()
        assert (ft.row["issued"],ft.row["confirmed"])==(3,2)
