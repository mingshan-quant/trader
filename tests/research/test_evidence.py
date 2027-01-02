import pytest

from ops.research import 开考 as q
from test_exam_queue import ROW, put, site as site


@pytest.mark.parametrize("field,bad", [
    ("谁付钱", None), ("为何还付", None), ("原始凭据", None), ("当时可见", None), ("独立日数", None), ("按量成交", None),
    ("谁付钱", " "), ("为何还付", " "), ("原始凭据", "无网址"), ("当时可见", 1), ("独立日数", True), ("独立日数", 0), ("按量成交", "0手"),
])
def test_missing_proof_before_registration(site, field, bad):
    root = site
    row = dict(ROW)
    if bad is None:
        del row[field]
    else:
        row[field] = bad
    work = put(root, rows={"甲": row})
    with pytest.raises(ValueError, match="缺" + field):
        q.checked(root, work / "登记.json")
    assert not (work / "开考.json").exists() and not (work / "成绩.json").exists()


def test_proof_in_registration(site):
    root = site
    row = dict(ROW, 当时可见=" 交付前一天公布 ")
    batch = q.checked(root, put(root, rows={"甲": row}) / "登记.json")
    for key in q.evidence.FIELDS:
        assert batch["题目"]["甲"][key] == row[key]


@pytest.mark.parametrize("model", ["市价下一根开加成本", "市价下根开，每边扣16基点", "市价下一根开加每边16基点", "限价严格穿价才成交"])
def test_without_live_queue_proof(site, model):
    root = site
    row = dict(ROW, 按量成交=model, 当时可见="只取已收完的小时线", 原始凭据="https://data.binance.vision/")
    batch = q.checked(root, put(root, rows={"甲": row}) / "登记.json")
    assert batch["题目"]["甲"]["按量成交"] == model
