"""只用临时目录、真实文件锁和本机替身，不访问交易所。"""
import fcntl
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from requests import Request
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
