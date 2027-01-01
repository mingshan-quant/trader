import json

import pytest

from test_screen import blank, full as full, s as s


@pytest.mark.parametrize("field,bad", [
    ("谁付钱", None), ("为何还付", None), ("原始凭据", None), ("当时可见", None), ("独立日数", None), ("按量成交", None),
    ("谁付钱", " "), ("为何还付", " "), ("原始凭据", "无网址"), ("当时可见", 1), ("独立日数", True), ("独立日数", 0), ("按量成交", "0手"),
])
def test_missing_proof_before_mark(full, tmp_path, monkeypatch, field, bad):
    blank(full.s, monkeypatch)
    monkeypatch.setattr(full, "mark", lambda _: pytest.fail("缺证据仍然打分"))
    if bad is None:
        delattr(full.s.OWN, field)
    else:
        setattr(full.s.OWN, field, bad)
    with pytest.raises(SystemExit, match=f"^缺 {field}$"):
        full.exam(tmp_path, tmp_path / "挑.txt")
    assert not list(tmp_path.glob("挑.*")) and not list(tmp_path.glob("假料/每边*/考过.*"))


def test_proof_in_both_receipts(full, tmp_path, monkeypatch):
    blank(full.s, monkeypatch)
    full.s.OWN.当时可见 = " 交付前一天公布 "
    picks = tmp_path / "挑.txt"
    full.exam(tmp_path, picks)
    line = json.loads(picks.read_text().split("，登记 ")[1].split("，规格 ")[0])
    row = full.s.receipt(tmp_path / "假料/每边/考过.txt")
    for key in ("谁付钱", "为何还付", "原始凭据", "当时可见", "独立日数", "按量成交"):
        assert row[key] == line[key] == getattr(full.s.OWN, key)


@pytest.mark.parametrize("model", ["市价下一根开加成本", "市价下根开，每边扣16基点", "市价下一根开加每边16基点", "限价严格穿价才成交"])
def test_without_live_queue_proof(full, tmp_path, monkeypatch, model):
    blank(full.s, monkeypatch)
    full.s.OWN.按量成交 = model
    full.s.OWN.当时可见 = "只取已收完的小时线"
    full.s.OWN.原始凭据 = "https://data.binance.vision/"
    full.exam(tmp_path, tmp_path / "挑.txt")
    assert full.s.receipt(tmp_path / "假料/每边/考过.txt")["按量成交"] == model
