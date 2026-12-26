"""原生缺口：GitHub 不核对策略私有接口的许可范围。用隔离样例确认策略换名后，许可仍只给生产配置指名的同名文件、同名类里原样的 bot_start，没带也报错。"""
import ast, decimal, json, pathlib, runpy, types, unittest.mock, pytest

checks = runpy.run_path(".github/check_repo.py")


# 样例配置只指名 Renamed，方法取自现行生产策略。第一行文件、类、配置同名且方法原样，最后一行没上生产，其余都有错。
@pytest.mark.parametrize("file,source,blocked", [
    ("Renamed.py", "class Renamed:\n    {}", False),
    ("Renamed.py", "class Renamed:\n    {}\n    x = y._api", True),  # 方法外再用私有接口
    ("Renamed.py", "class Renamed:\n    @staticmethod\n    {}", True),  # 加了装饰器
    ("Renamed.py", "class Old:\n    {}", True),  # 文件改了名，类名没改
    ("Old.py", "class Renamed:\n    {}", True),  # 类改了名，文件名没改
    ("Old.py", "class Old:\n    {}", True),  # 不在配置，换下的旧文件也是这样
    ("Renamed/Renamed.py", "class Renamed:\n    {}", True),  # 同名子目录里的同名文件
    ("Renamed.py", "class Renamed:\n    pass", True),  # 生产策略没带许可
    ("Renamed.py", "class Renamed:\n    {}\n    def bot_start(self): pass", True),  # 后面又写一个，盖掉许可
    ("Old.py", "class Renamed:\n    pass", True),  # 没带，文件名还对不上，Freqtrade 照样加载
    ("Renamed.py", "class Renamed:\n    {}\nif True:\n    class Renamed:\n        pass", True),  # 后面又来一个没带的同名类
    ("Old.py", "class Old:\n    pass", False),  # 候选还没上生产，不用带
])
def test_migrated_bot_start(tmp_path, monkeypatch, file, source, blocked):
    config, path = pathlib.Path("user_data/config-production.public.json"), pathlib.Path("user_data/strategies", file)
    real = pathlib.Path("user_data/strategies", json.loads(config.read_bytes())["strategy"] + ".py").read_text()
    method = next(ast.get_source_segment(real, node) for node in ast.walk(ast.parse(real)) if getattr(node, "name", "") == "bot_start")
    monkeypatch.chdir(tmp_path)
    path.parent.mkdir(parents=True)
    config.write_text('{"strategy":"Renamed"}')
    path.write_text(source.format(method))
    assert any(checks["strategy"](path, ast.parse(path.read_text()), set())) == blocked


def test_native_fee():
    # 防回放悄悄压低双边成本。检查原生参数本身，策略换名不影响。
    fees = [ast.literal_eval(node.elts[i+1]) for node in ast.walk(ast.parse(pathlib.Path("tests/test_native.py").read_bytes()))
            if isinstance(node, ast.List) for i, item in enumerate(node.elts) if getattr(item, "value", None) == "--fee"]
    assert fees and all(float(fee) >= 0.0005 for fee in fees)


@pytest.mark.parametrize("field", ["真钱", "独验", "已揭区间", "独验登记"])
def test_append_only(field):
    assert list(checks["records"]({"独验": {}, field: {"a": [1]}}, {"独验": {}}))


# 主线台账。A 检验过 2025 年 5 至 8 月，SP02 是没留区间的旧独验，只在已揭区间里点到名。
BOOK = {"独验": {"A": [], "SP02": []}, "已揭区间": [["2023-01-01", "2023-05-01", "UTC 左闭右开，ops/research/SP02/登记.md"]], "独验登记": {"A": {
    "误判份额": decimal.Decimal("0.001"), "登记Issue": 1, "开发区间": [["2024-04-01", "2024-08-01"]], "检验区间": ["2025-05-01", "2025-09-01"],
    "写的人": "大将军", "判的人": "军师", "策略提交": "0" * 40, "策略文件": "ops/A.py", "笔数": 4, "净额": decimal.Decimal("3.28"), "p值": decimal.Decimal("0.0001")}}}


@pytest.mark.parametrize("date,blocked", [("2026-12-31", True), ("2027-01-01", False), ("2027-02-29", True), (None, False)])
def test_yearly_share(date, blocked):
    # 同一检验区间，按独验第一格所在年计，判否也占份额。
    row = BOOK["独验登记"]["A"] | {"误判份额": decimal.Decimal("0.0125")}
    old = {"独验": {k: ["2026-12-30", "样例", False] for k in "ABCD"},
           "独验登记": {k: row | {"策略文件": f"{k}.py"} for k in "ABCD"}}
    assert not list(checks["records"]({"独验": {}}, old))
    new = {"独验": old["独验"] | ({"E": [date, "样例", False]} if date else {}),
           "独验登记": old["独验登记"] | {"E": row | {"策略文件": "E.py"}}}
    errors = list(checks["records"](old, new))
    assert bool(errors) == blocked and all("误判份额" in e for e in errors)


def test_verdict_cannot_change_the_reference_group():
    row = BOOK["独验登记"]["A"] | {"让开": "BB"}
    result = {"独验": {"A": ["2026-12-27", "样例", False]}}
    new = result | {"独验登记": {"A": row}}
    errors = lambda old: list(checks["records"](old, new))
    assert not errors({"独验": {}, "独验登记": {"A": row}})
    assert not errors({"独验": {}})  # 初次同批提交，登记 Issue 由原 CI 核。
    assert errors(BOOK | {"独验": {}})  # 已登记全组，不能删掉 BB。
    assert errors(result)  # 仅给已出结果的历史题事后补登记，不会触发重算。


def test_gap_note_can_shrink(monkeypatch):
    row = BOOK["独验登记"]["A"] | {"归档缺": {"假包": "甲 乙"}}
    old = {"独验": {"D-01": ["2026-12-01", "样例", False]}, "独验登记": {"D-01": row}}
    ref = "a" * 40
    monkeypatch.setitem(checks["records"].__globals__, "git", lambda *args:
                        json.dumps(old, default=float) if args == ("show", f"{ref}:{checks['LEDGER']}") else "{}")
    note = f"1 格，原文见提交 {ref} 的本文件"
    brief = row | {"归档缺": note}
    new = old | {"独验登记": {"D-01": brief}}
    assert not list(checks["records"](old, new))
    assert row["归档缺"] == {"假包": "甲 乙"} and brief["归档缺"] == note
    brief["笔数"] += 1
    assert list(checks["records"](old, new))
    for bad in ({}, {"归档缺": {"假包": "甲"}}, {"归档缺": "两格，见原提交"},
                {"归档缺": note.replace("1 格", "2 格")}, {"归档缺": note.replace(ref, "b" * 40)}):
        assert list(checks["records"](old, old | {"独验登记": {"D-01": BOOK["独验登记"]["A"] | bad}}))


# 新题号 B 默认是同一个文件换到 9 至 11 月，合格。每行改动后看该不该拦。
@pytest.mark.parametrize("change,blocked", [
    ({}, False),
    ({"误判份额": decimal.Decimal("0.049")}, False),  # 份额合计恰到 0.05
    ({"误判份额": decimal.Decimal("0.049001")}, True),
    ({"误判份额": decimal.Decimal("0.04900000000000000000000000000001")}, True),  # 累加不能向下舍入到 0.05
    *(({field: decimal.Decimal("NaN")}, True) for field in ("误判份额", "净额", "p值")),
    ({"检验区间": ["2025-08-31", "2025-12-01"]}, True),  # 同一候选，和上次重一天
    ({"检验区间": ["2025-08-31", "2025-12-01"], "策略文件": "ops/B.py"}, False),  # 别的候选可以用同一段
    ({"检验区间": ["2023-04-30", "2023-06-01"], "策略文件": "ops/SP02.py"}, True),  # 旧独验看过的最后一天
    ({"检验区间": ["2023-04-30", "2023-06-01"]}, False),
    ({"开发区间": [["2024-01-01", "2024-02-01"]], "检验区间": ["2024-07-31", "2024-09-01"]}, True),  # 上一次开发的最后一天
    ({"开发区间": [["2024-01-01", "2024-02-01"]], "检验区间": ["2024-08-01", "2024-09-01"]}, False),
    ({"开发区间": [["2024-01-01", "2024-02-01"]], "检验区间": ["2024-07-31", "2024-09-01"], "策略文件": "ops/B.py"}, False),
    ({"检验区间": ["2024-07-31", "2024-09-01"]}, True),  # 和开发区间重一天
    ({"检验区间": ["2024-08-01", "2024-09-01"]}, False),  # 首尾相接不算重
    ({"检验区间": ["2022-12-31", "2023-02-01"]}, True),  # 封存段最后一天
    ({"检验区间": ["2023-01-01", "2023-02-01"]}, False),
    ({"开发区间": [["2024-04-01", "2024-08-01"], ["2022-08-01", "2022-09-02"]]}, True),  # 第二段开发碰到封存段第一天
    ({"检验区间": [["2025-09-01", "2025-10-01"], ["2025-11-01", "2025-12-01"]]}, False),  # 两段
    ({"检验区间": [["2025-10-01", "2025-11-01"], ["2025-08-31", "2025-09-02"]]}, True),  # 第二段碰到上次检验的最后一天
    ({"检验区间": []}, True),
    ({"检验区间": ["2025-12-01", "2025-09-01"]}, True),  # 写反了就比不出重叠
    ({"检验区间": ["2025-09-31", "2025-10-01"]}, True),  # 9 月没有 31 日，这段一天样本都没有
    ({"开发区间": [["2024-02-29", "2024-02-31"]]}, True),  # 闰年 2 月也没有 31 日
    ({"判的人": "大将军"}, True),
    ({"判的人": "dajiangjun"}, True),  # 同一个人换个写法
    *(({field: None}, True) for field in BOOK["独验登记"]["A"]),
])
def test_trial(change, blocked):
    new = {**BOOK, "独验": {**BOOK["独验"], "B": []}, "独验登记": {**BOOK["独验登记"], "B": {
        **BOOK["独验登记"]["A"], "误判份额": decimal.Decimal("0.0015"), "检验区间": ["2025-09-01", "2025-12-01"], **change}}}
    assert bool(list(checks["records"](BOOK, new))) == blocked


# 判过要净额为正，p 值不超过登记份额，也不超过 0.0125；没判过的照收。
@pytest.mark.parametrize("p,share,net,passed,blocked", [
    ("0.0125", "0.0125", 1, True, False), ("0.0126", "0.0126", 1, True, True), ("0.002", "0.001", 1, True, True),
    ("0.001", "0.0125", 0, True, True), ("0.001", "0.0125", -50, True, True), ("0.9", "0.0125", -50, False, False)])
def test_verdict_matches_numbers(p, share, net, passed, blocked):
    new = {**BOOK, "独验": {**BOOK["独验"], "B": ["2026-12-31", "类", passed]}, "独验登记": {**BOOK["独验登记"], "B": {
        **BOOK["独验登记"]["A"], "误判份额": decimal.Decimal(share), "p值": decimal.Decimal(p), "净额": net, "检验区间": ["2025-09-01", "2025-12-01"]}}}
    assert bool(list(checks["records"](BOOK, new))) == blocked


# 四个标签都登记了加仓线和撤下线，只差独验和规则基线。后两种写法先写合格标签再换掉，换上的那个也要查。
@pytest.mark.parametrize("write", [
    "d['enter_tag'] = {}", "d['enter_tag'] = '过'; d = d.assign(enter_tag={})", "d['enter_tag'] = '过'; d.enter_tag = {}"])
@pytest.mark.parametrize("value,blocked", [
    ("'过'", False), ("'基线'", False), ("'没过'", True), ("'没验'", True),
    ("'过.2'", False), ("'没过.1'", True),  # 组合里的第几个信号，按点号前的候选号查
    ("name", True),  # 不是字面量
    ("None", False),  # 清空
])
@unittest.mock.patch.dict(checks["pull"].__globals__, git=lambda *_: '{"独验": {}}', load=lambda _: {
    "策略索引": dict.fromkeys(["过", "基线", "没过", "没验"], {"加仓线": "有", "撤下线": "有"}),
    "独验": {"过": ["", "", True], "没过": ["", "", False]}, "规则基线": {"基线": "#1"}})
def test_unproven_tag(write, value, blocked):
    path = types.SimpleNamespace(parts=("user_data", "strategies"), suffix=".py", as_posix=str, read_bytes=lambda: write.format(value))
    assert any("入场标签" in message for *_, message in checks["pull"]([path], "")) == blocked


# 加仓开关：关着照旧；开着只放行以太坊这一仗，七份合计不超过「最多」，「最多」不超过明山定的 1000。
@pytest.mark.parametrize("on,plan,passed", [
    (False, None, True),
    (False, {"ETHBreak": {"每份": 142, "最多": 1000}}, True),
    (True, {"ETHBreak": {"每份": 142, "最多": 1000}}, True),
    (True, {"ETHBreak": {"每份": decimal.Decimal("142.85"), "最多": 1000}}, True),
    (True, {"ETHBreak": {"每份": 143, "最多": 1000}}, False),  # 七份 1001
    (True, {"ETHBreak": {"每份": 142, "最多": 1001}}, False),
    (True, {"ETHBreak": {"每份": 20, "最多": 100}}, False),  # 七份超过自己写的「最多」
    (True, {"ETHBreak": {"每份": 0, "最多": 1000}}, False),
    (True, {"ETHBreak": {"每份": "最小", "最多": 1000}}, False),
    (True, {"ETHBreak": {"每份": True, "最多": 1000}}, False),
    (True, {"ETHBreak": {"每份": 142}}, False),
    (True, {"ETHBreak": {"每份": 142, "最多": 1000}, "点燃": {"每份": 1, "最多": 10}}, False),  # 夹带别的策略
    (True, {"点燃": {"每份": 142, "最多": 1000}}, False),
    (True, {}, False),
    (True, None, False),
    (None, None, False),
    ("true", {"ETHBreak": {"每份": 142, "最多": 1000}}, False),
    (1, {"ETHBreak": {"每份": 142, "最多": 1000}}, False),
    (0, None, False),
])
def test_adding_only_for_this_fight(on, plan, passed):
    assert checks["adding"]({key: value for key, value in (("position_adjustment_enable", on), ("分步", plan)) if value is not None}) is passed
