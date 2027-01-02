"""只校验合成登记及回执，不执行任何考题。"""
import hashlib, json

import pytest

from ops.research import 开考 as q

ROW = dict(谁付钱="推断急于交付者", 为何还付="定期合约交付", 原始凭据="https://test.example/data",
           当时可见="只读已结束的分钟", 独立日数=60, 按量成交="下根开盘加16基点，1手",
           题="甲", 理="交付", 样本="三段", 对照="平移", 信号="交付", 方向="买", 进出="下根开收",
           持有期="8小时", 改哪个决定="送检", 什么算输="低于两线", 有数天数=2083)


def save(path, data):
    path.write_text(json.dumps(data))


@pytest.fixture
def site(tmp_path):
    book = tmp_path / "ops/research/登记.json"
    book.parent.mkdir(parents=True)
    save(book, {"开发": {"旧": ROW}})
    return tmp_path


def put(root, name="甲", *, rows=None, code="print(0)", **updates):
    work = root / "策略库/开考" / name
    work.mkdir(parents=True)
    (work / "考.py").write_text(code)
    data = dict(同源="市场", 同进出="小时开仓八小时平", 已考题数=0, 题目=rows or {name:dict(ROW,信号=name)},
                开发区间=q.DEV, 程序摘要=hashlib.sha256(code.encode()).hexdigest())
    save(work / "登记.json", data | updates)
    return work


def test_prior_and_score_threshold(site):
    root = site
    file = put(root, 同源旧题={"旧":11}) / "登记.json"
    batch = q.prepare(root, q.read(file))
    assert batch["同源题数"] == 12
    with pytest.raises(ValueError, match="整批及格线"):
        q.receipt(batch, {"甲":{"开考":True, "成绩":5,"净t":2.8,"结论":"通过"}})
    with pytest.raises(ValueError, match="同源旧题"):
        q.prepare(root, q.read(file) | {"同源旧题":{"未入账":11}})


def test_history_floor(site):
    root = site
    save(root / "ops/research/登记.json", {"开发":{"旧":{"题数":11}}})
    work = put(root, 同源旧题={"旧":1})
    first = q.checked(root, work / "登记.json")
    assert first["同源题数"] == 12
    save(work / "开考.json", first)
    following = put(root, "乙")
    assert q.prepare(root,q.read(following/"登记.json"))["同源题数"] == 13


@pytest.mark.parametrize("match", ["同源","同进出"])
@pytest.mark.parametrize("copies", [False, True])
def test_restored_history(site,match,copies):
    root = site
    source = dict(同源="相同原件",同进出=["同一时点"])
    rows = {str(i):dict(source,题数=n,同源题数=n) for i,n in enumerate([13,13,17,17,17,17])}
    save(root/"ops/research/登记.json", {"开发":rows})
    work = put(root, 已考题数=1, **{match:source[match]})
    if copies:
        past = work.parent/"旧批"
        past.mkdir()
        save(past/"开考.json",dict(source,同源题数=17,题目=rows))
    for prior in ({},dict.fromkeys(rows,1)):
        batch = q.prepare(root, q.read(work/"登记.json") | {"同源旧题":prior})
        assert batch["同源题数"] == 18


def test_lead_limit_uses_its_four_registered_criteria(site):
    root = site
    spec = dict(ROW, 独立日数=20, 有数天数=740, 按量成交="限价严格穿价", 检验="提前挂远价限价单")
    work = put(root, rows={"主规则": spec})
    batch = q.prepare(root, q.read(work / "登记.json"))
    assert batch["未开考"] == {}
    valid = dict(开考=True, 成绩=.01, 成交日=20, 日均=.01, 单侧p=.0125, 去最好五天=.002, 结论="通过")
    assert q.receipt(batch, {"主规则": valid})["主规则"]["结论"] == "通过"
    for change in (dict(成交日=19),dict(日均=0),dict(单侧p=.01251),dict(去最好五天=0),dict(单侧p=-1)):
        with pytest.raises(ValueError, match="远价"):
            q.receipt(batch, {"主规则": valid | change})
    for change in (dict(独立日数=19),dict(按量成交=ROW["按量成交"]),dict(检验="普通")):
        with pytest.raises(ValueError, match="独立日"):
            q.prepare(root, batch | {"题目":{"主规则":spec | change}})


@pytest.mark.parametrize("change", [
    {"开发区间":[["2022-08-24","2022-08-26"]]}, {"开发区间":[["2025-06-28","2026-03-01"]]},
    {"题目":{"旧":ROW}}, {"题目":{"甲":dict(ROW,有数天数=100)}}, {"题目":{"甲":dict(ROW,题="")}},
    {"题目":{"甲":dict(ROW,原始凭据="缺")}}, {"题目":{"甲":dict(ROW,独立日数=39)}},
    {"程序摘要":"错"}, {"题目":{"甲":dict(ROW,成绩=0)}}, {"题目":{"../外":ROW}},
])
def test_invalid_registration(site, change):
    root = site
    work = put(root, **change)
    with pytest.raises(ValueError):
        q.checked(root, work / "登记.json")


def test_batch_freeze(site):
    root = site
    work = put(root, rows={"甲":dict(ROW,独立日数=33),"乙":dict(ROW,信号="费差")}, 已考题数=11)
    given = q.checked(root, work / "登记.json")
    assert given["同源题数"] == 13 and given["及格线"] == pytest.approx(3.89650768)
    assert set(given["未开考"]) == {"甲"}
    save(work / "开考.json", given)
    other = put(root, "换名", rows={"另名":dict(ROW,信号="费差")})
    with pytest.raises(ValueError, match="换名"):
        q.checked(root, other / "登记.json")
