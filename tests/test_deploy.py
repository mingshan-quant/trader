import pytest, re, subprocess, sys
from pathlib import Path

# 在假主机上真跑换版脚本、compose 文件、守护代码和 git（镜像里没有才用下面的假 git）。
# 假的：docker、交易所、Freqtrade 主循环。每来一条 docker 命令，在跑的容器各走一轮，所以不用真等。HOME 和 PATH 都换成临时目录，碰不到真服务。
# CASES 每条先摆好现场再换版，断言全是单独一行的 [ ]，错一条就停。被测的是 bash，所以用例也写成 bash。
HOST, CASES = r'''
set -euo pipefail
export T=$1 PYTHON=$2
export PYTHONUSERBASE=$("$PYTHON" -m site --user-base)  # 官方镜像的依赖装在 ~/.local，换了 HOME 也要找得到
export HOME=$T/home D=$T/home/deploy R=$T/home/risk PATH=$T/bin:$PATH GIT_CONFIG_NOSYSTEM=1 LIMIT=6 ROUND=8 MISS=1 STEP=0
mkdir -p "$T/bin" "$T/lib" "$T/src/ops" "$T/src/user_data" "$HOME/exchange"
cp -R ops/compose.yaml ops/compose.drill.yaml ops/risk ops/deploy "$T/src/ops"
cp -R user_data/strategies user_data/config-production.public.json "$T/src/user_data"
cp README.md "$T/src"; chmod -R u+w "$T/src"
# 最多仓数、撤下标签、镜像摘要、策略文件名，用例自己定，不跟主线走。主线一变，写死的替换就落空，以后每个 PR 都红。
"$PYTHON" - "$T/src" <<'EOF'
import json, re, sys
from pathlib import Path
top = Path(sys.argv[1]); conf = top/"user_data/config-production.public.json"; c = json.loads(conf.read_text())
if c["strategy"] != "BouncePair": (top/"user_data/strategies"/(c["strategy"] + ".py")).rename(top/"user_data/strategies/BouncePair.py")
c.update(strategy="BouncePair", max_open_trades=1, position_adjustment_enable=True, 分步={"ETHBreak":{"头":1650, "每份":142.0, "最多":1000}}); c["unfilledtimeout"]["entry"] = 5; c.setdefault("撤下", {}).update(FailedBounce={}, ETHBreak={})
conf.write_text(json.dumps(c, ensure_ascii=False, indent=2))
yaml = top/"ops/compose.yaml"; yaml.write_text(re.sub("sha256:[0-9a-f]{64}", "sha256:3" + "0" * 63, yaml.read_text()))
EOF
echo '{"exchange": {"key": "k", "secret": "s"}, "api_server": {"username": "u", "password": "p"}}' > "$HOME/exchange/ft.json"
echo '{"boxes": {}, "venue": {"held": {}, "stops": [], "equity": "100", "wallet": "100", "down": 0, "noise": 0}, "plot": []}' > "$T/world.json"
printf '#!/bin/sh\nexec "%s" -S -B "%s/docker.py" "$@"\n' "$PYTHON" "$T/bin" > "$T/bin/docker"
printf '#!/bin/sh\n' > "$T/bin/chown"
printf '#!/bin/sh\n[ "$1" != 1 ] || /bin/sleep 1\nexec docker _ pass\n' > "$T/bin/sleep"  # 等一会儿，就是在跑的容器各走一轮
command -v git > /dev/null || printf '#!/bin/sh\nexec "%s" -S -B "%s/git.py" "$@"\n' "$PYTHON" "$T/bin" > "$T/bin/git"
command -v flock > /dev/null || printf '#!/bin/sh\nexec "$PYTHON" -ISB -c "import fcntl,sys; fcntl.flock(int(sys.argv[1]),fcntl.LOCK_EX | fcntl.LOCK_NB)" "$2" 2>/dev/null\n' > "$T/bin/flock"
chmod +x "$T"/bin/*

cat > "$T/lib/ccxt.py" <<'EOF'
import json, time
from pathlib import Path
class OperationFailed(Exception): pass
class binanceusdm:
    def __init__(self, keys): pass
    def __getattr__(self, name):
        venue = json.loads((Path(__file__).parents[1]/"world.json").read_text())["venue"]
        if venue["down"]: raise OperationFailed
        rows = [dict(symbol=s, positionAmt=q) for s, q in venue["held"].items()]
        return lambda *a: dict(
            fapiPublicGetTime=dict(serverTime=int(time.time() * 1000)), fapiPrivateGetIncome=[], fapiPrivateGetOpenOrders=[],
            fapiPrivateV2GetAccount=dict(multiAssetsMargin=False, totalMarginBalance=venue["equity"], totalWalletBalance=venue["wallet"], positions=rows),
            fapiPrivateV3GetPositionRisk=rows, fapiPrivateGetOpenAlgoOrders=venue["stops"])[name]
EOF

cat > "$T/bin/docker.py" <<'EOF'
import fcntl, json, os, re, sqlite3, subprocess, sys, time, traceback
from calendar import timegm
from pathlib import Path
from types import SimpleNamespace as Space
T, cmd = Path(__file__).parents[1], sys.argv[1:]
sys.path.insert(0, str(T/"lib"))
import ccxt
gate = open(T/"gate", "w"); fcntl.flock(gate, fcntl.LOCK_EX)  # 一次一条命令
world = json.loads((T/"world.json").read_text())
boxes, venue, plot = world["boxes"], world["venue"], world["plot"]
LABEL = "com.docker.compose."
STUCK = "freqtrade.freqtradebot - WARNING - Unable to exit trade AAVE/USDT:USDT: "

def save(): (T/"world.json").write_text(json.dumps(world))
def say(box, text): box["log"] += [[int(time.time()), line] for line in text.splitlines()]
def find(project, service=None): return [b for b in boxes.values() if b["project"] == project and service in (None, b["service"])]
def start(box): box.update(on=True, at=time.time_ns(), dead=False, stalled=False, api=True, loop=0, state="running", last=None)
# 限频时真的样子：2026-12-25 用真 ccxt 和 Freqtrade 撞本机假接口抄下来的，只换了地址。
LIMITED = {
    429: 'binanceusdm 429 Too Many Requests {"code":-1003,"msg":"Too many requests; current limit of IP(地址) is 2400 requests per minute. Please use\nthe websocket for live updates to avoid polling the API."}',
    418: 'binanceusdm 418 I\'m a Teapot {"code":-1003,"msg":"Way too many requests; IP(地址) banned until 1798140000000. Please use the websocket for\nlive updates to avoid bans."}'}
def note(box, text): say(box, time.strftime("%Y-%m-%d %H:%M:%S,000 - ") + text)  # Freqtrade 自己的日志，一条的样子照真的

def host(box, path):  # 容器里的绝对路径换成主机上的
    best = max((d for d in box["mounts"] if (path + "/").startswith(d + "/")), key=len, default="")
    return box["mounts"][best] + path[len(best):] if best else path

def services(files):  # 只认本仓这两个文件的写法。后一个文件盖前一个，同一挂载点只留一个
    out, image = {}, re.search(r"&image (\S+)", Path(files[0]).read_text())[1]
    for text in (Path(f).read_text().partition("\nservices:\n")[2] for f in files):
        for name, body in re.findall(r"^  (\w+):\n((?:    .*\n?)+)", text, re.M):
            if "    profiles:" in body: continue  # 平时 up 不带的，不算
            one = out.setdefault(name, dict(image=image, env={}, mounts={}, command=""))
            one["env"].update(re.findall(r'(\w+): "([^"]*)"', "".join(re.findall(r"^    environment: (.*)", body, re.M))))
            one["command"] = "".join(re.findall(r"^    command: ([^\[\n]*)", body, re.M)) or one["command"]
            one["mounts"].update({dst: os.path.normpath(os.path.join(os.path.dirname(files[0]), src.replace("${HOME}", os.environ["HOME"])))
                                  for src, dst in re.findall(r"^      - ([^:\n]+):([^:\n]+)", body, re.M)})
    return out

def rows(box):  # 交易库按 Freqtrade 的真表读，拼成接口给的样子
    con = sqlite3.connect(host(box, "/freqtrade/user_data/tradesv3.sqlite")); con.row_factory = sqlite3.Row
    if not con.execute("select 1 from sqlite_master where name='orders'").fetchone(): return []
    return [dict(trade_id=t["id"], pair=t["pair"], is_open=bool(t["is_open"]), is_short=bool(t["is_short"]), amount=t["amount"], enter_tag=t["enter_tag"],
                 stake_amount=float(t["amount"]) * (1710 if float(t["amount"]) in (0.249, 0.332) else 1600), amount_precision=0.001, stop_loss_abs=1550, open_rate_requested=1600,
                 open_fill_timestamp=timegm(time.strptime(t["open_date"][:19], "%Y-%m-%d %H:%M:%S")) * 1000,
                 orders=[dict(order_id=o["order_id"], is_open=bool(o["ft_is_open"]), ft_order_side=o["ft_order_side"],
                              **{k: o[k] for k in ("filled", "order_filled_timestamp", "ft_order_tag", "amount") if k in o.keys()})
                         for o in con.execute("select * from orders where ft_trade_id=?", [t["id"]])]) for t in con.execute("select * from trades")]
def sql(box, *lines):
    with sqlite3.connect(host(box, "/freqtrade/user_data/tradesv3.sqlite")) as con:
        for line in lines: con.execute(line)
def close(box): sql(box, "update trades set is_open=0", "update orders set ft_is_open=0")
def enter(tag):  # 正式那套开着一个空仓，止损单挂在交易所
    sql(find("mingshan", "freqtrade")[0], "create table trades (id integer primary key, pair, is_open, is_short, amount, enter_tag, open_date)",
        "create table orders (ft_trade_id, order_id, ft_is_open, ft_order_side)", f"insert into trades values (1, 'AAVE/USDT:USDT', 1, 1, 0.1, '{tag}', '2026-12-23 01:00:05')",
        "insert into orders values (1, '77', 0, 'sell')", "insert into orders values (1, '9001', 1, 'stoploss')")
    venue.update(held={"AAVEUSDT": "-0.1"}, stops=[dict(symbol="AAVEUSDT", algoId="9001", side="BUY", quantity="0.1", triggerPrice="105", reduceOnly=True,
                                                       algoStatus="NEW", orderType="STOP_MARKET", workingType="MARK_PRICE")])
def eth(case):  # 同 test_step：头仓等「减」，或已经减、追过，等「收」
    enter("ETHBreak")
    box, amount = find("mingshan", "freqtrade")[0], "0.332" if case in ("take", "sequence") else "0.178"
    sql(box, f"update trades set pair='ETH/USDT:USDT', is_short=0, amount={amount}, open_date=datetime('now','-3 hours')")
    opened = rows(box)[0]["open_fill_timestamp"]
    sql(box, "alter table orders add filled default 0", "alter table orders add order_filled_timestamp", "alter table orders add ft_order_tag",
        f"update orders set ft_order_side='buy', filled=0.178, order_filled_timestamp={opened}, ft_order_tag='ETHBreak' where order_id='77'")
    if case in ("take", "sequence"):
        sql(box, f"insert into orders values (1, '78', 0, 'sell', 0.089, {opened + 3600000}, '减')",
            f"insert into orders values (1, '79', 0, 'buy', 0.243, {opened + 7200000}, '追')")
    venue["held"] = {"ETHUSDT": amount}
    venue["stops"][0].update(symbol="ETHUSDT", side="SELL", quantity=amount, triggerPrice="1520")
    if case == "known": sql(box, "update orders set order_id='80' where order_id='77'")
    # 模拟盘起时已过第一次看仓，但还没写换前最后一份。此刻成交，换上才入库，仍是旧成交。
    plot.append(["mingshan-drill .* up -d", "world['early'] = time.time_ns() // 1000000"])
    plot.append(["-p mingshan .* up -d", f"cut({case!r})"])
def cut(case):
    left, sold, tag = ("0.249", "0.083", "收") if case in ("take", "sequence") else ("0.089", "0.089", "减")
    if case == "sequence": left, sold, tag = "0.089", "0.243", "减"
    if case == "other": tag = "elapsed"
    if case in ("partial", "wrong"): left, sold = "0.158", "0.020"
    at = world["early"] if case == "stale" else time.time_ns() // 1000000
    sql(find("mingshan", "freqtrade")[0], f"update trades set amount={left}", "update orders set ft_is_open=0",
        f"insert into orders values (1, '80', 0, 'sell', {sold}, {at}, '{tag}')", "insert into orders values (1, '9002', 1, 'stoploss', 0, null, null)",
        "alter table orders add amount", f"update orders set amount={'0.089' if case == 'partial' else sold} where order_id='80'")
    venue["held"]["ETHUSDT"] = left
    venue["stops"][0].update(algoId="9002", quantity="0.178" if case == "large" else left, triggerPrice="1530" if case == "weaker" else "1600")
    if case == "missing": venue["stops"] = []
def answering(on):  # 对答案跑着，或跑完了。照真的，一次性容器，和正式那套同一个项目名
    boxes.pop("replay", None)
    if on: boxes["replay"] = dict(id="replay", project="mingshan", service="replay", on=True, dead=False, at=time.time_ns(), dir="", image="", log=[])
def leave(): venue.update(held={}, stops=[]); close(find("mingshan", "freqtrade")[0])  # 止损成交

class Client:  # 守护连的本机接口。Freqtrade 没起来，box 是 None，每个方法都报错
    def __init__(self, box): self.box = box
    def status(self): return [t for t in rows(self.box) if t["is_open"]]
    def trades(self, **_): return dict(trades=[t for t in rows(self.box) if not t["is_open"]])
    def show_config(self): return dict(state=self.box["state"], dry_run=self.box["project"] != "mingshan")
    def health(self): return dict(last_process_ts=int(time.time()) if self.box["loop"] else None)
    def stopbuy(self): self.box["state"] = "paused"
    def forceexit(self, *_, **__): close(self.box)

def replay(box): pass  # 对答案的容器，跑着就行

def freqtrade(box):
    if box["stalled"]: return
    config = json.loads(Path(host(box, "/opt/config.json")).read_text())
    text = Path(host(box, "/freqtrade/user_data/strategies"), config["strategy"] + ".py").read_text()
    live = not (config["dry_run"] or box["env"].get("FREQTRADE__DRY_RUN") == "true")
    if box["command"].split()[0] != "trade": raise ValueError("argument command: invalid choice")
    compile(text, "strategy", "exec")
    if "坏：实盘起不来" in text and live: raise ValueError("live only")
    box["loop"] += 1
    busy = any(t["is_open"] for t in rows(box))
    # 照真的：主循环之前接口就通了，一碰老仓就崩，Docker 再拉起来，每次重启接口都露一小会儿
    if "坏：有仓就崩" in text and busy: box["api"] = box["loop"] % 11 > 3; return
    wrapper, oops = "freqtrade.strategy.strategy_wrapper - ", ""
    if "坏：有仓就报错" in text and busy: oops = "ERROR - Unexpected error KeyError('bad') calling <bound method BouncePair.custom_exit>\nTraceback (most recent call last):\nKeyError: 'bad'"
    if "坏：有仓就抛值错" in text and busy: oops = "WARNING - Strategy caused the following exception: ValueError('bad') in BouncePair.custom_exit:1, calling custom_exit"
    if "坏：有仓就断网" in text and busy or live and venue["noise"]: oops = "ERROR - Unexpected error calling custom_exit\nTraceback (most recent call last):\nccxt.base.errors.NetworkError: binance GET"
    if live and venue["noise"] and "stuck" in venue: oops = ""; note(box, STUCK + LIMITED.get(venue["stuck"], "Could not get order\ndue to NetworkError. Message: binance GET"))  # 太长会折行
    if "坏：有仓就平不掉" in text and busy: note(box, STUCK + "Tried to get an invalid order (pair: AAVE/USDT:USDT id: 9001).")
    if oops: note(box, wrapper + oops)
    if live: venue["noise"] -= venue["noise"] > 0
    if "坏：报错" in text and box["loop"] == 1: note(box, "freqtrade.worker - ERROR - strategy failed")
    for old in [o["order_id"] for t in rows(box) for o in t["orders"] if o["is_open"]]:
        # 照原生：每轮先核交易所止损、后算新止损，所以移动止损到第二轮才撤旧单挂新单
        if "坏：换止损" in text and box["loop"] > 1 and not old.endswith("0"):
            new = old + "0"
            sql(box, f"update orders set order_id='{new}' where order_id='{old}'")
            for stop in venue["stops"]: stop["algoId"] = new if stop["algoId"] == old else stop["algoId"]
    if box["loop"] % 5 == 1: note(box, "freqtrade.worker - INFO - Bot heartbeat. PID=1")  # 真的是第一轮和以后每分钟
    if box["loop"] == 1:
        for log in re.findall(r"--logfile (\S+)", box["command"]):
            log = Path(host(box, log)); log.parent.mkdir(exist_ok=True)
            with log.open("a") as out: print(box["dir"], file=out)

def guard(box):  # 真守护代码走一步，再写一份交易记录
    for name in [n for n in sys.modules if n.split(".")[0] == "ops"]: del sys.modules[name]
    sys.path.insert(0, host(box, "/freqtrade/ops/risk").removesuffix("/ops/risk"))
    from ops.risk import halt
    sys.path.pop(0)
    root, client = Path(host(box, "/freqtrade/user_data/risk")), Client(next((b for b in find(box["project"], "freqtrade") if b["on"] and not b["dead"] and b["api"]), None))
    if not box["stalled"]:  # 守护主循环卡住，独立导出线程仍在更新 trades.json
        with halt.Guard(root, ccxt.binanceusdm({}), client) as g: result = g.step()
        if result != box["last"]: say(box, result)
        box["last"] = result
    halt.time = Space(sleep=lambda _: sys.exit())
    try: halt.export(root, client)
    except SystemExit: pass

def pulse():
    venue["down"] -= venue["down"] > 0  # 断网按命令条数算，数完恢复
    for box in list(boxes.values()):
        if box["on"] and not box["dead"]:
            save()
            try: globals()[box["service"]](box)
            except Exception: box["dead"] = True; say(box, traceback.format_exc())  # 起不来，一直在重启

def inside(box, words):  # 在容器里跑一条命令。挂载用软链搭出来，浅的先搭
    root = T/"fs"/str(time.time_ns())
    for dst in sorted(box["mounts"]):
        link = root/dst[1:]; link.parent.mkdir(parents=True, exist_ok=True)
        if link.is_symlink(): link.unlink()
        if not link.is_dir() or not any(link.iterdir()): link.exists() and link.rmdir(); link.symlink_to(box["mounts"][dst])
    env = dict(os.environ, **box["env"], FT_PRIVATE_CONFIG=host(box, "/run/secrets/ft.json"), RISK_DIR=host(box, "/freqtrade/user_data/risk"))
    words = [host(box, w) for w in words]
    if words[0] == "python": words[0] = os.environ["PYTHON"]
    if box["service"] == "guard": env["PYTHONPATH"] = str(T/"lib")
    save(); return subprocess.run(words, cwd=root/"freqtrade", env=env).returncode

def logs(box, args):
    at = args[args.index("--since") + 1] if "--since" in args else "0"
    since = int(at[:10]) if at.isdigit() else timegm(time.strptime(at, "%Y-%m-%dT%H:%M:%SZ"))
    lines = [text for at, text in box["log"] if at >= since]
    print(*lines[-int(args[args.index("--tail") + 1]) if "--tail" in args else 0:], sep="\n", end="\n" * bool(lines))

def compose(args):
    project, files = args[args.index("-p") + 1], [args[i + 1] for i, a in enumerate(args) if a == "-f"]
    args = args[2 + 2 * len(files):]; verb, args = args[0], args[1:]
    specs, folder = services(files), os.path.dirname(files[0])
    names = [a for a in args if a in specs]
    if verb == "up":
        if project == "mingshan" and folder.endswith("/old/ops") and (left := world.pop("failed_back", None)):
            if left == "none": boxes.clear(); return 1
            if left == "new": return 0  # 报成功，两只仍在跑坏版
            venue["down"] = 30  # 混版又断网，不能卡在等交易所读回
            specs = {"guard": specs["guard"]}  # 只退回了守护
        for name, spec in specs.items():
            old = next(iter(find(project, name)), None)
            if old and old["spec"] == spec and "--force-recreate" not in args:
                if not old["on"]: start(old)
                continue
            if old: del boxes[old["id"]]
            box = dict(spec, spec=spec, id=f"{name}{time.time_ns()}", project=project, service=name, dir=folder, log=[]); start(box); boxes[box["id"]] = box
    elif verb == "down":
        for box in find(project): del boxes[box["id"]]
    elif verb in ("stop", "start", "restart"):
        for box in find(project, names[0]): box.update(on=False) if verb == "stop" else start(box)
    elif verb == "config": print(*[s["image"] for s in specs.values()] if "--images" in args else [f'{k}: "{v}"' for s in specs.values() for k, v in s["env"].items()], sep="\n")
    elif verb == "logs":
        if project.endswith("-drill"): print("\x1b[2K", end="")
        for name in names or specs:
            for box in find(project, name): logs(box, args)
    elif verb == "exec":
        box, = [b for b in find(project, names[0]) if b["on"] and not b["dead"]] or [None]
        return inside(box, args[args.index(names[0]) + 1:]) if box else 1
    elif verb == "run":
        entry = [args[args.index("--entrypoint") + 1]] if "--entrypoint" in args else ["python", "-B", "-m", "ops.risk.halt"]
        return inside(dict(specs[names[0]], service=names[0]), entry + args[args.index(names[0]) + 1:])
    else: sys.exit(f"假 docker 不认 compose {verb}")

def engine(verb, args):
    named = [boxes[a] for a in args if a in boxes]
    if verb == "ps":
        want = dict(a.removeprefix("label=").split("=") for a in args if a.startswith("label="))
        for b in boxes.values():
            if want.items() <= {LABEL + "project": b["project"], LABEL + "service": b["service"], LABEL + "oneoff": str(b["service"] == "replay")}.items() and (b["on"] or "-aq" in args): print(b["id"])
    elif verb == "inspect":
        if not named: return 1
        for b in named: print(args[1].replace('{{index .Config.Labels "' + LABEL + 'project.working_dir"}}', b["dir"]).replace("{{.Config.Image}}", b["image"]).replace("{{.State.StartedAt}}", str(b["at"])))
    elif verb == "rm":
        for b in named: del boxes[b["id"]]
    elif verb == "logs": logs(named[0], args)
    elif verb == "exec": return inside(named[0], args[1:])
    elif verb == "image": return "missing" in venue
    elif verb == "pull": return venue["missing"] == "gone" or venue.pop("missing") != "here"
    elif verb == "_": exec(args[0], globals())  # 测试自己摆现场用
    else: sys.exit(f"假 docker 不认 {verb}")

pulse()
code = compose(cmd[1:]) if cmd[0] == "compose" else engine(cmd[0], cmd[1:])
for one in [p for p in plot if cmd[0] != "_" and re.search(p[0], " ".join(cmd))]:  # 剧情：这条命令做完接着发生的事，只发生一次
    plot.remove(one); exec(one[1], globals())
with (T/"calls").open("a") as out: print(*cmd[:12], file=out)
save(); sys.exit(code)
EOF

cat > "$T/bin/git.py" <<'EOF'
# 镜像里没有 git。只认换版和测试用到的几条，每次提交整棵树另存一份。
import hashlib, json, os, shutil, sys, tarfile, time
from pathlib import Path
args = sys.argv[1:]
if args[0] == "-C": os.chdir(args[1]); args = args[2:]
verb, args = args[0], args[1:]
if verb == "clone": shutil.copytree(args[-2], args[-1]); os.chdir(args[-1]); Path(".git/origin").write_text(args[-2])
if verb == "init": Path(".git").mkdir(); Path(".git/log").write_text("[]")
store = next(p/".git" for p in [Path.cwd(), *Path.cwd().parents] if (p/".git").is_dir()); log = json.loads((store/"log").read_text())
def digest(root, path): return [(str(p.relative_to(root)), p.read_bytes()) for p in ([root/path] if (root/path).is_file() else sorted((root/path).rglob("*"))) if p.is_file()]
if verb == "commit":
    sha = hashlib.sha1(f"{len(log)} {time.time_ns()}".encode()).hexdigest()
    shutil.copytree(store.parent, store/sha, ignore=lambda *a: [".git"])
    (store/"log").write_text(json.dumps([[sha, int(os.getenv("GIT_COMMITTER_DATE", str(time.time())).split()[0].split(".")[0].strip("@"))], *log]))
elif verb == "log":
    paths = args[args.index("--") + 1:] if "--" in args else ["."]
    for (sha, at), (old, _) in zip(log, [*log[1:], [None, 0]]):
        if not old or any(digest(store/sha, p) != digest(store/old, p) for p in paths): break
    print(next(a for a in args if a.startswith("--format=")).removeprefix("--format=").replace("%H", sha).replace("%ct", str(at)))
elif verb == "archive":
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as out:
        for path in args[1:]: out.add(store/log[0][0]/path, path)
elif verb == "show": sys.stdout.buffer.write((store/log[0][0]/args[0].removeprefix("HEAD:")).read_bytes())
elif verb == "fetch":
    origin = (store/"origin").read_text(); shutil.rmtree(store); shutil.copytree(Path(origin)/".git", store); (store/"origin").write_text(origin)
elif verb == "reset":
    for p in store.parent.iterdir(): p == store or (shutil.rmtree if p.is_dir() else os.remove)(p)
    shutil.copytree(store/log[0][0], store.parent, dirs_exist_ok=True)
elif verb not in ("init", "clone", "config", "add"): sys.exit(f"假 git 不认 {verb}")
EOF

git -C "$T/src" init -q -b main
git -C "$T/src" config user.name t
git -C "$T/src" config user.email t
git -C "$T/src" add -A
git -C "$T/src" commit -qm src
# 远端的 main 就是 $T/src，合入在那边发生。tick 照 service 文件里那两行原样跑：先拉，再换
strategy=user_data/strategies/BouncePair.py config=user_data/config-production.public.json main=$T/src
unit() { sed -n "s|@HOME@|\"\$HOME\"|g; s/^$1=-*//p" "$main/ops/deploy/mingshan-deploy.service"; }
tick() { eval "$(unit ExecStartPre)"; eval "$(unit ExecStart)"; }
fails() { if "$@"; then return 1; fi; }
merge() { git -C "$main" commit -qam x; }
change() { printf '%s\n' "$2" >> "$main/$1"; merge; }
swap() { sed "$2" "$main/$1" > "$T/swap"; cat "$T/swap" > "$main/$1"; merge; }
ours() { docker inspect -f "$1" $(docker ps -q --filter label=com.docker.compose.project=mingshan) | sort -u; }
when() { ours '{{.State.StartedAt}}'; }
where() { ours '{{index .Config.Labels "com.docker.compose.project.working_dir"}}'; }
on_main() { [ "$(where | sed 's/-[0-9]*.ops$//')" = "$D/$(git -C "$main" log -1 --format=%H)" ]; }
linked() { [ "$(cd -P "$D/live" && pwd)/ops" = "$(where)" ]; }  # 对答案的定时器从 live 起，要跟着现场
wrote() { ls "$R"/events | grep -qx "$1"; }
stop_kept() { grep -q '"algoId": "9001"' "$T/world.json"; grep -q '"order_id":"9001"' "$R/trades.json"; }
kept() {  # 模拟盘没过，正式那套一下没动：没重启，仓和止损单原样，还是一个仓，坏版记下，下一次不再试
  tick
  [ "$(when)" = "$was" ]
  [ "$(where)" = "$HOME/old/ops" ]
  linked
  stop_kept
  grep -q '"max_open_trades": 1,' "$D/live/$config"
  [ ! -e "$D/pending" ]
  [ ! -e "$R/halt" ]
  grep -q '^{"bad":\[{' "$R/deploy.json"
  grep -q '模拟盘没过' "$R"/events/deploy-????????.json
  fails grep -q -- '-p mingshan .* up -d --force-recreate' "$T/calls"
  [ "$(grep -c 'mingshan-drill .* up ' "$T/calls")" -eq 1 ]
}
serve() {  # 正式那套从旧目录起着，守护 ready。参数一是开着的仓的标签，参数二改旧目录的 compose
  mkdir -p "$R" "$D" "$HOME/runtime/state" "$HOME/old"
  git clone -q "$main" "$D/main"
  git -C "$main" archive HEAD user_data ops | tar -xC "$HOME/old"
  [ -z "${2-}" ] || { sed "$2" "$main/ops/compose.yaml" > "$HOME/old/ops/compose.yaml"; }
  docker compose -p mingshan -f "$HOME/old/ops/compose.yaml" run --rm -T guard --init
  docker compose -p mingshan -f "$HOME/old/ops/compose.yaml" up -d
  [ -z "${1-}" ] || docker _ "enter('$1')"
  sleep 0; sleep 0
}
''', {
# 带仓换。策略和 main 一样，成交时间、止损单、峰值不动，旧日志还在，记录写全；没变化和无关变更都不重启
"swap": r'''
serve FailedBounce.1
trade=$(cat "$R/trades.json")
peak=$(grep -o '"peak":"[^"]*"' "$R/journal.ndjson")
change $strategy '# 2'
change ops/risk/halt.py '# 2'
tick
on_main
linked
stop_kept
[ "$(cat "$R/trades.json")" = "$trade" ]
bot=$(docker ps -q --filter label=com.docker.compose.project=mingshan --filter label=com.docker.compose.service=freqtrade)
[ "$(docker exec "$bot" sha256sum "/freqtrade/$strategy" | cut -c1-64)" = "$(git -C "$main" show "HEAD:$strategy" | sha256sum | cut -c1-64)" ]
[ "$(grep -o '"peak":"[^"]*"' "$R/journal.ndjson")" = "$peak" ]
grep -q -- '-p mingshan .* up -d --force-recreate' "$T/calls"
grep -q "^{\"commit\":\"$(git -C "$main" log -1 --format=%H)\",\"merged\":$(git -C "$main" log -1 --format=%ct),\"started\":[0-9]*,\"verified\":[0-9]*,\"guard\":\"ready\"" "$R/deploy.json"
"$PYTHON" -m json.tool "$R/deploy.json" > /dev/null
[ -s "$HOME/runtime/state/tradesv3.before.sqlite" ]
[ "$(sort -u "$HOME/runtime/state/logs/freqtrade.log" | wc -l)" -eq 2 ]
was=$(when)
tick
change README.md x
tick
[ "$(when)" = "$was" ]
[ -z "$(ls "$R/events")" ]
''',
# 坏版第二轮换掉老仓的止损单，旧守护停下前刚写过交易记录，不能拿它当新版写的：退回，记下不再试；合入修正就接着换
"bad_stop": r'''
serve FailedBounce.1
old=$(where)
change $strategy '# 坏：换止损'
fails tick
[ "$(where)" = "$old" ]
linked
wrote 'deploy-[0-9a-f]\{8\}.json'
wrote 'deploy-[0-9a-f]\{8\}-back.json'
grep -q '"bad":\[{"user_data/strategies":"[0-9a-f]*",[^]]*}\]}$' "$R/deploy.json"
was=$(when)
tick
[ "$(when)" = "$was" ]
[ ! -e "$D/pending" ]
swap $strategy 's/坏：换止损/修好/'
tick
on_main
grep -q '"guard":"ready".*"bad":\[{' "$R/deploy.json"
''',
# 交易所止损原样，只有交易库里的止损单号变了。要按换前不同退回，不能只当守护停发，退回也不回滚交易库。
"db_stop": r'''
serve FailedBounce.1
old=$(where)
change $strategy '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "sql(find(\"mingshan\", \"freqtrade\")[0], \"update orders set order_id=order_id || 0 where ft_is_open=1\")"])'
fails tick
[ "$(where)" = "$old" ]
grep -q '"algoId": "9001"' "$T/world.json"
grep -q '"order_id":"90010"' "$R/trades.json"
grep -q '持仓、止损单.*和换前不同' "$R"/events/deploy-????????.json
''',
# 坏版一碰老仓就报错，不崩，守护照样 ready，平仓却被挡住：看它自己的日志，退回。三种报法各一遍，每轮都报断网的也不能一直等
"bad_each": r'''
serve FailedBounce.1
old=$(where) n=0
change $strategy '# 坏：'
for kind in 有仓就报错 有仓就抛值错 有仓就断网; do
  swap $strategy "s/# 坏：.*/# 坏：$kind/"
  fails tick
  [ "$(where)" = "$old" ]
  linked
  stop_kept
  [ ! -e "$D/pending" ]
  n=$((n + 1))
  [ "$(grep -o '"user_data/strategies"' "$R/deploy.json" | wc -l)" -eq $n ]
  [ "$(ls "$R/events" | wc -l)" -eq $n ]
done
was=$(when)
tick
[ "$(when)" = "$was" ]
''',
# 坏版每轮都平不掉老仓，Freqtrade 只记 WARNING，守护照样 ready：退回，记下不再试。日志里已经有报错，读到两次就退，不等到点
"stuck": r'''
export LIMIT=60
serve FailedBounce.1
old=$(where)
change $strategy '# 坏：有仓就平不掉'
fails tick > "$T/said"
grep -q '^读回 7：' "$T/said"
fails grep -q '^到点' "$T/said"
[ "$(where)" = "$old" ]
linked
stop_kept
[ ! -e "$D/pending" ]
grep -q '"bad":\[{' "$R/deploy.json"
[ "$(ls "$R/events" | wc -l)" -eq 1 ]
was=$(when)
tick
[ "$(when)" = "$was" ]
''',
# 换上以后断网一阵，好版报的也是那句平不掉：等，恢复了才算换好，不算坏
"stuck_net": r'''
export LIMIT=600
serve FailedBounce.1
change $strategy '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "venue.update(noise=40, stuck=1)"])'
tick
on_main
stop_kept
grep -q '"noise": 0' "$T/world.json"
[ "$(docker logs "$(docker ps -q --filter label=com.docker.compose.project=mingshan --filter label=com.docker.compose.service=freqtrade)" | grep -c 'Unable to exit trade')" -eq 40 ]
[ -z "$(ls "$R/events")" ]
''',
# 第一眼看时断网的报错正写到一半，还没写出是断网：再看一次就清楚了，不算坏
"half": r'''
export LIMIT=600
serve FailedBounce.1
change $strategy '# 2'
docker _ 'plot += [["-p mingshan .* up -d", "note(find(\"mingshan\", \"freqtrade\")[0], \"freqtrade.strategy.strategy_wrapper - ERROR - Unexpected error calling custom_exit\")"],
  ["^logs freqtrade[0-9]*$", "log = find(\"mingshan\", \"freqtrade\")[0][\"log\"]; i = next(i for i, (_, line) in enumerate(log) if \" - ERROR - \" in line); log.insert(i + 1, [log[i][0], \"ccxt.base.errors.NetworkError: binance GET\"])"]]'
tick > "$T/said"
grep -q '^读回 7：' "$T/said"
on_main
stop_kept
[ -z "$(ls "$R/events")" ]
''',
# 对答案在跑：模拟盘不起，现场不动，不记坏版；跑完了，下一次照换
"answering": r'''
serve FailedBounce.1
was=$(when)
change $strategy '# 2'
docker _ 'answering(True)'
tick
docker _ 'answering(False)'
[ "$(when)" = "$was" ]
[ ! -e "$R/deploy.json" ]
fails grep -q 'mingshan-drill .* up ' "$T/calls"
tick
on_main
stop_kept
''',
# 坏版一碰老仓就崩、不停重启，接口露一小会儿，守护跟着报 ready：没有心跳，退回
"bad_crash": r'''
serve FailedBounce.1
old=$(where)
change $strategy '# 坏：有仓就崩'
fails tick
[ "$(where)" = "$old" ]
stop_kept
grep -q '"bad":\[{' "$R/deploy.json"
[ "$(ls "$R/events" | wc -l)" -eq 1 ]
''',
# 换上以后 Freqtrade 报过一阵断网，后来好了：等，不算坏
"blip": r'''
export LIMIT=600
serve FailedBounce.1
change $strategy '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "venue.update(noise=8)"])'
tick
on_main
[ "$(docker logs "$(docker ps -q --filter label=com.docker.compose.project=mingshan --filter label=com.docker.compose.service=freqtrade)" | grep -c ' - ERROR - ')" -eq 8 ]
[ -z "$(ls "$R/events")" ]
''',
# 一直断网，退回旧版也一样：先不换，不记坏版，好了接着换
"blackout": r'''
serve FailedBounce.1
old=$(where)
change $strategy '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "venue.update(noise=9999)"])'
tick
[ "$(where)" = "$old" ]
[ ! -e "$R/deploy.json" ]
[ ! -e "$D/pending" ]
docker _ 'venue.update(noise=0)'
tick
on_main
stop_kept
''',
# 换的途中守护正好停发，钱在途和断档各一遍：退回旧版也停发，不怪新版，不记坏版；停着的时候照样能换
"transit": r'''
serve FailedBounce.1
old=$(where)
change $strategy '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "venue.update(wallet=\"99\")"])'
tick
[ "$(where)" = "$old" ]
stop_kept
[ ! -e "$R/deploy.json" ]
[ ! -e "$D/pending" ]
[ -z "$(ls "$R/events")" ]
tick
on_main
grep -q '"guard":"hold"' "$R/deploy.json"
''',
"gap": r'''
serve FailedBounce.1
old=$(where)
change $strategy '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "(T/\"home/risk/continuity\").write_text(\"{}\")"])'
tick
[ "$(where)" = "$old" ]
[ ! -e "$R/deploy.json" ]
tick
on_main
[ -e "$R/continuity" ]
# 停发不掩盖老仓退出报错。退回这次换好的版本，保留它的回执，只追加坏版。
old=$(where) was=$(when) book=$(cat "$R/deploy.json")
grep -q "^{\"commit\":\"$(git -C "$main" log -1 --format=%H)\",.*\"guard\":\"hold\"" "$R/deploy.json"
change $strategy '# 坏：有仓就报错'
fails tick
[ "$(where)" = "$old" ]
[ "$(when)" != "$was" ]
linked
stop_kept
[[ $(cat "$R/deploy.json") == "${book%??}"'{'*'}]}' ]]  # 只替换原来空列表末尾的 ]}
was=$(when)
tick
[ "$(when)" = "$was" ]
''',
# 守护代码也换了，换上才断档：可能就是它弄的，算坏
"gap_guard": r'''
serve FailedBounce.1
old=$(where)
change ops/risk/halt.py '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "(T/\"home/risk/continuity\").write_text(\"{}\")"])'
fails tick
[ "$(where)" = "$old" ]
[ -e "$R/continuity" ]
grep -q '"bad":\[{' "$R/deploy.json"
''',
# 守护停发要退，退到一半断电：下一次接着退，照样不记坏版
"power_hold": r'''
serve FailedBounce.1
old=$(where)
change $strategy '# 2'
docker _ 'plot += [["-p mingshan .* up -d", "venue.update(wallet=\"99\")"], ["-p mingshan .*/old/ops/compose.yaml up -d --force", "os.kill(int((T/\"pid\").read_text()), 9)"]]'
eval "$(unit ExecStartPre)"
bash "$D/main/ops/deploy/deploy.sh" & echo $! > "$T/pid"
fails wait $!
[ -e "$D/pending" ]
tick
[ "$(where)" = "$old" ]
[ ! -e "$D/pending" ]
[ ! -e "$R/deploy.json" ]
[ "$(grep -c -- "-p mingshan -f $D/.* up -d" "$T/calls")" -eq 1 ]
''',
# 看的时候空仓，模拟盘起来之前正好开仓，它的守护就一直停发：先不换，不记坏版，下一次照有仓的来
"opened": r'''
export ROUND=3
serve
was=$(when)
change $strategy '# 2'
docker _ 'plot.append(["mingshan-drill .* up -d", "enter(\"FailedBounce.1\")"])'
tick
[ "$(when)" = "$was" ]
[ ! -e "$R/deploy.json" ]
tick
on_main
stop_kept
''',
# 模拟盘的守护停发，正式的也正停发（钱在途）：先不换，不记坏版
"drill_hold": r'''
export ROUND=3
serve
was=$(when)
change $strategy '# 2'
docker _ 'plot.append(["mingshan-drill .* run --rm -T guard --init", "venue.update(wallet=\"99\")"])'
tick
[ "$(when)" = "$was" ]
[ ! -e "$R/deploy.json" ]
docker _ 'venue.update(wallet="100")'
tick
on_main
''',
# 首次退回没起齐，下一轮只重起旧版。第三轮不重启，坏版只记一次。
"bad_start": r'''
serve FailedBounce.1
old=$(where)
change $strategy "# 坏：${fault:-实盘起不来}"
docker _ "world['failed_back'] = '${left:-none}'"
rc=0; tick || rc=$?
[ "$rc" = 1 ]
[ -e "$D/pending" ]
if [ -z "${left-}" ]; then
  [ -z "$(docker ps -q --filter label=com.docker.compose.project=mingshan)" ]
else
  docker _ 'live = find("mingshan"); assert len(live) == 2 and all(b["on"] and not b["dead"] for b in live)'
  [ "$(where)" != "$old" ]
  if [ "$left" = mixed ]; then
    [ "$(where | wc -l)" -eq 2 ]
    docker _ 'assert venue["down"]; venue["down"] = 0'
  fi
fi
fails tick
[ ! -e "$D/pending" ]
[ "$(where)" = "$old" ]
linked
stop_kept
[ "$(docker compose -p mingshan -f "$old/compose.yaml" logs --no-log-prefix --tail 1 guard)" = ready ]
wrote 'deploy-[0-9a-f]\{8\}.json'
was=$(when)
[ "$(echo "$was" | wc -l)" -eq 2 ]
tick
[ "$(when)" = "$was" ]
[ "$(grep -o '"user_data/strategies"' "$R/deploy.json" | wc -l)" -eq 1 ]
''',
# 模拟明山解除端占用家目录。换版不碰在用容器，守护仍能收止损成交，解除端退出后照常换。
"handoff": r'''
serve FailedBounce.1
old=$(where)
change $strategy '# 2'
(
  exec 8<"$HOME"
  flock -n 8
  tick
  [ "$(where)" = "$old" ]
  [ ! -e "$D/pending" ]
  docker _ 'leave()'
  sleep 0
  grep -q '"is_open":false' "$R/trades.json"
)
tick
on_main
''',
# 两仓两张止损。退回时 up 成功，两个旧容器都在，交易进程却一直没跑过一轮。
"back_crash": r'''
swap $config 's/"max_open_trades": 1,/"max_open_trades": 2,/'
serve FailedBounce.1
docker _ "sql(find('mingshan', 'freqtrade')[0],
    \"insert into trades values (2, 'SOL/USDT:USDT', 1, 1, 0.2, 'FailedBounce.2', '2026-12-23 02:00:05')\",
    \"insert into orders values (2, '78', 0, 'sell')\", \"insert into orders values (2, '9002', 1, 'stoploss')\")
venue['held']['SOLUSDT'] = '-0.2'
venue['stops'].append(dict(venue['stops'][0], symbol='SOLUSDT', algoId='9002', quantity='0.2'))
world['before'] = [venue['held'], venue['stops'], rows(find('mingshan', 'freqtrade')[0])]"
old=$(where)
change $strategy '# 坏：有仓就报错'
docker _ 'plot.append(["-p mingshan .*/old/ops/compose.yaml up -d --force", "bot, = find(\"mingshan\", \"freqtrade\"); say(bot, \"Bot heartbeat\"); bot.update(dead=True, api=False)"])'
intact() {
  [ "$(where)" = "$old" ]
  docker _ 'bot, = find("mingshan", "freqtrade")
assert len(find("mingshan")) == 2 and all(b["on"] for b in find("mingshan"))
assert [venue["held"], venue["stops"], rows(bot)] == world["before"]
print("持仓", len(venue["held"]), "止损", len(venue["stops"]), "交易循环", bot["loop"])'
}
fails tick
intact
docker _ 'bot, = find("mingshan", "freqtrade"); assert bot["dead"] and not bot["api"] and not bot["loop"]'
[ -e "$D/pending" ]
if [ -n "${late-}" ]; then
  docker _ 'start(find("mingshan", "freqtrade")[0])'  # 两轮之间已自行恢复
  recovered=$(when)
fi
fails tick
intact
[ -z "${late-}" ] || [ "$(when)" = "$recovered" ]
docker _ 'bot, = find("mingshan", "freqtrade"); assert not bot["dead"] and bot["api"] and bot["loop"] > 0'
[ ! -e "$D/pending" ]
was=$(when)
tick
[ "$(when)" = "$was" ]
[ "$(grep -c -- "-p mingshan -f $D/.* up -d" "$T/calls")" -eq 1 ]
[ "$(grep -o '"user_data/strategies"' "$R/deploy.json" | wc -l)" -eq 1 ]
''',
# 旧交易容器还可 exec，上一拍已经过期。下轮只重启交易，止损不见要另报，不能被启动重试的事件盖住。
"back_stalled": r'''
export LIMIT=3 ROUND=2
serve FailedBounce.1
old=$(where)
change $strategy '# 坏：有仓就报错'
docker _ 'plot.append(["-p mingshan .*/old/ops/compose.yaml up -d --force",
    "bot, = find(\"mingshan\", \"freqtrade\"); bot.update(stalled=True, at=time.time_ns()-300*10**9); bot[\"log\"].append([int(time.time())-180, \"Bot heartbeat\"])"])'
fails tick
[ -e "$D/pending" ]
[ "$(where)" = "$old" ]
stop_kept
docker _ 'g, = find("mingshan", "guard"); assert g["last"] == "hold"
world["guard_at"] = g["at"]; venue["stops"] = []'
fails tick
[ ! -e "$D/pending" ]
docker _ 'bot, = find("mingshan", "freqtrade"); assert bot["loop"] and not bot["stalled"]
assert find("mingshan", "guard")[0]["at"] == world["guard_at"]'
grep -q '下次接着退回' "$R"/events/deploy-????????-retry.json
grep -q '和换前仍不同' "$R"/events/deploy-????????-back.json
''',
# 旧版已启动，临时读回命令却连续超时。下轮只重读，不重启已接管的容器。
"back_timeout": r'''
export LIMIT=3
serve FailedBounce.1
old=$(where)
change $strategy '# 坏：有仓就报错'
docker _ 'plot.append(["-p mingshan .*/old/ops/compose.yaml up -d --force",
    "plot.append([\"-p mingshan .* run .*python guard\", \"code=124; plot.append(one)\"])"])'
fails tick > "$T/said"
grep -q '到点 124' "$T/said"
[ "$(where)" = "$old" ]
[ -e "$D/pending" ]
was=$(when)
docker _ 'plot.clear()'
fails tick
[ ! -e "$D/pending" ]
[ "$(when)" = "$was" ]
stop_kept
''',
# 旧守护报过 hold 就崩，交易还在走。保留 pending，恢复守护不打断交易，也不回滚已成交的减仓。
"back_guard": r'''
serve
old=$(where)
change $strategy '# 坏：有仓就报错'
docker _ 'eth("reduce")
plot.append(["-p mingshan .*/old/ops/compose.yaml up -d --force", "g, = find(\"mingshan\", \"guard\"); say(g, \"hold\"); g.update(dead=True)"])'
fails tick
[ "$(where)" = "$old" ]
docker _ 'bot, = find("mingshan", "freqtrade"); g, = find("mingshan", "guard")
assert bot["loop"] and not bot["dead"] and g["on"] and g["dead"]
world["bot_at"] = bot["at"]'
[ -e "$D/pending" ]
fails tick
[ ! -e "$D/pending" ]
docker _ 'bot, = find("mingshan", "freqtrade"); g, = find("mingshan", "guard")
assert bot["at"] == world["bot_at"] and not g["dead"] and g["last"] == "ready"
stop, = venue["stops"]
assert venue["held"] == {"ETHUSDT": "0.089"} and stop["algoId"] == "9002" and stop["quantity"] == "0.089"'
was=$(when)
tick
[ "$(when)" = "$was" ]
''',
# 坏守护一直停发。带着仓，模拟盘分不出来，换上去读不到 ready 就退回
"bad_guard": r'''
serve FailedBounce.1
old=$(where)
swap ops/risk/halt.py 's/self\.covered()/False/'
fails tick
[ "$(where)" = "$old" ]
stop_kept
[ "$(ls "$R/events" | wc -l)" -eq 1 ]
''',
# 守护改坏了，到线锁不住：模拟盘走锁那一遍就拦下，不换
"bad_lock": r'''
export ROUND=3
serve FailedBounce.1
was=$(when)
swap ops/risk/nav.py 's/5 \* value <= 4 \* peak/False/'
fails tick
[ "$(when)" = "$was" ]
grep -q '模拟盘没过' "$R"/events/deploy-????????.json
''',
# 模拟盘里就报错：不换，也不再试
"bad_drill": r'''
serve
was=$(when)
change $strategy '# 坏：报错'
fails tick
tick
[ "$(when)" = "$was" ]
[ "$(grep -c 'mingshan-drill .* up ' "$T/calls")" -eq 1 ]
[ -z "$(docker ps -aq --filter label=com.docker.compose.project=mingshan-drill)" ]
wrote 'deploy-[0-9a-f]\{8\}.json'
''',
# 连不上币安不算坏。换之前断，等下一次；换上去才断，断着的时间不算，恢复了接着读
"offline": r'''
export LIMIT=3
serve FailedBounce.1
was=$(when)
change $strategy '# 2'
docker _ 'venue["down"] = 9'
tick
[ "$(when)" = "$was" ]
[ ! -e "$R/deploy.json" ]
docker _ 'venue["down"] = 0; plot.append(["-p mingshan .* up -d", "venue.update(down=50)"])'
tick
on_main
grep -q '"bad":\[\]' "$R/deploy.json"
''',
# 没平的仓，候选不在新配置的撤下里：等；平了就换
"unlisted": r'''
serve Other.1
was=$(when)
change $strategy '# 2'
tick
tick
[ "$(when)" = "$was" ]
[ ! -e "$R/deploy.json" ]
docker _ 'leave()'
tick
on_main
''',
# main 上缺了要用的文件：不动，不记坏版
"unreadable": r'''
serve
was=$(when)
rm "$main/ops/compose.drill.yaml"
change $strategy '# 2'
tick
[ "$(when)" = "$was" ]
[ ! -e "$R/deploy.json" ]
''',
# 第一次：现场还是没有日志文件的旧写法，只差 compose 也换，仓照旧
"first": r'''
serve FailedBounce.1 's/ --logfile [^ ]*//'
[ ! -e "$HOME/runtime/state/logs" ]
tick
on_main
stop_kept
[ -s "$HOME/runtime/state/logs/freqtrade.log" ]
''',
# 守护报过 ready 以后，日志里又来一行连接报错：它不会再说一遍 ready，看许可没过期，照样算换好
"noise": r'''
serve FailedBounce.1
change $strategy '# 2'
docker _ 'plot.append(["-p mingshan .* exec -T guard", "say(find(\"mingshan\", \"guard\")[0], \"Connection error\")"])'
tick
on_main
grep -q '"guard":"ready"' "$R/deploy.json"
''',
# 正好在换的时候止损成交，交易库里记了平仓，不算不同。没成交止损单却没了，退回
"closed": r'''
serve FailedBounce.1
change $strategy '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "leave()"])'
tick
on_main
[ -z "$(ls "$R/events")" ]
fails grep -q 'mingshan-drill .* restart guard' "$T/calls"
''',
"lost": r'''
serve FailedBounce.1
old=$(where)
change $strategy '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "venue.update(stops=[])"])'
fails tick
[ "$(where)" = "$old" ]
grep -q '持仓、止损单' "$R"/events/deploy-????????.json
''',
# 换上以后仓变大了，或者峰值变低了：都退回
"grown": r'''
serve FailedBounce.1
old=$(where)
change $strategy '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "venue.update(held={\"AAVEUSDT\": \"-0.2\"})"])'
fails tick
[ "$(where)" = "$old" ]
grep -q '持仓、止损单' "$R"/events/deploy-????????.json
''',
"peak": r'''
serve FailedBounce.1
old=$(where)
docker _ 'venue["equity"] = "110"'
docker _ 'venue["equity"] = "105"'
sleep 0
grep -q '"peak":"11/10"' "$R/journal.ndjson"
change $strategy '# 2'
cat > "$T/lib/sink.py" <<'EOF'
import hashlib, json, sys
from pathlib import Path
def sink(risk, tree):  # 账改得前后对得上，只有峰值低了，守护看不出来
    sys.path.insert(0, str(tree)); from ops.risk.nav import encode
    row = json.loads((risk/"journal.ndjson").read_text()); del row["digest"]
    row["state"]["nav"]["peak"] = "21/20"; row["digest"] = hashlib.sha256(encode(row)).hexdigest()
    (risk/"journal.ndjson").write_bytes(encode(row) + b"\n"); (risk/".tip").write_text(row["digest"])
EOF
docker _ 'plot.append(["-p mingshan .* up -d", "from sink import sink; sink(T/\"home/risk\", T/\"src\")"])'
fails tick
[ "$(where)" = "$old" ]
grep -q '峰值或锁和换前不同' "$R"/events/deploy-????????.json
[ -e "$R/continuity" ]
[ ! -e "$R/halt" ]
[ ! -s "$R/.writer" ]
stop_kept
# 旧守护只会停发。支持下限的守护须自己读回旧峰，按 110 的八成触线，不能等到 105 的八成。
docker _ 'import inspect
note = json.loads((T/"home/risk/continuity").read_text())
assert ("peak_floor" in inspect.signature(sys.modules["ops.risk.halt"].Guard.event).parameters) == ("peak_floor" in note)'
if grep -q '"peak_floor"' "$R/continuity"; then
  grep -q '"peak_floor":"11/10"' "$R/continuity"
  grep -q '"peak":"11/10"' "$R/journal.ndjson"
  mark=$(cat "$R/continuity")
  docker _ 'venue.update(equity="89")'
  sleep 0
  grep -q '"value":"89/100"' "$R/journal.ndjson"
  [ ! -e "$R/halt" ]
  [ ! -s "$R/.writer" ]
  stop_kept
  docker _ 'venue.update(equity="88")'
  sleep 0
  [ -s "$R/halt" ]
  grep -q '"value":"22/25"' "$R/journal.ndjson"
  grep -q '"locked":true' "$R/journal.ndjson"
  [ "$(cat "$R/continuity")" = "$mark" ]
  [ ! -s "$R/.writer" ]
fi
''',
# 峰值没降，原有断档锁被删。补回也不能把这一轮当成换好。
"continuity_lost": r'''
serve FailedBounce.1
old=$(where)
echo '{}' > "$R/continuity"
sleep 0
change $strategy '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "(T/\"home/risk/continuity\").unlink()"])'
fails tick
[ "$(where)" = "$old" ]
grep -q '峰值或锁和换前不同' "$R"/events/deploy-????????.json
[ -e "$R/continuity" ]
[ ! -s "$R/.writer" ]
stop_kept
''',
# 换上去那一刻断电：下一次接着读回，不重启已经换好的
"power": r'''
serve FailedBounce.1
change $strategy '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "os.kill(int((T/\"pid\").read_text()), 9)"])'
eval "$(unit ExecStartPre)"
bash "$D/main/ops/deploy/deploy.sh" & echo $! > "$T/pid"
fails wait $!
[ -e "$D/pending" ]
was=$(when)
tick
on_main
[ "$(when)" = "$was" ]
[ ! -e "$D/pending" ]
stop_kept
''',
# 模拟盘跑到一半断电：现场没动。下一次就算不用换了，剩下的模拟盘也收掉；再有改动照样换
"power_drill": r'''
serve FailedBounce.1
was=$(when)
change $strategy '# 2'
docker _ 'plot.append(["mingshan-drill .* up -d", "os.kill(int((T/\"pid\").read_text()), 9)"])'
eval "$(unit ExecStartPre)"
bash "$D/main/ops/deploy/deploy.sh" & echo $! > "$T/pid"
fails wait $!
[ "$(when)" = "$was" ]
[ ! -e "$D/pending" ]
[ -n "$(docker ps -aq --filter label=com.docker.compose.project=mingshan-drill)" ]
swap $strategy '/^# 2$/d'
tick
[ "$(when)" = "$was" ]
[ -z "$(docker ps -aq --filter label=com.docker.compose.project=mingshan-drill)" ]
change $strategy '# 3'
tick
on_main
stop_kept
''',
# 退回的那一刻断电：下一次接着退，不再碰那个坏版
"power_back": r'''
serve FailedBounce.1
old=$(where)
change $strategy '# 坏：实盘起不来'
docker _ 'plot.append(["-p mingshan .*/old/ops/compose.yaml up -d --force", "os.kill(int((T/\"pid\").read_text()), 9)"])'
eval "$(unit ExecStartPre)"
bash "$D/main/ops/deploy/deploy.sh" & echo $! > "$T/pid"
fails wait $!
[ -e "$D/pending" ]
fails tick
[ "$(where)" = "$old" ]
[ ! -e "$D/pending" ]
stop_kept
was=$(when)
tick
[ "$(when)" = "$was" ]
[ "$(ls "$R/events" | wc -l)" -eq 1 ]
[ "$(grep -c -- "-p mingshan -f $D/.* up -d" "$T/calls")" -eq 1 ]
''',
# 真亏到线锁住以后照样换，锁、锁的时刻和峰值都在。守护代码变了，模拟盘多走一遍锁和重启
"locked": r'''
serve FailedBounce.1
docker _ 'venue["equity"] = "80"'
docker _ 'leave()'
sleep 0
lock=$(cat "$R/halt") book=$(cat "$R/journal.ndjson")
change ops/risk/halt.py '# 2'
tick
on_main
[ "$(cat "$R/halt")" = "$lock" ]
[ ! -s "$R/.writer" ]
[ "$(cat "$R/journal.ndjson")" = "$book" ]
grep -q '"guard":"flat"' "$R/deploy.json"
grep -q 'mingshan-drill .* restart guard' "$T/calls"
''',
# 只改最多仓数：模拟盘也要走到线锁住和重启。两次看锁都在、许可是空的、不再开仓。配置里别的改动、同一个数换个写法，不多走
"most": r'''
serve FailedBounce.1
swap $config 's/"max_open_trades": 1,/"max_open_trades":1,/; s/"entry": 5,/"entry": 6,/'
tick
on_main
fails grep -q '^compose -p mingshan-drill .* restart guard' "$T/calls"
swap $config 's/"max_open_trades":1,/"max_open_trades": 2,/'
docker _ 'plot += [["mingshan-drill .* " + c, "r = T/\"home/runtime/drill/risk\"; print((r/\"halt\").exists(), (r/\".writer\").stat().st_size, find(\"mingshan-drill\", \"freqtrade\")[0][\"state\"], file=(T/\"seen\").open(\"a\"))"] for c in ("restart guard", "logs freqtrade guard")]'
tick
on_main
stop_kept
grep -q '"max_open_trades": 2,' "$D/live/$config"
[ "$(cat "$T/seen")" = "True 0 paused"$'\n'"True 0 paused" ]
[ "$(grep -c '^compose -p mingshan-drill .* restart guard' "$T/calls")" -eq 1 ]
''',
# 只改最多仓数，守护没变但本来就锁不住：不换，现场不动，也不再试
"most_lock": r'''
export ROUND=3
swap ops/risk/nav.py 's/5 \* value <= 4 \* peak/False/'
serve FailedBounce.1
was=$(when)
swap $config 's/"max_open_trades": 1,/"max_open_trades": 2,/'
fails tick
kept
fails grep -q '^compose -p mingshan-drill .* restart guard' "$T/calls"
''',
# 只改最多仓数，锁住了，一重启账和锁都退回锁之前：不换，现场不动，也不再试
"most_restart": r'''
export ROUND=3
serve FailedBounce.1
was=$(when)
swap $config 's/"max_open_trades": 1,/"max_open_trades": 2,/'
docker _ 'plot += [["mingshan-drill .* stop guard", "import shutil; shutil.copytree(T/\"home/runtime/drill/risk\", T/\"unlocked\")"],
  ["mingshan-drill .* restart guard", "import shutil; r = T/\"home/runtime/drill/risk\"; assert (r/\"halt\").exists(); shutil.rmtree(r); shutil.copytree(T/\"unlocked\", r)"]]'
fails tick
kept
grep -q '^compose -p mingshan-drill .* restart guard' "$T/calls"
''',
# 新版一上来锁就没了：退回，叫大将军
"lock_lost": r'''
serve
docker _ 'venue["equity"] = "80"'
sleep 0
[ -e "$R/halt" ]
old=$(where)
change $strategy '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "(T/\"home/risk/halt\").unlink()"])'
fails tick
[ "$(where)" = "$old" ]
grep -q '峰值或锁和换前不同' "$R"/events/deploy-????????.json
[ "$(ls "$R"/events/deploy-????????-back.json | wc -l)" -eq 1 ]
[ -e "$R/halt" ]
[ ! -s "$R/.writer" ]
''',
# 换镜像：先拉好再试，拉不到就等
"image": r'''
serve
was=$(when)
swap ops/compose.yaml 's/sha256:3/sha256:4/'
docker _ 'venue["missing"] = "gone"'
tick
[ "$(when)" = "$was" ]
docker _ 'venue["missing"] = "here"'
tick
on_main
grep -q '"image":"freqtradeorg/freqtrade@sha256:4' "$R/deploy.json"
''',
}


def test_timer_install():
    install = Path("ops/deploy/mingshan-deploy.service").read_text().split("[Unit]")[0]
    for timer in ("mingshan-deploy.timer", "mingshan-replay.timer"):
        for command in ("cp", "systemctl enable"):
            assert any(timer in args.split() for args in re.findall(rf"\b{command} ([^&;\n]+)", install))


# 换上以后被限频，手里的仓平不掉：等，不算坏
CASES |= {f"limit_{code}": CASES["stuck_net"].replace("stuck=1", f"stuck={code}") for code in (429, 418)}

CASES["bad_start_new"] = "left=new fault=有仓就报错\n" + CASES["bad_start"]
CASES["bad_start_mixed"] = "left=mixed fault=有仓就断网\n" + CASES["bad_start"]
CASES["back_late"] = "late=1\n" + CASES["back_crash"]
CASES["back_guard_stalled"] = "export LIMIT=3 ROUND=2\n" + CASES["back_guard"].replace(
    "g.update(dead=True)", r'g.update(stalled=True); os.utime(T/\"home/risk/.writer\", (1, 1))').replace('g["dead"]', 'g["stalled"]')
# 交易导出停更，也能从交易所独立确认止损丢失，走 MISS 而不是 LIMIT。
CASES["lost_stale"] = "export LIMIT=4\n" + CASES["lost"].replace(
    "venue.update(stops=[])", r'venue.update(stops=[]); find(\"mingshan\", \"freqtrade\")[0].update(api=False)')
CASES["lock_no_journal"] = "export LIMIT=2\n" + CASES["lock_lost"].split("fails tick")[0].replace(
    ".unlink()", r'.unlink(); (T/\"home/risk/journal.ndjson\").unlink()') + r'''
fails tick
[ -s "$R/halt" ]
[ ! -s "$R/.writer" ]
[ -e "$D/pending" ]
'''
CASES["continuity_replaced"] = CASES["continuity_lost"].replace(".unlink()", '.write_text(\\"new\\")')
CASES["continuity_uncovered"] = CASES["continuity_lost"].replace("fails tick", r'''
export LIMIT=3
docker _ 'plot.append(["-p mingshan .*/old/ops/compose.yaml up -d --force", "find(\"mingshan\", \"freqtrade\")[0].update(api=False)"])'
fails tick
[ -e "$D/pending" ]  # 只补了锁，旧版交易记录还没读到
docker _ 'find("mingshan", "freqtrade")[0].update(api=True); venue.update(stops=[])'
fails tick > "$T/said"
[ ! -e "$D/pending" ]
''').replace("stop_kept", """grep -q '止损单 9001' "$T/said" """)
# 退峰又断网。第一次本地读回就要锁住，不能等下一次连得上交易所才补。
CASES["peak_offline"] = CASES["peak"].replace("fails tick", r'''
docker _ 'check = ["-p mingshan .* run .*python guard", "world[\"blocked\"] = venue[\"down\"] and (T/\"home/risk/continuity\").exists()"]
plot.append(["-p mingshan .* up -d", f"venue.update(down=5); plot.append({check!r})"])'
fails tick
docker _ 'assert world["blocked"]'
''')

# 换版时「减」「收」后按余仓重挂止损，不能记坏版。缺单、数量仍是原仓（守护也会 ready）、旧成交、其他卖出都要按持仓不同退回。
for step in ("reduce", "take", "missing", "large", "stale", "other", "weaker", "partial", "wrong", "known", "sequence"):
    CASES[f"cutover_{step}"] = rf'''
serve
old=$(where)
change $strategy '# 2'
docker _ 'eth("{step}")'
''' + (r'''
tick
on_main
grep -q '"guard":"ready".*"bad":\[\]' "$R/deploy.json"
[ -z "$(ls "$R/events")" ]
''' if step in ("reduce", "take") else r'''
fails tick
[ "$(where)" = "$old" ]
grep -q '持仓、止损单.*和换前不同' "$R"/events/deploy-????????.json
''')


def test_guards_share_one_address():
    """演练的守护 30 秒看一次，正式的不写这个变量，还是 6 秒。几个守护共用一个出口，超了币安会封 IP，平仓都发不出去。"""
    live, drill = (Path("ops", f).read_text() for f in ("compose.yaml", "compose.drill.yaml"))
    assert "GUARD_SECONDS" not in live and live.count('LIVE_GUARD: "1"') == 1 and 'environment: {LIVE_GUARD: "0", GUARD_SECONDS: "30"}' in drill
    if (accept := Path("ops/deploy/accept.sh")).exists():
        script, = re.findall(r"^edit '([^']*LIVE_GUARD[^']*)' ops/compose.yaml$", accept.read_text(), re.M)
        copy = subprocess.check_output(["sed", script], input=live, text=True)
        assert copy.count('LIVE_GUARD: "0", GUARD_SECONDS: "30"') == 1 and 'LIVE_GUARD: "1"' not in copy


@pytest.mark.parametrize("case", CASES)
def test_deploy(tmp_path, case):
    assert subprocess.call(["bash", "-c", HOST + CASES[case], "-", tmp_path, sys.executable]) == 0
