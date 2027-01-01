"""原生缺口：GitHub 不核对策略私有接口的许可范围。用隔离样例确认策略换名后，许可仍只给生产配置指名的同名文件、同名类里原样的 bot_start，没带也报错。"""
import ast, decimal, json, pathlib, runpy, types, unittest.mock, pytest

checks = runpy.run_path(".github/check_repo.py")


READ_EXIT = '    def _exit_read(self, trade=None):\n        api = self.dp._exchange._api\n        if trade is not None: return api.fetch_open_orders(trade.pair)\n        wait = next((v for k, v in (api.last_response_headers or {}).items() if k.lower() == "retry-after"), "")\n        return api.options.get("recvWindow", 10000), int(wait) if str(wait).isdigit() else 0'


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
    ("Renamed.py", "class Renamed:\n    {}\n    def _stop(self): self.dp._exchange._api_async", True),  # _api 的许可不含同前缀接口
    ("Renamed.py", "class Renamed:\n    {}\n" + READ_EXIT, False),
    ("Renamed.py", "class Renamed:\n    {}\n" + READ_EXIT.replace("fetch_open_orders", "cancel_all_orders"), True),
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
    path.write_text(source.replace("{}", method, 1))
    assert any(checks["strategy"](path, ast.parse(path.read_text()), set())) == blocked


@pytest.mark.parametrize("field", ["真钱", "独验", "已揭区间", "独验登记"])
def test_append_only(field):
    assert list(checks["records"]({"独验": {}, field: {"a": [1]}}, {"独验": {}}))


@pytest.mark.parametrize("field", ["入场费", "出场费", "资金费", "实付净额USDT"])
def test_paid_history(field):
    # 旧仓退役后仍要核对每笔实付。原记录只准追加，不能把旧费用或净额改成零。
    paid = {"入场费": 1, "出场费": 2, "资金费": -1, "实付净额USDT": 3}
    old = {"独验": {}, "真钱": {"旧仓": paid}}
    assert not list(checks["records"](old, old | {"真钱": {"旧仓": paid, "新仓": paid}}))
    assert list(checks["records"](old, old | {"真钱": {"旧仓": paid | {field: 0}}}))


# 模拟台账。A 检验过 2025 年 7 至 8 月，Fixture02 是没留区间的旧独验，只在已揭区间里点到名。
BOOK = {"独验": {"A": [], "Fixture02": []}, "已揭区间": [["2023-01-01", "2023-01-04", "UTC 左闭右开，ops/research/Fixture02/登记.md"]], "独验登记": {"A": {
    "误判份额": decimal.Decimal("0.001"), "登记Issue": 1, "开发区间": [["2022-05-01", "2022-08-27"]], "检验区间": ["2025-07-01", "2025-09-01"],
    "写的人": "大将军", "判的人": "军师", "策略提交": "0" * 40, "策略文件": "ops/A.py", "笔数": 4, "净额": decimal.Decimal("3.28"), "p值": decimal.Decimal("0.0001")}}}


@pytest.mark.parametrize("date,blocked", [("2026-12-31", True), ("2027-01-01", False)])
def test_yearly_share(date, blocked):
    row = BOOK["独验登记"]["A"] | {"误判份额": decimal.Decimal("0.0125")}
    new = {"独验": {k: [date if k == "E" else "2026-12-30", "样例", False] for k in "ABCDE"},
           "独验登记": {k: row | {"策略文件": f"{k}.py"} for k in "ABCDE"}}
    assert bool(list(checks["records"]({"独验": {}}, new))) == blocked


def test_gap_note_can_shrink():
    row = BOOK["独验登记"]["A"]
    old = BOOK | {"独验登记": {"A": row | {"归档缺": {"假包": "甲 乙"}}}}
    new = BOOK | {"独验登记": {"A": row | {"归档缺": "1 格，见原提交"}}}
    assert not list(checks["records"](old, new))
    new["独验登记"]["A"]["笔数"] += 1
    assert list(checks["records"](old, new))


# 新题号 B 默认是同一个文件换到 9 至 11 月，合格。每行改动后看该不该拦。
@pytest.mark.parametrize("change,blocked", [
    ({}, False),
    ({"误判份额": decimal.Decimal("0.049")}, False),  # 份额合计恰到 0.05
    ({"误判份额": decimal.Decimal("0.049001")}, True),
    ({"检验区间": ["2025-08-31", "2025-12-01"]}, True),  # 同一候选，和上次重一天
    ({"检验区间": ["2025-08-31", "2025-12-01"], "策略文件": "ops/B.py"}, False),  # 别的候选可以用同一段
    ({"检验区间": ["2023-01-03", "2023-01-06"], "策略文件": "ops/Fixture02.py"}, True),  # 旧独验看过的最后一天
    ({"检验区间": ["2023-01-03", "2023-01-06"]}, False),
    ({"开发区间": [["2022-01-01", "2022-02-01"]], "检验区间": ["2022-08-26", "2022-09-01"]}, True),  # 上一次开发的最后一天
    ({"开发区间": [["2022-01-01", "2022-02-01"]], "检验区间": ["2022-08-27", "2022-09-01"]}, False),
    ({"开发区间": [["2022-01-01", "2022-02-01"]], "检验区间": ["2022-08-26", "2022-09-01"], "策略文件": "ops/B.py"}, False),
    ({"检验区间": ["2022-08-26", "2022-09-01"]}, True),  # 和开发区间重一天
    ({"检验区间": ["2022-08-27", "2022-09-01"]}, False),  # 首尾相接不算重
    ({"检验区间": ["2022-12-31", "2023-01-06"]}, True),  # 封存段最后一天
    ({"检验区间": ["2023-01-01", "2023-01-06"]}, False),
    ({"开发区间": [["2022-05-01", "2022-08-27"], ["2022-08-01", "2022-09-02"]]}, True),  # 第二段开发碰到封存段第一天
    ({"检验区间": [["2025-09-01", "2025-10-01"], ["2025-11-01", "2025-12-01"]]}, False),  # 两段
    ({"检验区间": [["2025-10-01", "2025-11-01"], ["2025-08-31", "2025-09-02"]]}, True),  # 第二段碰到上次检验的最后一天
    ({"策略提交": int("1" * 40)}, True),
    ({"检验区间": [["2026-01-01", "2026-01-06"]] * 2}, True),
    ({"检验区间": [["2026-01-01", "2026-01-06"], ["2026-01-02", "2026-01-04"]]}, True),
    ({"检验区间": [["2026-01-03", "2026-01-05"], ["2026-01-05", "2026-01-06"], ["2026-01-01", "2026-01-04"]]}, True),
    ({"检验区间": [["2026-01-04", "2026-01-06"], ["2026-01-01", "2026-01-04"]]}, False),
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


@pytest.mark.parametrize("file,days,recorded,trades,blocked", [
    ("Live.py", 365, 365, 15, False), ("Live.py", 365, 365, 5, True), ("Live.py", 365, 365, None, True),
    ("Other.py", 365, 365, None, False), ("Live.py", 0, 0, 15, False),
    ("Live.py", False, 0, 15, True),  # 布尔开关不能充当台账注明的零天
    ("Live.py", None, None, 15, True),  # 两处都漏写，策略取 rule["天"] 仍会报错
    ("Live.py", 0, 365, 15, True), ("Live.py", 365, 0, 15, True),
])
def test_withdrawal_rule(tmp_path, monkeypatch, file, days, recorded, trades, blocked):
    monkeypatch.chdir(tmp_path)
    path = pathlib.Path("user_data/strategies", file)
    path.parent.mkdir(parents=True)
    path.write_text('d.enter_tag = "甲.2"')
    limit = "" if recorded is None else f"满{recorded}天、"
    book = {"独验": {}, "规则基线": {"甲": "#1"}, "策略索引": {"甲": {"加仓线": "最小仓，不晋级", "撤下线": limit + "累加到−2550bp、完结15笔"}}}
    monkeypatch.setitem(checks["pull"].__globals__, "git", lambda *_: '{"独验": {}}')
    ledger = pathlib.Path(checks["LEDGER"])
    ledger.parent.mkdir(parents=True)
    ledger.write_text(json.dumps(book))
    rule = {"基点": -2550, "笔": trades}
    if days is not None:
        rule["天"] = days
    rules = {} if trades is None else {"甲": rule}
    config = dict(strategy="Live", margin_mode="isolated", position_adjustment_enable=False, force_entry_enable=False, order_types={"stoploss_on_exchange": True}, 撤下=rules)
    pathlib.Path(checks["CONFIG"]).write_text(json.dumps(config))
    assert bool(list(checks["pull"]([path], ""))) == blocked


@pytest.mark.parametrize("field,value", [
    ("", None), ("deepbid.enabled", False),
    ("deepbid.enabled", 1), ("deepbid.start", "now"), ("deepbid", {}),
    ("order_types.entry", "market"), ("order_time_in_force.entry", "GTC"),
    ("custom_price_max_distance_ratio", .02), ("custom_price_max_distance_ratio", True),
    ("unfilledtimeout.entry", 5), ("unfilledtimeout.unit", "seconds"),
    ("order_types.stoploss", "limit"), ("order_types.stoploss_price_type", "last"),
    ("order_types.exit", "limit"), ("stake_amount", "unlimited"), ("max_open_trades", 5),
    ("撤下.DeepBid", {}), ("撤下.DeepBid.成交日", 8.0), ("撤下.DeepBid.成交日", 9),
    ("撤下.DeepBid.日均基点", 199), ("撤下.DeepBid.漏成基点", 2001), ("撤下.DeepBid.日亏基点", 101),
    ("台账", "满8个成交日"), ("台账", "日均低于+2%"), ("台账", "应成未成超过20%"), ("台账", "单日账户亏损超过1%"),
])
def test_deepbid_production(tmp_path, monkeypatch, field, value):
    # 分开改变一个值，防整点首挂错位、挂价被原生夹回、订单按市价成交或过线后继续挂。
    monkeypatch.chdir(tmp_path)
    path = pathlib.Path("user_data/deepbid_live.py")
    path.parent.mkdir()
    path.write_text('d.enter_tag = "DeepBid"')
    limits = "满8个成交日，日均低于+2%。应成未成超过20%。单日账户亏损超过1%。"
    book = {"独验": {}, "规则基线": {"DeepBid": "#497"}, "策略索引": {"DeepBid": {
        "加仓线": "三关", "撤下线": limits.replace(value, "已改") if field == "台账" else limits}}}
    conf = dict(strategy="BouncePair", margin_mode="isolated", position_adjustment_enable=False,
                stake_amount=.0001, max_open_trades=-1, custom_price_max_distance_ratio=1,
                order_types=dict(entry="limit", exit="market", stoploss="market", stoploss_on_exchange=True,
                                 force_exit="market", emergency_exit="market", stoploss_price_type="mark"),
                order_time_in_force=dict(entry="PO"), unfilledtimeout=dict(entry=60, unit="minutes"),
                deepbid=dict(enabled=True, start="next_utc_hour"),
                撤下=dict(DeepBid=dict(成交日=8, 日均基点=200, 漏成基点=2000, 日亏基点=100)))
    if field and field != "台账":
        *parts, key = field.split(".")
        obj = conf
        for k in parts: obj = obj[k]
        obj[key] = value
    monkeypatch.setitem(checks["pull"].__globals__, "git", lambda *_: '{"独验": {}}')
    ledger = pathlib.Path(checks["LEDGER"])
    ledger.parent.mkdir(parents=True)
    ledger.write_text(json.dumps(book))
    pathlib.Path(checks["CONFIG"]).write_text(json.dumps(conf))
    errors = list(checks["pull"]([path], ""))
    assert bool(errors) == bool(field and value is not False)


@pytest.mark.parametrize("change", [
    {"必须成交方": "  "}, {"原始凭据": "见公告"}, {"原始凭据": "https://"},
    {"当时可见": True}, {"独立日数": True}, {"独立日数": 0}, {"按量成交": "能"},
])
def test_development_evidence(change):
    row = {"开考": True, "成绩": 0, "结论": "停", "必须成交方": "到期合约持有人",
           "原始凭据": "https://exchange.example/rules", "当时可见": "到期前一日已公布结算时刻",
           "独立日数": 620, "按量成交": "每次 10 张，逐笔穿价至少 15 张"}
    old = {"独验": {}, "开发": {}}
    def check(v):
        return list(checks["records"](old, old | {"开发": {"题": v}}))
    assert not check(row)
    assert check(row | change)
    assert check({k: v for k, v in row.items() if k not in change})


@pytest.mark.parametrize("change", [
    {}, {"谁付钱": " "}, {"为何还付": " "}, {"谁付钱": True}, {"原始凭据": "见公告"}, {"当时可见": ""}, {"独立日数": 0}, {"按量成交": "能"},
])
def test_inferred_payer_is_enough(change):
    # 没有合同义务，标明推断也能考。761 个有数日历天、177 个事件日，识别率四成，不能拿 571 去比事件日。
    row = {"开考": True, "成绩": 0, "结论": "停", "谁付钱": "急着用钱的持币人，推断", "为何还付": "赎回要排队，急用钱的人仍会让价",
           "原始凭据": "https://exchange.example/rules", "当时可见": "前一日已公布", "独立日数": 177, "有数天数": 761,
           "认得出": .4075, "按量成交": "每次 0.01 ETH，穿价至少 0.05 ETH"}
    old = {"独验": {}, "开发": {}}
    def check(v):
        return list(checks["records"](old, old | {"开发": {"题": v}}))
    assert bool(check(row | change)) == bool(change)
    # 新格式缺一半，不能拿旧字段补。
    for key in change.keys() & {"谁付钱", "为何还付"}:
        assert check({k: v for k, v in row.items() if k != key} | {"必须成交方": "到期合约持有人"})


def test_exam_rule_reads_the_same_everywhere():
    # 规则、说明、料文件写法、派工和格式检查各写一份。有一处没改，写手就会照旧停掉没有义务或事件日不到 571 的题。
    for path in ("AGENTS.md", "README.md", "ops/dispatch/__main__.py", "ops/dispatch/roster.py", "ops/research/screen.py", "ops/research/evidence.py"):
        said = pathlib.Path(path).read_text()
        assert all(word in said for word in ("谁付钱", "为何还付", "推断", "日历天", "40")), path
        assert path.endswith("evidence.py") or "必须成交方" not in said, path


def test_unexamined_evidence():
    done = {"结论": "停", "成绩": 0}
    wait = {"开考": False, "结论": "没看清", "差": "缺原始凭据", "再开": 600, "成绩": None, "净t": None}
    old = {"独验": {}, "开发": {"旧": done}}
    book = old | {"开发": {"旧": done | {"说明": "补记"}, "新": wait}}
    assert not list(checks["records"](old, book))
    receipt = {k: v for k, v in wait.items() if k != "开考"}
    pending = old | {"开发": {"旧": done, "新": receipt}}
    assert not list(checks["records"](old, pending))
    assert list(checks["records"](pending, old | {"开发": {"旧": done, "新": done}}))
    for row in (done, ["停"], wait | {"成绩": 0}, wait | {"净t": 0}, wait | {"差": ""}, wait | {"再开": None},
                wait | {"再开": "待核"}, wait | {"开考": True}):
        assert list(checks["records"](book, old | {"开发": {"旧": done, "新": row}}))


@pytest.mark.parametrize("span,day,ok", [
    (["2022-08-25", "2022-09-01"], None, True),
    (["2022-08-24", "2022-08-26"], None, False),
    (["2022-09-01", "2023-01-01"], None, False),
    (["2023-01-01", "2023-01-06"], None, True),
    (["2023-01-05", "2023-01-07"], None, False),
    (["2025-06-28", "2026-03-01"], None, True),
    (["2025-06-27", "2025-06-29"], None, False),
    (["2026-02-28", "2026-03-02"], None, False),
    (["2026-11-01", "2026-12-01"], "2025-01-01", False),
    (["2027-02-01", "2027-03-01"], "2027-01-31", True),
    (["2027-02-01", "2027-03-01"], "2027-02-01", False),
    (["2027-02-01", "2027-03-01"], "2027-01-32", False),
    (["2027-02-01", "2027-03-01"], None, False),
    ([["2025-09-01", "2025-10-01"], ["2026-05-01", "2026-06-01"]], None, False),
])
def test_new_registration_only(span, day, ok):
    row = BOOK["独验登记"]["A"] | {"策略文件": "New.py", "开发区间": ["2024-04-01", "2024-08-01"], "检验区间": span, "登记日期": day}
    new = BOOK | {"独验登记": dict(BOOK["独验登记"], 新=row)}
    assert (not list(checks["records"](BOOK, new))) == ok
    if span == ["2026-11-01", "2026-12-01"]:
        # 旧登记后交卷，不回头重定独立窗口。
        assert not list(checks["records"](new, new | {"独验": dict(new["独验"], 新=[])}))


@pytest.mark.parametrize("change,ok", [
    ({}, True), ({"按量成交": "限价严格穿价才成交"}, True),
    ({"独立日数": 39}, False), ({"认得出": .2999}, False),
    ({"按量成交": "限价触及即成交"}, False), ({"按量成交": "市价按本根收盘价"}, False),
])
def test_development_execution_model(change, ok):
    row = {"谁付钱": "赶着退出的人，推断", "为何还付": "期限反复到期", "原始凭据": "https://data.binance.vision/",
           "当时可见": "仅用当时已收完的小时线", "按量成交": "市价按下一根开盘价加成本",
           "独立日数": 40, "有数天数": 571, "认得出": .3, "开考": True, "结论": "停", "成绩": 0}
    assert (not list(checks["development"]({}, {"开发": row | change}))) == ok
