"""原生缺口：GitHub 不核对策略私有接口的许可范围。用隔离样例确认许可迁到 BouncePair.py 后，仍只认同名类里原样的 bot_start。"""
import ast, pathlib, runpy, pytest

checks = runpy.run_path(".github/check_repo.py")


@pytest.mark.parametrize("name,added,blocked", [
    ("BouncePair", "", False),
    ("BouncePair", "\n        pass", True),  # 方法内多一行
    ("AllDown", "", True),  # 文件改了名，类名没改
])
def test_migrated_bot_start(tmp_path, monkeypatch, name, added, blocked):
    path = pathlib.Path("user_data/strategies/BouncePair.py")
    source = (path if path.exists() else path.with_name("AllDown.py")).read_text()
    method = next(ast.get_source_segment(source, node) for node in ast.walk(ast.parse(source)) if getattr(node, "name", "") == "bot_start")
    monkeypatch.chdir(tmp_path)
    path.parent.mkdir(parents=True)
    pathlib.Path("user_data/config-production.public.json").write_text('{"strategy":"BouncePair"}')
    path.write_text(f"class {name}:\n    {method}{added}\n")
    assert any(checks["strategy"](path, ast.parse(path.read_text()), set())) == blocked


def test_native_fee():
    # 防回放悄悄压低双边成本。检查原生参数本身，策略换名不影响。
    tree = ast.parse(pathlib.Path("tests/test_native.py").read_bytes())
    fees = [ast.literal_eval(node.elts[i+1]) for node in ast.walk(tree) if isinstance(node, ast.List)
            for i, item in enumerate(node.elts) if getattr(item, "value", None) == "--fee"]
    assert fees and all(float(fee) >= 0.0005 for fee in fees)


@pytest.mark.parametrize("field", ["真钱", "独验", "已揭区间"])
def test_append_only(field):
    old = {"独验": {}, field: {"a": [1]}}
    assert list(checks["records"](old, {"独验": {}}))


def test_share():
    book = {"独验": {"a": []}, "独验登记": {"a": {"登记Issue": 1, "误判份额": checks["Decimal"]("0.002501")}}}
    assert list(checks["records"]({"独验": {}}, book))
