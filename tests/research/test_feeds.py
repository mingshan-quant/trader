"""检查入库的料文件能否加载、信号数是否符合要求。"""
import importlib.util, sys
from pathlib import Path
import pytest

FEEDS = sorted(Path("ops/research/料").glob("*.py"))


@pytest.fixture
def s(monkeypatch):
    monkeypatch.syspath_prepend("ops/research")
    monkeypatch.delitem(sys.modules, "screen", raising=False)
    spec = importlib.util.spec_from_file_location("screen", "ops/research/screen.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "screen", module)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("file", FEEDS, ids=lambda f: f.stem)
def test_feed_fits(s, file):
    s.wear(file)
    assert len(s.SIG) in (17, 33)  # 动量，加这一类的 16 或 32 个
