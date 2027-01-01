"""原生缺口：GitHub 无法判断本仓规则冲突、策略的入场许可边界、入场标签是否过了独验、检验区间是否独立、台账只增和同 PR 混改。"""
import ast, datetime, hashlib, ipaddress, json, os, re, runpy, subprocess
from collections import Counter
from decimal import Decimal
from pathlib import Path
from urllib.parse import unquote

ROOT = Path.cwd()
RULES = {"AGENTS.md", "README.md", ".gitignore"}
LEDGER = "ops/research/登记.json"
CONFIG = "user_data/config-production.public.json"
CODE = re.compile(r"user_data/(?:strategies/|(?:DeepBid|deepbid_(?:live|feed|review|budget|sent))\.py$|deepbid_exclude\.json$)|ops/research/.*\.py$")
# 别的检查和测试，CI 拿主线旧版再跑一遍，放宽了也过不去。只有这三样没有旧版兜底。
COMMON = re.compile(r"\.github/workflows/|ops/risk/|user_data/adverse\.py$")
PRIVATE = re.compile(r"-----BEGIN [A-Z0-9 -]*PRIVATE KEY-----")
BINANCE = re.compile(r"(?a:\b(?![0-9a-fA-F]{64})[0-9a-zA-Z]{64}\b)")  # 排除仓内的十六进制摘要
ORDER = re.compile(r"(?:fapi\w*(?:post|delete|put)|create|cancel|edit|modify|amend|replace)\w*order\w*", re.I)
ADDRESS = re.compile(r"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9.])|(?<![\w:])[\da-fA-F:]*:[\da-fA-F:]*:[\da-fA-F:]+(?![\w:])")


def sensitive(line):
    if PRIVATE.search(line) or BINANCE.search(line): return "像私钥"
    for value in ADDRESS.findall(line):
        if re.fullmatch(r"\d*::\d+", value): continue
        try:
            if str(ipaddress.ip_address(value)) not in {"0.0.0.0", "127.0.0.1"}:
                return "像 IP 地址"
        except ValueError:
            continue
    return False


def literal(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str): return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add): return literal(node.left) + literal(node.right)
    if isinstance(node, ast.JoinedStr): return "".join(map(literal, node.values))
    if isinstance(node, ast.FormattedValue): return literal(node.value)
    if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "join" and len(node.args) == 1:
        return literal(node.func.value).join(map(literal, getattr(node.args[0], "elts", [])))
    return "?"  # 未知片段不能当空串拼成另一个方法名


def strategy(path, tree, peers):
    allowed, reads = set(), set()
    # 入口只给生产配置正在用的那一个策略，换下的旧文件还带着就报错。文件要直属策略目录，并和类同名。
    # Freqtrade 只按类名加载，不看文件名，所以类名对上的每一处都必须带着，没有也报错。同名方法后写的算数。
    for cls in (node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)
                and node.name == load(Path(CONFIG).read_bytes())["strategy"]):
        fn = path == Path("user_data/strategies", cls.name + ".py") and next(
            (node for node in reversed(cls.body) if isinstance(node, ast.FunctionDef) and node.name == "bot_start"), None)
        # 只认现有许可方法的完整源码，不带装饰器，不允许扩展。
        if fn and not fn.decorator_list and hashlib.sha256(ast.get_source_segment(path.read_text(), fn).encode()).hexdigest() == "458a1975d7beaf76f0b7de0b3e792f50d944464c277a1742837670398baddb3f":
            allowed.update(ast.walk(fn))
        else:
            yield cls.lineno, "生产策略没有原样带上 bot_start 那段入场许可。全停锁上后，开仓单仍可能发出去。请从 main 的生产策略原样抄来，文件和类同名。"
        # 认回止损和在途单只需读交易所。不能借这两处许可发单、撤单或改单。
        for fn in cls.body:
            if isinstance(fn, ast.FunctionDef) and fn.name in {"_stop", "_exit_read"} and not fn.decorator_list:
                reads.update(ast.walk(fn))
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] + [getattr(node, "module", None) or ""]
            if getattr(node, "level", 0) or any(set(n.split(".")) & peers for n in names):
                yield node.lineno, "策略依赖仓内模块。独立加载会失败。请把决策放回同一个文件。"
        name = getattr(node, "attr", getattr(node, "id", ""))
        if node in reads and name in {"_api", "_exchange"}: continue
        if ORDER.fullmatch(literal(node)) or node in reads and ORDER.fullmatch(name):
            yield node.lineno, "策略调用交易写接口，可能绕过入场许可或重复下单。请交给 Freqtrade 执行。"
        elif node not in allowed and name.startswith(("_exchange", "_api", "fapi")):
            yield node.lineno, "策略使用未登记的私有接口。升级可能改变下单行为。请改用公开接口，换下的生产策略请删掉文件。"


def exclusions():
    # 排榜时用的是上月原件。只读研究脚本中的常量，不导入或执行它。
    tree = ast.parse(Path("ops/research/screen.py").read_bytes())
    value, = [stmt.value for stmt in tree.body if isinstance(stmt, ast.Assign)
              and any(ast.unparse(t) == "(SINCE, STOCKS)" for t in stmt.targets)]
    since, call = value.elts
    if not (isinstance(call, ast.Call) and not call.args and not call.keywords
            and isinstance(call.func, ast.Attribute) and call.func.attr == "split"):
        raise ValueError("请核对月榜排除规则")
    return {"since": ast.literal_eval(since), "stocks": ast.literal_eval(call.func.value).split()}


def check(path, tracked, peers):
    if ((path.parent == Path(".") and path.name not in RULES)
            or any(part.startswith(".") and part != ".github" for part in path.parts[:-1])
            or path.name.lower() in {"claude.md", "claude.local.md", "agents.override.md", "agents.md", "gemini.md"}
            and path.as_posix() != "AGENTS.md"):
        yield 1, "规则入口不唯一。派工可能读取冲突规则。请移除额外入口或将普通文件移入子目录。"
    if path == Path("user_data/deepbid_exclude.json") and load(path.read_bytes()) != exclusions():
        yield 1, "月榜排除规则与同版 screen.py 不符。请从原件重生成排榜名单。"
    raw = path.read_bytes()
    text = raw.decode(errors="replace")
    if path.as_posix() == "AGENTS.md" and len(raw) > 9141:
        yield 1, "AGENTS.md 超过 9141 字节。规则越写越长，没人照做。先删说不出挡过什么的，再加新的。"
    for number, line in enumerate(text.splitlines(), 1):
        if path.as_posix() == "ops/compose.yaml" and re.search(
                r"""\bFREQTRADE__(?:MARGIN_MODE\b|POSITION_ADJUSTMENT_ENABLE\b|EXCHANGE__\w+__SETMARGINMODE\b|FORCE(?:_ENTRY|BUY)_ENABLE["']?\s*[:=]\s*["']?(?:true|t|1)\b)""",
                line.split("#", 1)[0], re.I):
            yield number, "逐仓和仓位调整只从生产配置读取，环境也不能打开手动开仓。请移除覆盖，防止越过最小仓或绕过策略下单。"
        if kind := sensitive(line):
            yield number, f"这一行{kind}"
            return
    if path.suffix.lower() == ".md":
        for match in re.finditer(r'\]\(\s*(<[^>]+>|[^\s)]+)|^ {0,3}\[[^\]]+\]:\s*(\S+)', text, re.M):
            url = (match[1] or match[2]).strip("<>")
            if re.match(r"\w+:|//|#", url):
                continue
            target = unquote(re.split("[?#]", url)[0])
            dest = ((ROOT if target.startswith("/") else path.parent) / target.lstrip("/")).resolve()
            if dest not in tracked:
                yield text.count("\n", 0, match.start()) + 1, "文档链接失效。复核者找不到依据。请指向已入库文件或目录。"
    if path.suffix == ".py":
        tree = ast.parse(raw)
        if path.parts[:1] == ("user_data",) and CODE.match(path.as_posix()):
            yield from strategy(path, tree, peers)


def git(*args):
    return subprocess.check_output(["git", *args]).decode()


def unique(pairs):
    found = {}
    for key, value in pairs:
        if key in found:
            raise SystemExit(f"台账或生产配置有重复键 {key}。后一条会盖掉前一条。请只留一条，台账的新记录另起键名。")
        found[key] = value
    return found


def load(raw):
    return json.loads(raw, parse_float=Decimal, object_pairs_hook=unique)


def real_span(v):
    # 只收 ISO 完整日，再按真实日历读。没有的日子（如 9 月 31 日）算写错，否则区间里可能一天样本都没有。
    try:
        return type(v) is list and len(v) == 2 and all(
            re.fullmatch(r"20\d\d-\d\d-\d\d", day) and datetime.date.fromisoformat(day) for day in v) and v[0] < v[1]
    except (TypeError, ValueError):
        return False


def spans(v):
    # 单独一段写成两个日期也收，main 上已登记的不用改。
    return [v] if real_span(v) else v if type(v) is list and v != [] and all(map(real_span, v)) else []


# 独验登记里新题号必填的字段和写法。区间是 UTC 左闭右开的两个日期，同已揭区间的前两项，检验和开发都可列几段。
# 人只收这两个名字，换个写法就认不出是同一个人。
TRIAL = {
    "误判份额": lambda v: type(v) is Decimal and v > 0,
    "登记Issue": lambda v: type(v) is int and v > 0,
    "检验区间": spans,
    "开发区间": spans,
    "写的人": ("大将军", "军师").__contains__,
    "判的人": ("大将军", "军师").__contains__,
    "策略提交": lambda v: isinstance(v, str) and re.fullmatch("[0-9a-f]{40}", v),
    "策略文件": lambda v: str(v).endswith(".py"),
    "笔数": lambda v: type(v) is int and v >= 0,
    "净额": lambda v: type(v) in (int, Decimal),
    "p值": lambda v: type(v) is Decimal and 0 <= v <= 1,
}


def allowed_test(row):
    # 左闭右开。登记当天不整天可用，旧开发日不能靠倒填登记日变成新样本。
    day = row.get("登记日期")
    after = real_span(["2026-12-31", day])
    return all("2022-08-25" <= a and b <= "2023-01-06" or
               "2025-06-28" <= a and b <= "2026-03-01" or
               after and day < a for a, b in spans(row["检验区间"]))


def development(old, new):
    missing = None
    # 旧成绩不追填。没开考的补齐证据后第一次出成绩，仍是新题。
    for key, row in new.items():
        was = old.get(key)
        if row == was or key in old and not isinstance(was, dict):
            continue
        if was and "原始凭据" not in was and was.get("开考") is not False and not was.get("再开"):
            continue
        if not isinstance(row, dict):
            yield f"开发 {key} 请用含开考证据的新登记格式。"
            continue
        def text(field):
            v = row.get(field)
            return v.strip() if isinstance(v, str) else ""

        # 跑满只许原题再开一次。首次可能已开考却因成交不足不披露成绩，再开也可能因识别率不足没开考。
        if row.get("开考") is False or "再开" in row:
            started, need = row.get("开考", False), row.get("再开")
            prior = was and was.get("再开")
            if "再开" in row:
                valid = type(need) is int and need > 0 and (not prior or need == prior)
            else:
                span = row.get("有数天数")
                valid = (type(prior) is int and type(span) is int and 0 < prior <= span
                         and text("题") and row["题"] == was.get("题") and row.get("理") == was.get("理"))
            if (not valid or type(started) is not bool or row.get("结论") not in ("没看清", "样本不足")
                    or not text("差") or any(row.get(k) is not None for k in ("成绩", "净t", "净额", "笔数", "每笔净基点"))):
                yield f"开发 {key} 样本不足只记缺项「差」，不填成绩。首轮在「再开」写要满几个有数的日历天，不写事件日，同题达到后只许再考一次。"
                continue
            if not started and not (was and was.get("开考") is True):
                continue
        if missing is None:
            # 主线复查在待合目录运行，凭据口径必须跟检查脚本来自同一个版本。
            missing = runpy.run_path(str(Path(__file__).resolve().parents[1] / "ops/research/evidence.py"))["missing"]
        lack = missing(row)
        if not lack and row.get("开考") is True and "再开" not in row and "必须成交方" not in row:
            odds = row.get("认得出")
            if row["独立日数"] < 40 or type(odds) not in (int, float, Decimal) or not .3 <= float(odds) <= 1:
                yield f"开发 {key} 独立事件日须满 40，识别率按有数日历天算，至少三成。"
        if lack:
            yield f"开发 {key} 请先写谁付钱（没有义务的标明推断）、为何还付、数据来源链接、当时已收完的数据、独立日数及按量成交假设（市价下一根开盘加成本，限价严格穿价）。"


class TrialSyntax(ast.NodeTransformer):
    """去掉说明和空语句。局部名按绑定次序比较，保留外部接口和策略属性。"""
    def generic_visit(self, node):
        if isinstance(node, ast.Pass) or isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            return None
        super().generic_visit(node)
        if not isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef)):
            return node
        body = [part for stmt in node.body for part in ast.walk(stmt)]
        # 闭包、遮蔽、按名取值等情况，不能把同名的读写都算成同一个局部变量。
        complex_scope = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef,
                         ast.comprehension, ast.Global, ast.Nonlocal, ast.alias, ast.ExceptHandler, ast.Match)
        if any(isinstance(n, ast.Name) and n.id in {"locals", "globals", "vars", "eval", "exec"} for n in body):
            return node
        module = isinstance(node, ast.Module)
        if not module and any(isinstance(n, complex_scope) for n in body):
            return node
        args = set() if module else {n.arg for n in ast.walk(node.args) if isinstance(n, ast.arg)}
        reads = {n.id for n in body if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Store)}
        node.body = [s for s in node.body if not (
            isinstance(s, ast.Assign) and isinstance(s.value, ast.Constant) and len(s.targets) == 1
            and isinstance(s.targets[0], ast.Name) and not s.targets[0].id.startswith("__")
            and s.targets[0].id not in reads | args)]
        if module:
            return node
        names = [n for stmt in node.body for n in ast.walk(stmt) if isinstance(n, ast.Name)]
        bindings = {}
        for n in names:
            if isinstance(n.ctx, ast.Store) and n.id not in args:
                bindings.setdefault(n.id, f"@{len(bindings)}")
        for n in names:
            n.id = bindings.get(n.id, n.id)
        return node


def trial_code(row):
    # 和 recheck.prepare 一样，取登记提交中的唯一路径。只解析，不加载策略。
    rev, path = row["策略提交"], row["策略文件"]
    files = git("ls-tree", "-r", "-z", "--name-only", rev).split("\0")
    found = [f for f in files if f == path] or [f for f in files if Path(f).name == path]
    if len(found) != 1:
        raise ValueError("策略路径不唯一或不存在")
    tree = ast.parse(git("show", f"{rev}:{found[0]}"))
    TrialSyntax().visit(tree)
    # 换文件名、类名、注释和排版都不改变信号，保留参数、运算和调用。
    names = {cls.name: f"#{i}" for i, cls in enumerate(tree.body) if isinstance(cls, ast.ClassDef)}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name in names:
            node.name = names[node.name]
        elif isinstance(node, ast.Name) and node.id in names:
            node.id = names[node.id]
    return hashlib.sha256(ast.dump(tree).encode()).digest()


def records(old, new, *, source=None):
    yield from development(old.get("开发", {}), new.get("开发", {}))

    def entries(name, part):
        if name == "开发" and part:
            # 停考的料丢了结论会再考。新行看「结论」，旧行看首项，其余说明可补。
            return ((k, v[:1] if isinstance(v, list) else "停") for k, v in part.items()
                    if isinstance(v, dict) and v.get("结论") == "停"
                    or isinstance(v, list) and v and str(v[0]).startswith("停"))
        if name == "独验登记" and part:
            return ((k, v | {"归档缺": 0} if isinstance(v, dict) else v) for k, v in part.items())
        return part.items() if isinstance(part, dict) else part

    # ops/board.py 把每条独验拆成三项，份额和编号只能另放独验登记，同样只增。
    for name in ("独验", "真钱", "已揭区间", "独验登记", "开发"):
        # 按原文和条数比，true 改成 1、重复行删成一行都算改。
        was, now = (Counter(json.dumps(row, ensure_ascii=False, sort_keys=True, default=repr)
                            for row in entries(name, part))
                    for part in (old.get(name, []), new.get(name, [])))
        for row in was - now:
            yield f"{name}的旧记录被改、删或去重：{row[:60]}。判卷和真钱依据会对不上。请恢复原文，更正或重测另加一条。"
    book = new.get("独验登记", {})
    # 旧独验和旧登记不回头改，只查新增的题号。
    fresh = (new["独验"].keys() - old["独验"].keys()) | (book.keys() - old.get("独验登记", {}).keys())
    codes = {}
    if fresh and source:
        for key, row in book.items():
            if not all(TRIAL[field](row.get(field)) for field in ("策略提交", "策略文件")):
                continue  # 旧登记没有代码的沿用同名和已揭区间检查，新登记缺项另报。
            try:
                codes[key] = source(row)
            except (subprocess.CalledProcessError, ValueError, SyntaxError):
                yield f"独验 {key} 无法核对登记提交中的策略代码，不能排除重复检验。请核对提交和策略文件路径。"
    for key in sorted(fresh):
        lack = "、".join(field for field, fits in TRIAL.items() if not fits(book.get(key, {}).get(field)))
        if lack:
            yield f'独验 {key} 的{lack}缺失或写法不对。合计误判算不清，检验是否独立也看不出。请在独验登记的同一题号下补齐：误判份额如 0.0125（即 1.25%），登记Issue 和笔数写整数，净额写数字，p值写小数，检验区间如 ["2025-07-01", "2025-09-01"]，开发区间如 [["2024-04-01", "2024-08-01"]]，可列几段，写的人和判的人写大将军或军师，策略提交写 40 位小写十六进制字符串，策略文件写 .py 路径。'
        else:
            row, name = book[key], Path(book[key]["策略文件"]).stem
            # 同题重复计入同一天可能压低 p 值。按起点排序后只需比较相邻两段，UTC 左闭右开，首尾相接合法。
            ordered = sorted(spans(row["检验区间"]))
            if key not in old.get("独验登记", {}) and not allowed_test(row):
                yield f"独验 {key} 新检验只用两段预留日或登记日期之后的新增日。请核 UTC 左闭右开区间，新增日须填登记日期。"
            # 同名仍拦。相同代码还要追溯旧名下的开发、检验和已揭区间。
            names = {name} | {Path(book[k]["策略文件"]).stem for k, code in codes.items() if code == codes.get(key)}
            for what, (a, b), (c, d) in (
                    *(("同题检验区间", test, span) for test, span in zip(ordered, ordered[1:])),
                    *(("开发区间", test, span) for test in spans(row["检验区间"]) for span in spans(row["开发区间"])),
                    *(("封存段", span, ("2022-09-01", "2023-01-01")) for part in ("检验区间", "开发区间") for span in spans(row[part])),
                    *((f"同名或同代码策略{part}里的", test, span) for test in spans(row["检验区间"]) for other, was in book.items()
                      if other != key and Path(str(was.get("策略文件"))).stem in names
                      for part in ("开发区间", "检验区间") for span in spans(was.get(part))),
                    *(("它在已揭区间里的", test, span[:2]) for test in spans(row["检验区间"]) for span in old.get("已揭区间", [])
                      if any(re.search(rf"\b{re.escape(alias)}\b", str(span[2:]), re.A) for alias in names))):
                if a < d and c < b:
                    yield f"独验 {key} 的 {a} 至 {b} 碰到{what} {c} 至 {d}。看过的时间再赢不算独立，封存段要留到加仓前。请换一段没看过的时间，另行登记再检验。"
            if new["独验"].get(key, [None])[-1:] == [True] and not (row["净额"] > 0 and row["p值"] <= min(row["误判份额"], Decimal("0.0125"))):
                yield f"独验 {key} 判过，但 p值 {row['p值']}、误判份额 {row['误判份额']}、净额 {row['净额']} 对不上。没赢过运气的会拿到真钱。净额大于零、p 值不超过登记份额和 0.0125 才能判过，请照数改结论。"
            if row["写的人"] == row["判的人"]:
                yield f"独验 {key} 写的人和判的人都是{row['判的人']}。自己判自己的卷，错处容易放过。请由另一方从原始数据重算。"
    if fresh:
        totals = Counter()
        for key, result in new["独验"].items():
            if TRIAL["误判份额"](share := book.get(key, {}).get("误判份额")):
                totals[result[0][:4] if result else ""] += share
        for year, total in totals.items():
            if total > Decimal("0.05"):
                yield f"{year} 年误判份额合计 {total} 超过 0.05。靠运气过关的候选会拿到真钱。请缩小这次新加的份额。"


def tags(tree):
    # 只看写进 enter_tag 的值，读取和清空不管。拼出来的标签对不上台账，给空值报错。
    # 认列赋值、属性赋值、assign 和接管成交时的 Trade(enter_tag=值)。后写的会换掉先写的，所以每处都查。
    for node in ast.walk(tree):
        for column, value in (
                [(getattr(target, "slice", None) or ast.Constant(getattr(target, "attr", None)), node.value)
                 for target in getattr(node, "targets", None) or [node.target]] if isinstance(node, (ast.Assign, ast.AugAssign)) else
                [(ast.Constant(word.arg), word.value) for word in node.keywords]
                if isinstance(node, ast.Call) and (getattr(node.func, "attr", None) == "assign"
                                                  or getattr(node.func, "id", None) == "Trade") else []):
            column = column.elts[-1] if isinstance(column, ast.Tuple) and column.elts else column
            names, cells = ((column.elts, getattr(value, "elts", [value] * len(column.elts)))
                            if isinstance(column, (ast.List, ast.Tuple)) else ([column], [value]))
            for name, cell in zip(names, cells):
                if getattr(name, "value", None) == "enter_tag" and getattr(cell, "value", True):
                    yield node.lineno, cell.value if isinstance(cell, ast.Constant) and not isinstance(node, ast.AugAssign) else None


def deepbid(config, book):
    rules = config.get("撤下", {})
    if "deepbid" not in config and "DeepBid" not in rules: return
    switch = config.get("deepbid")
    if not isinstance(switch, dict) or type(switch.get("enabled")) is not bool or switch.get("start") != "next_utc_hour":
        yield CONFIG, 1, "DeepBid 需明确启停，首次启用从下一 UTC 整点起算。"
    orders, timeout = config.get("order_types", {}), config.get("unfilledtimeout", {})
    ratio = config.get("custom_price_max_distance_ratio")
    if not (orders.get("entry") == "limit" and config.get("order_time_in_force", {}).get("entry") == "PO"
            and timeout.get("entry") == 60 and timeout.get("unit") == "minutes"
            and type(ratio) in (int, Decimal) and ratio == 1):
        yield CONFIG, 1, "DeepBid 要用只挂单限价买入，满一小时撤换。不能让原生距离限制把远价改近。"
    if not (orders.get("stoploss_price_type") == "mark"
            and all(orders.get(k) == "market" for k in ("stoploss", "exit", "force_exit", "emergency_exit"))):
        yield CONFIG, 1, "DeepBid 止损只认标记价，平仓和止损都用市价。"
    if config.get("stake_amount") != Decimal(".0001") or config.get("max_open_trades") != -1:
        yield CONFIG, 1, "保留原最小仓占位值，数量逐币按原生规则取最小量。第六仓起照常持有和保护。"
    rule = rules.get("DeepBid")
    expected = {"成交日": 8, "日均基点": 200, "漏成基点": 2000, "日亏基点": 100}
    if rule != expected or any(type(v) is not int for v in rule.values()):
        yield CONFIG, 1, "DeepBid 撤下条件应当按 8 个成交日、日均 200 基点、漏成 2000 基点、单日账户亏损 100 基点登记。"
    line = book.get("策略索引", {}).get("DeepBid", {}).get("撤下线") or ""
    if not all(s in "".join(line.split()) for s in ("满8个成交日", "日均低于+2%", "应成未成超过20%", "单日账户亏损超过1%")):
        yield LEDGER, 1, "DeepBid 台账与执行规格的三项撤下条件未对齐。"


def pull(paths, base):
    changed = git("diff", "--no-renames", "--name-only", "-z", base).split("\0")
    mixed = [p for p in changed if COMMON.match(p)]
    if mixed and any(map(CODE.match, changed)):
        yield mixed[0], 1, "通用检查、不利价复算或全停，与策略或研究代码同在一个 PR。检查可能为这个策略放宽。请拆成两个 PR。"
    # 旧台账不查重复键，否则 main 上万一有，修它的 PR 也过不了。
    old = json.loads(git("show", f"{base}:{LEDGER}"), parse_float=Decimal)
    new = load(Path(LEDGER).read_bytes())
    for message in records(old, new, source=trial_code):
        yield LEDGER, 1, message
    config = load(Path(CONFIG).read_bytes())
    yield from deepbid(config, new)
    # 即便写着逐仓，也不能关闭交易所设置逐仓的能力。
    exchange = config.get("exchange", {})
    modes = [exchange.get(k, {}).get("has", {}) for k in ("ccxt_config", "ccxt_sync_config", "ccxt_async_config")]
    modes.append(exchange.get("_ft_has_params", {}).get("exchange_has_overrides", {}))
    if not (config.get("margin_mode") == "isolated" and all(m.get("setMarginMode", True) is True for m in modes)
            and config.get("position_adjustment_enable") is False and "分步" not in config
            and all(config.get(k, False) is False for k in ("force_entry_enable", "forcebuy_enable"))
            and config.get("order_types", {}).get("stoploss_on_exchange") is True):
        yield CONFIG, 1, "生产配置必须逐仓、启用交易所止损、关闭仓位调整和手动开仓、删除分步配置，防止裸仓或绕过最小仓。"
    for path in paths:
        if path.suffix == ".py" and (path.parts[:2] == ("user_data", "strategies") or path == Path("user_data/deepbid_live.py")):
            # 改过的策略一个标签都没写，按缺失报错。
            for line, tag in list(tags(ast.parse(path.read_bytes()))) or [(1, None)] * (path.as_posix() in changed):
                name = str(tag).split(".")[0]  # 组合里的几个信号写成 候选号.序号，一起登记、一起检验、一起撤下
                said, rule = new["策略索引"].get(name, {}), config.get("撤下", {}).get(name)
                live = path.as_posix() == f"user_data/strategies/{config.get('strategy')}.py"
                limits = re.findall(r"([+-]?\d+)\s*(天|bp|笔)", (said.get("撤下线") or "").replace("−", "-"))
                # 策略直接读取 rule["天"]。漏写会报错，布尔值 False 也会被 Python 当成 0 天。
                if not (said.get("加仓线") and said.get("撤下线")) or live and (
                        not isinstance(rule, dict) or type(rule.get("天")) is not int or
                        set(rule.items()) != {("基点" if unit == "bp" else unit, int(value)) for value, unit in limits}):
                    yield path, line, f"入场标签 {tag or '缺失或不是字面量'}，查不到加仓线和撤下线，或和生产配置「撤下」不一样。亏到哪里停没有依据，没写进「撤下」的实盘一单都不开、也没人报。请写字面量 enter_tag，策略索引和「撤下」写同一组数。"
                if not new["规则基线"].get(name) and new["独验"].get(name, [None])[-1] is not True:
                    yield path, line, f"入场标签 {tag or '缺失或不是字面量'}，独验没有通过，规则基线里也没有。没验证过的信号会拿真钱开仓。请先通过独立检验，或事先登记进规则基线。"


if __name__ == "__main__":
    paths = [Path(p) for p in subprocess.check_output(["git", "ls-files", "-z"]).decode().split("\0") if p]
    tracked = {q for p in paths for q in (p.resolve(), *p.resolve().parents) if q == ROOT or ROOT in q.parents}
    peers = {"ops", "strategies"} | {p.stem for p in paths if p.parts[:2] == ("user_data", "strategies")}
    errors = 0
    for path in paths:
        for line, message in check(path, tracked, peers):
            print(f"{path}:{line}", message)
            errors += 1
    # 没给 BASE 就用检出时取回的 origin/main。缺历史直接报错，不跳过。
    base = git("merge-base", os.environ.get("BASE") or "origin/main", "HEAD").strip()
    for path, line, message in pull(paths, base):
        print(f"{path}:{line}", message)
        errors += 1
    raise SystemExit(bool(errors))
