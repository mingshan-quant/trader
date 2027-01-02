import json, pytest, re, subprocess, sys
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
copy_shared() {
  for file in user_data/lead_signal.py user_data/lead_callbacks.py; do
    [ ! -f "$file" ] || cp "$file" "$1/"
  done
}
cp -R user_data/strategies user_data/config-production.public.json "$T/src/user_data"
copy_shared "$T/src/user_data"
cp README.md "$T/src"; chmod -R u+w "$T/src"
# 用生产配置的策略和标签演练接管。仓数、挂单期限、撤下时间和镜像摘要按用例设定。
"$PYTHON" - "$T/src" <<'EOF'
import json, re, sys
from pathlib import Path
top = Path(sys.argv[1]); conf = top/"user_data/config-production.public.json"; c = json.loads(conf.read_text())
c.update(max_open_trades=1, position_adjustment_enable=False)
c["unfilledtimeout"]["entry"] = 5
c["撤下"][next(iter(c["撤下"]))]["天"] = 0
c["撤下"]["Legacy"] = {}
conf.write_text(json.dumps(c, ensure_ascii=False, indent=2))
yaml = top/"ops/compose.yaml"; yaml.write_text(re.sub(r"&image [^\s]+", "&image freqtradeorg/freqtrade@sha256:3" + "0" * 63, yaml.read_text()))
EOF
echo '{"exchange": {"key": "k", "secret": "s"}, "api_server": {"username": "u", "password": "p"}}' > "$HOME/exchange/ft.json"
echo '{"boxes": {}, "venue": {"held": {}, "stops": [], "equity": "100", "wallet": "100", "down": 0, "noise": 0}, "plot": []}' > "$T/world.json"
printf '#!/bin/sh\nexec "%s" -S -B "%s/docker.py" "$@"\n' "$PYTHON" "$T/bin" > "$T/bin/docker"
printf '#!/bin/sh\n' > "$T/bin/chown"
printf '#!/bin/sh\n[ "$1" != 1 ] || /bin/sleep 1\nexec docker _ pass\n' > "$T/bin/sleep"  # 等一会儿，就是在跑的容器各走一轮
[ "${3-}" != package ] && command -v git > /dev/null || printf '#!/bin/sh\nexec "%s" -S -B "%s/git.py" "$@"\n' "$PYTHON" "$T/bin" > "$T/bin/git"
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
        prices = {"AAVEUSDT": "100", "ETHUSDT": "1600", "ZECUSDT": "47"}
        rows = [dict(symbol=s, positionAmt=q, entryPrice=prices.get(s), markPrice=prices.get(s), liquidationPrice="1456" if s == "ETHUSDT" else None) for s, q in venue["held"].items()]
        return lambda *a: dict(
            fapiPublicGetTime=dict(serverTime=int(time.time() * 1000)), fapiPrivateGetIncome=venue.get("income", []), fapiPrivateGetOpenOrders=venue.get("opened", []), fapiPrivateGetOrder=venue.get("terminal"),
            fapiPrivateV2GetAccount=dict(multiAssetsMargin=False, totalMarginBalance=venue["equity"], totalWalletBalance=venue["wallet"], positions=[dict(p, isolated=venue.get("isolated", True)) for p in rows]),
            fapiPrivateV3GetPositionRisk=venue.get("positions", rows), fapiPrivateGetOpenAlgoOrders=venue["stops"])[name]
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
def start(box): box.update(on=True, at=time.time_ns(), dead=False, api=True, loop=0, state="running", last=None)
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
                 open_fill_timestamp=timegm(time.strptime(t["open_date"][:19], "%Y-%m-%d %H:%M:%S")) * 1000,
                 orders=[dict(order_id=o["order_id"], is_open=bool(o["ft_is_open"]), ft_order_side=o["ft_order_side"])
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
def eth():
    box = find("mingshan", "freqtrade")[0]
    config = json.loads(Path(host(box, "/opt/config.json")).read_text())
    tag = next(iter(config["撤下"]))
    enter(tag)
    if tag in config.get("逐笔止损", {}):
        venue["eth"] = dict(leverage=config["逐笔止损"][tag]["杠杆"], stop_loss_abs=1521, liquidation_price=1456)
    sql(find("mingshan", "freqtrade")[0], "update trades set pair='ETH/USDT:USDT', is_short=0, amount=0.015",
        "update orders set ft_order_side='buy' where order_id='77'")
    venue["held"] = {"ETHUSDT": "0.015"}
    venue["stops"][0].update(symbol="ETHUSDT", side="SELL", quantity="0.015", triggerPrice="1521")
def dual():
    eth()
    sql(find("mingshan", "freqtrade")[0], "insert into trades select 2, 'ZEC/USDT:USDT', 1, 0, 0.1, 'Legacy.1', open_date from trades",
        "insert into orders (ft_trade_id, order_id, ft_is_open, ft_order_side) values (2, '9003', 1, 'stoploss')")
    venue["held"]["ZECUSDT"] = "0.1"
    venue["stops"].append(dict(venue["stops"][0], symbol="ZECUSDT", algoId="9003", quantity="0.1", triggerPrice="45"))
def answering(on):  # 对答案跑着，或跑完了。照真的，一次性容器，和正式那套同一个项目名
    boxes.pop("replay", None)
    if on: boxes["replay"] = dict(id="replay", project="mingshan", service="replay", on=True, dead=False, at=time.time_ns(), dir="", image="", log=[])
def leave(): venue.update(held={}, stops=[]); close(find("mingshan", "freqtrade")[0])  # 止损成交

class Client:  # 守护连的本机接口。Freqtrade 没起来，box 是 None，每个方法都报错
    def __init__(self, box): self.box = box
    def status(self):
        result = [t for t in rows(self.box) if t["is_open"]]
        for t in result:
            if t["pair"] == "ETH/USDT:USDT": t.update(venue.get("eth", {}))
        if result and venue.get("opened") and venue["opened"][0]["side"] == "BUY":
            result[0]["orders"].append(dict(order_id="8", is_open=True, ft_order_side="buy", filled=0, remaining=0.1))
        if venue.get("entry") and self.box["project"] == "mingshan":
            pair = "AAVE/USDT:USDT"
            order = dict(order_id="8", is_open=True, ft_order_side="buy", filled=0, amount=0.1, remaining=0.1,
                         order_type="limit", status="open", safe_price=50, pair=pair)
            result.append(dict(trade_id=1, is_open=True, enter_tag="Legacy.1", open_fill_timestamp=None, amount=0.1, is_short=False, pair=pair, orders=[order]))
        return result
    def trades(self, **_): return dict(trades=[t for t in rows(self.box) if not t["is_open"]])
    def show_config(self): return dict(state=self.box["state"], dry_run=self.box["project"] != "mingshan", margin_mode=venue.get("mode", "isolated"))
    def health(self): return dict(last_process_ts=int(time.time()) if self.box["loop"] else None)
    def stopbuy(self): self.box["state"] = "paused"
    def forceexit(self, *_, **__): close(self.box)

def replay(box): pass  # 对答案的容器，跑着就行

def freqtrade(box):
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
    if "坏：有仓就报错" in text and busy: oops = f"ERROR - Unexpected error KeyError('bad') calling <bound method {config['strategy']}.custom_exit>\nTraceback (most recent call last):\nKeyError: 'bad'"
    if "坏：有仓就抛值错" in text and busy: oops = f"WARNING - Strategy caused the following exception: ValueError('bad') in {config['strategy']}.custom_exit:1, calling custom_exit"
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
    if box.get("fault") == "stall": return
    if box["last"] == "margin" and venue.get("freeze"):
        result = "margin"  # 守护卡住，导出线程照常
        if venue["freeze"] in (2, 3) and cmd[0] == "_":  # 下一拍写完净值，卡在查持仓之前
            time.sleep(1)
            with halt.Guard(root, ccxt.binanceusdm({}), client) as g:
                if venue["freeze"] == 3:
                    line = g.receipt(g.step(), box["last"])
                    say(box, line)
                    time.sleep(.002)  # 假交易所按毫秒走；相邻两拍不能同一毫秒。
                g.update(False)
                if venue["freeze"] == 3 and line == "margin " + halt.snapshot(g.journal)[3]:
                    (T/"stale-receipt").touch()
            venue["freeze"] = True
    else:
        with halt.Guard(root, ccxt.binanceusdm({}), client) as g:
            if box["project"] == "mingshan" and venue.get("refuse"):
                from unittest.mock import patch
                def write(path, data, put=halt.put):
                    if path == g.journal: raise OSError("满了")
                    put(path, data)
                with patch.object(halt, "put", write): result = g.step()
                if result == "hold" and not (root/".writer").read_bytes() and (root/".line").exists():
                    (T/"held").touch()
                venue["refuse"] -= 1
                venue["equity"] = "120"  # 新高只出现一拍
            else: result = g.step()
        if line := g.receipt(result, box["last"]): say(box, line)
    box["last"], halt.time = result, Space(sleep=lambda _: sys.exit())
    if box.get("fault") == "silent": return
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
        if world.pop("fail_up", False): return 1
        for name, spec in specs.items():
            if names and name not in names: continue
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
    elif verb == "build":
        import hashlib
        digest = hashlib.sha256(sys.stdin.buffer.read()).hexdigest()
        assert args[-2:] == ["mingshan-freqai:" + digest, "-"]
        return venue["missing"] == "gone" or venue.pop("missing") != "here"
    elif verb == "image": return "missing" in venue
    elif verb == "pull": return venue["missing"] == "gone" or venue.pop("missing") != "here"
    elif verb == "_": exec(args[0], globals())  # 测试自己摆现场用
    else: sys.exit(f"假 docker 不认 {verb}")

if "exec -T guard python" not in " ".join(cmd): pulse()  # 读回同一拍的日志和账，不在两者之间强插一拍。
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
elif verb == "ls-tree":
    for name in args[args.index("--") + 1:]:
        if (store/log[0][0]/name).is_file(): print(name)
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
config=user_data/config-production.public.json main=$T/src
strategy=user_data/strategies/$("$PYTHON" -c 'import json,sys; print(json.load(sys.stdin)["strategy"])' < "$main/$config").py
unit() { sed -n "s|@HOME@|$HOME|g; s/^$1=-*//p" "$main/ops/deploy/mingshan-deploy.service"; }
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
  [ "$(grep -c 'mingshan-drill .* up -d freqtrade' "$T/calls")" -eq 1 ]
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
# 只改共用规则也必须带仓换版，交易和回放挂同一份。
"shared_strategy": r'''
serve Legacy.1
echo '# 2' >> "$main/user_data/strategies/shared.py"
git -C "$main" add user_data/strategies/shared.py
merge
tick
on_main
linked
stop_kept
cmp "$main/user_data/strategies/shared.py" "$D/live/user_data/strategies/shared.py"
grep -q '"guard":"ready"' "$R/deploy.json"
[ "$(sed -n '/^services:$/,$p' "$D/live/ops/compose.yaml" | grep -c 'user_data/strategies:/freqtrade/user_data/strategies:ro')" -eq 2 ]
''',
# 只改共用信号也必须换版。两份文件都取主线原件，实盘和回放各挂一份只读。
"lead_shared": r'''
serve Legacy.1
change user_data/lead_signal.py '# 2'
tick
on_main
stop_kept
bot=$(docker ps -q --filter label=com.docker.compose.project=mingshan --filter label=com.docker.compose.service=freqtrade)
grep -Fq './risk/notional.py:/freqtrade/ops/risk/notional.py:ro' "$D/live/ops/compose.yaml"
docker exec "$bot" python -Bc 'from ops.risk.notional import notional, quantity'
for path in user_data/lead_signal.py user_data/lead_callbacks.py; do
  cmp "$main/$path" "$D/live/$path"
  [ "$(grep -Fc "../$path:/freqtrade/$path:ro" "$D/live/ops/compose.yaml")" -eq 2 ]
  hash=$(docker exec "$bot" sha256sum "/freqtrade/$path" | cut -d' ' -f1)
  grep -Fq "\"$path\":\"$hash\"" "$R/deploy.json"
done
from=$(grep -o '"same":[0-9]*' "$R/deploy.json")
sleep 1
change user_data/lead_callbacks.py '# 3'
tick
on_main
stop_kept
[ "$(grep -o '"same":[0-9]*' "$R/deploy.json")" != "$from" ]
''',
# 换上后主程序起不来，退回到不含带单模块的旧版，仍能核对旧四处摘要。
"lead_back": r'''
serve Legacy.1 '/lead_.*[.]py/d'
old=$(where)
rm "$HOME/old/user_data/lead_signal.py" "$HOME/old/user_data/lead_callbacks.py"
change $strategy '# 坏：实盘起不来'
fails tick
[ "$(where)" = "$old" ]
linked
stop_kept
[ ! -e "$D/pending" ]
wrote 'deploy-[0-9a-f]\{8\}.json'
fails wrote 'deploy-[0-9a-f]\{8\}-back.json'
''',
# 用镜像内的 git 替身拉取提交原件，再从换好的目录启动守护入口和 Freqtrade 的策略加载器。
"package": r'''
serve
cp -R user_data/strategies user_data/config-production.public.json "$main/user_data"
copy_shared "$main/user_data"
cp ops/compose.yaml "$main/ops/"
git -C "$main" add -A
merge
tick
on_main
linked
cmp ops/compose.yaml "$D/live/ops/compose.yaml"
cmp user_data/config-production.public.json "$D/live/$config"
cd "$D/live"
grep -Fq 'entrypoint: [python, -B, -m, ops.risk.halt]' ops/compose.yaml
"$PYTHON" -B -m ops.risk.halt --help | grep -q -- --init
"$PYTHON" -B - <<'EOF'
import json
from pathlib import Path
from freqtrade.enums import RunMode
from freqtrade.resolvers import StrategyResolver
from user_data import lead_signal, lead_callbacks
for module in (lead_signal, lead_callbacks):
    assert Path(module.__file__).resolve().parent == Path("user_data").resolve()
config = json.loads(Path('user_data/config-production.public.json').read_text())
strategy = StrategyResolver.load_strategy(dict(config, runmode=RunMode.DRY_RUN, user_data_dir=Path('user_data'),
                                               strategy_path='user_data/strategies', candle_type_def='futures'))
assert type(strategy).__name__ == config["strategy"]
EOF
''',
# 带仓切到不含共用规则的包，再遇坏版时仍回到刚通过的目录。
"package_rollback": r'''
serve Legacy.1
change $strategy '# 2'
tick
on_main
linked
stop_kept
old=$(where)
[ ! -e "$D/live/user_data/strategies/user_data" ]
change $strategy '# 坏：换止损'
fails tick
[ "$(where)" = "$old" ]
linked
[ ! -e "$D/live/user_data/strategies/user_data" ]
wrote 'deploy-[0-9a-f]\{8\}-back.json'
''',
# 从旧版换上来，新版核不过要能原样退回。
"legacy_rollback": r'''
serve Legacy.1
old=$(where)
change $strategy '# 坏：换止损'
fails tick
[ "$(where)" = "$old" ]
linked
[ ! -e "$D/live/user_data/strategies/user_data" ]
wrote 'deploy-[0-9a-f]\{8\}-back.json'
''',
# 带仓换。策略和 main 一样，成交时间、止损单、峰值不动，旧日志还在，记录写全；没变化和无关变更都不重启
"swap": r'''
serve Legacy.1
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
# 换好了却没记上（盘满）：留着待办，下一次只再读回、再记，不重启。
"unsaved": r'''
serve Legacy.1
change $strategy '# 2'
mkdir "$D/.save"
fails tick
on_main
[ -e "$D/pending" ]
[ ! -e "$R/deploy.json" ]
was=$(when)
rmdir "$D/.save"
tick
[ "$(when)" = "$was" ]
[ ! -e "$D/pending" ]
grep -q '"guard":"ready"' "$R/deploy.json"
''',
# 只换守护，怎么开平没变：对答案接着从原来那一刻判，不从头算。策略一变就从这回算。
"same": r'''
serve Legacy.1
at() { grep -o "\"$1\":[0-9]*" "$R/deploy.json" | cut -d: -f2; }
change $strategy '# 2'
tick
from=$(at same)
[ "$from" = "$(at verified)" ]
sleep 1
change ops/risk/halt.py '# 2'
tick
[ "$(at same)" = "$from" ]
[ "$(at verified)" -gt "$from" ]
sleep 1
swap $strategy 's/^# 2$/# 3/'
tick
[ "$(at same)" -gt "$from" ]
[ "$(at same)" = "$(at verified)" ]
''',
# 坏版第二轮换掉老仓的止损单，旧守护停下前刚写过交易记录，不能拿它当新版写的：退回，记下不再试；合入修正就接着换
"bad_stop": r'''
serve Legacy.1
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
# 大将军删掉坏版记录原样再试，又坏了：另写一份提醒，不能被头一回的同名文件吞掉。换版记录和提醒都要先落盘再改名。
"bad_again": r'''
printf '#!/bin/sh\nprintf "%%s\\n" "$@" >> "$T/synced"\nexec /bin/sync "$@"\n' > "$T/bin/sync"
printf '#!/bin/sh\ncase "$2" in */deploy.json | */events/*) grep -qxF "$1" "$T/synced" || { touch "$T/unsynced"; exit 1; } ;; esac\nexec /bin/mv "$@"\n' > "$T/bin/mv"
chmod +x "$T/bin/sync" "$T/bin/mv"
serve Legacy.1
change $strategy '# 坏：有仓就报错'
fails tick
[ "$(ls "$R/events" | wc -l)" -eq 1 ]
echo '{"bad":[]}' > "$R/deploy.json"
sleep 1; sleep 1
fails tick
[ "$(ls "$R/events" | wc -l)" -eq 2 ]
fails grep -q '已退回' "$R"/events/*.json
[ ! -e "$T/unsynced" ]
''',
# 交易所止损原样，只有交易库里的止损单号变了。要按换前不同退回，不能只当守护停发，退回也不回滚交易库。
"db_stop": r'''
serve Legacy.1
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
serve Legacy.1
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
serve Legacy.1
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
serve Legacy.1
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
serve Legacy.1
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
serve Legacy.1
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
serve Legacy.1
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
serve Legacy.1
change $strategy '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "venue.update(noise=8)"])'
tick
on_main
[ "$(docker logs "$(docker ps -q --filter label=com.docker.compose.project=mingshan --filter label=com.docker.compose.service=freqtrade)" | grep -c ' - ERROR - ')" -eq 8 ]
[ -z "$(ls "$R/events")" ]
''',
# main 能打包却读不出版本号：不换。照旧换会写出一份不成格式的 deploy.json，看板和回放都读不了。
"no_version": r'''
serve Legacy.1
change $strategy '# 2'
was=$(when) real=$(command -v git)
printf '#!/bin/sh\ncase "$*" in *--first-parent*) exit 128 ;; esac\nexec "%s" "$@"\n' "$real" > "$T/git"
chmod +x "$T/git"
PATH="$T:$PATH" tick
[ "$(when)" = "$was" ]
[ ! -e "$R/deploy.json" ]
rm "$T/git"
tick
on_main
linked
stop_kept
''',
# 一直断网，退回旧版也一样：先不换，不记坏版，好了接着换
"blackout": r'''
serve Legacy.1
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
serve Legacy.1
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
serve Legacy.1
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
serve Legacy.1
old=$(where)
change ops/risk/halt.py '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "(T/\"home/risk/continuity\").write_text(\"{}\"); venue.update(equity=\"125\")"])'
fails tick
[ "$(where)" = "$old" ]
[ -e "$R/continuity" ]
grep -q '"bad":\[{' "$R/deploy.json"
stop_kept
[ ! -s "$R/.writer" ]
docker _ 'venue.update(equity="100")'
sleep 0
[ -e "$R/halt" ]
[ -e "$R/continuity" ]
docker _ 'assert not rows(find("mingshan", "freqtrade")[0])[0]["is_open"]'
''',
# 守护停发要退，退到一半断电：下一次接着退，照样不记坏版
"power_hold": r'''
serve Legacy.1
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
docker _ 'plot.append(["mingshan-drill .* up -d", "enter(\"Legacy.1\")"])'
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
# 坏版只在实盘起不来：读不完就退回，仓和止损单原样，守护回到 ready
"bad_start": r'''
serve Legacy.1
old=$(where)
change $strategy '# 坏：实盘起不来'
docker _ 'plot.append(["-p mingshan .*/old/ops/compose.yaml up -d --force", "boxes.clear(); code=1"])'
if tick; then exit 1; else [ "$?" -eq 1 ]; fi
docker _ 'assert not find("mingshan")'
[ -e "$D/pending" ]
fails tick
docker _ 'assert len(find("mingshan")) == 2'
[ ! -e "$D/pending" ]
[ "$(where)" = "$old" ]
stop_kept
[ "$(docker compose -p mingshan -f "$old/compose.yaml" logs --no-log-prefix --tail 1 guard)" = ready ]
wrote 'deploy-[0-9a-f]\{8\}.json'
was=$(when)
tick
[ "$(when)" = "$was" ]
docker _ 'assert len(json.loads((T/"home/risk/deploy.json").read_text())["bad"]) == 1'
''',
# 退版在替换前失败，两容器还跑着坏版。留着待办，下次只续退，两个都换回旧目录再收口。
"retry_back": r'''
serve Legacy.1
old=$(where)
change $strategy '# 坏：有仓就报错'
docker _ 'plot.append(["-p mingshan .* up -d", "world.update(fail_up=True)"])'
fails tick
on_main
docker _ 'assert len(find("mingshan")) == 2'
[ -s "$D/pending" ]
wrote 'deploy-[0-9a-f]\{8\}-back.json'
fails tick
[ "$(where)" = "$old" ]
docker _ 'assert len(find("mingshan")) == 2'
[ ! -e "$D/pending" ]
stop_kept
[ "$(grep -c -- "-p mingshan -f $D/.* up -d" "$T/calls")" -eq 1 ]
''',
# 坏守护一直停发。带着仓，模拟盘分不出来，换上去读不到 ready 就退回
"bad_guard": r'''
serve Legacy.1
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
serve Legacy.1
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
[ "$(grep -c 'mingshan-drill .* up -d freqtrade' "$T/calls")" -eq 1 ]
[ -z "$(docker ps -aq --filter label=com.docker.compose.project=mingshan-drill)" ]
wrote 'deploy-[0-9a-f]\{8\}.json'
''',
# 连不上币安不算坏。换之前断，等下一次；换上去才断，断着的时间不算，恢复了接着读
"offline": r'''
export LIMIT=3
serve Legacy.1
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
# 两仓中一仓的数量有冲突，冲突行在首尾都应在换前停下。恢复一致后照常换。
"dual": r'''
serve
docker _ 'dual()'
was=$(when)
change $strategy '# 2'
for at in 0 2; do
  for qty in 0.332 0; do
    docker _ "venue['positions'] = [dict(symbol=s, positionAmt=q, entryPrice=p, markPrice=p) for s, q in venue['held'].items() for p in ['1600' if s=='ETHUSDT' else '47']]
venue['positions'].insert($at, dict(symbol='ETHUSDT', positionAmt='$qty'))"
    tick
    [ "$(when)" = "$was" ]
    fails grep -q 'mingshan-drill .* up ' "$T/calls"
  done
done
docker _ 'del venue["positions"]'
tick
on_main
grep -q '"guard":"ready".*"bad":\[\]' "$R/deploy.json"
''',
"dual_probe": r'''
export ROUND=3
serve
was=$(when)
change $strategy '# 2'
docker _ 'plot.append(["mingshan-drill .* up -d", "enter(\"Legacy.1\"); venue.update(positions=[dict(symbol=\"ETHUSDT\", positionAmt=q) for q in (\"0.1\", \"0.2\")])"])'
tick
[ ! -e "$R/deploy.json" ]
[ "$(when)" = "$was" ]
docker _ 'del venue["positions"]'
tick
on_main
stop_kept
''',
"dual_after": r'''
export MISS=0
serve Legacy.1
old=$(where)
change $strategy '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "venue.update(positions=[dict(symbol=\"ETHUSDT\", positionAmt=q) for q in (\"0.1\", \"0.2\")])"])'
fails tick > "$T/result"
grep -q '读回 2：' "$T/result"
[ "$(where)" = "$old" ]
stop_kept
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
serve Legacy.1 's/ --logfile [^ ]*//'
[ ! -e "$HOME/runtime/state/logs" ]
tick
on_main
stop_kept
[ -s "$HOME/runtime/state/logs/freqtrade.log" ]
''',
# 守护报过 ready 以后，日志里又来一行连接报错：它不会再说一遍 ready，看许可没过期，照样算换好
"noise": r'''
serve Legacy.1
change $strategy '# 2'
docker _ 'plot.append(["-p mingshan .* exec -T guard", "say(find(\"mingshan\", \"guard\")[0], \"Connection error\")"])'
tick
on_main
grep -q '"guard":"ready"' "$R/deploy.json"
''',
# 正好在换的时候止损成交，交易库里记了平仓，不算不同。没成交止损单却没了，退回
"closed": r'''
serve Legacy.1
change $strategy '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "leave()"])'
tick
on_main
[ -z "$(ls "$R/events")" ]
''',
"lost": r'''
serve Legacy.1
old=$(where)
change $strategy '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "venue.update(stops=[])"])'
fails tick
[ "$(where)" = "$old" ]
grep -q '持仓、止损单' "$R"/events/deploy-????????.json
''',
# 换上以后仓变大了，或者峰值变低了：都退回
"grown": r'''
serve Legacy.1
old=$(where)
change $strategy '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "venue.update(held={\"AAVEUSDT\": \"-0.2\"})"])'
fails tick
[ "$(where)" = "$old" ]
grep -q '持仓、止损单' "$R"/events/deploy-????????.json
''',
"peak": r'''
serve Legacy.1
old=$(where)
docker _ 'venue["equity"] = "110"'
docker _ 'venue["equity"] = "105"'
sleep 0
grep -q '"peak":"11/10"' "$R/journal.ndjson"
change $strategy '# 2'
cat > "$T/lib/sink.py" <<'EOF'
import hashlib, json, sys
from pathlib import Path
def sink(risk, tree, plot=None, venue=None):  # 账改得前后对得上，只有峰值低了，守护看不出来
    sys.path.insert(0, str(tree)); from ops.risk.nav import encode
    row = json.loads((risk/"journal.ndjson").read_text()); del row["digest"]
    row["state"]["nav"]["peak"] = "21/20"; row["digest"] = hashlib.sha256(encode(row)).hexdigest()
    (risk/"journal.ndjson").write_bytes(encode(row) + b"\n"); (risk/".tip").write_text(row["digest"])
    last, rebound = 111, 105  # 读到低峰之后、停妥之前，守护又记了一拍新高
    if venue is not None:  # 净值 0.95 划入 100，已经跌穿换前末峰 1.20 的八成，停妥前又涨回来
        import time
        venue.update(equity="195", wallet="200", income=[dict(incomeType="TRANSFER", asset="USDT", income="100", tranId=7, time=int(time.time()*1000))])
        last = rebound = 205
    if plot is not None:
        plot.extend([["-p mingshan .* run .*--entrypoint python guard", f'venue.update(equity="{last}")'],
                     ["-p mingshan .* stop guard", f'venue.update(equity="{rebound}")']])
EOF
docker _ 'plot.append(["-p mingshan .* up -d", "from sink import sink; sink(T/\"home/risk\", T/\"src\")"])'
fails tick
[ "$(where)" = "$old" ]
grep -q '峰值或锁和换前不同' "$R"/events/deploy-????????.json
sleep 0  # 退回后守护接着记，峰值是换前那个
grep -q '"peak":"11/10"' "$R/journal.ndjson"
[ ! -e "$R/continuity" ]
change $strategy '# 3'
docker _ 'plot.append(["-p mingshan .* up -d", "from sink import sink; sink(T/\"home/risk\", T/\"src\", plot)"])'
fails tick
grep -q '"peak":"111/100"' "$R/journal.ndjson"
change $strategy '# 4'
docker _ 'plot.append(["-p mingshan .* run .*--entrypoint python freqtrade", "venue.update(equity=\"120\"); save(); guard(find(\"mingshan\", \"guard\")[0]); venue.update(equity=\"105\")"])'
docker _ 'plot.append(["-p mingshan .* up -d", "from sink import sink; sink(T/\"home/risk\", T/\"src\", plot, venue)"])'
fails tick
[ -e "$D/pending" ]
docker _ 'g, = find("mingshan", "guard"); assert g["on"] and g["last"] == "halt"; leave()'
fails tick
grep -q '"shares":"3900/19"' "$R/journal.ndjson"
grep -q '"id":"7"' "$R/journal.ndjson"
grep -q '"peak":"6/5"' "$R/journal.ndjson"
grep -q '"locked":true' "$R/journal.ndjson"
[ -e "$R/halt" ]
[ ! -s "$R/.writer" ]
''',
# 换上去那一刻断电：下一次接着读回，不重启已经换好的
"power": r'''
serve Legacy.1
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
serve Legacy.1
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
serve Legacy.1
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
# 到线锁住以后照样换，原锁、锁定时刻和峰值都在。模拟盘照常验证全停和重启。
"locked": r'''
serve Legacy.1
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
# 守护在净值超过 1 时误用现值覆盖更高峰值，须由原演练拦下。
"peak_drill": r'''
export ROUND=3
serve Legacy.1
was=$(when)
swap ops/risk/nav.py 's/max(peak, value)/value if value > 1 else peak/'
fails tick
kept
''',
# 只改最多仓数，守护没变但本来就锁不住：不换，现场不动，也不再试
"most_lock": r'''
export ROUND=3
swap ops/risk/nav.py 's/5 \* value <= 4 \* peak/False/'
serve Legacy.1
was=$(when)
swap $config 's/"max_open_trades": 1,/"max_open_trades": 2,/'
fails tick
kept
fails grep -q '^compose -p mingshan-drill .* restart guard' "$T/calls"
''',
# 只改最多仓数，锁住了，一重启账和锁都退回锁之前：不换，现场不动，也不再试
"most_restart": r'''
export ROUND=3
serve Legacy.1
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
''',
# 构建时只交 Dockerfile，失败不换，成功后所有服务必须使用该标签。
"freqai_image": r'''
serve
was=$(when)
tag=mingshan-freqai:$(sha256sum < "$main/ops/deploy/freqai.Dockerfile" | cut -c1-64)
swap ops/compose.yaml "s|freqtradeorg/freqtrade@sha256:3[0-9a-f]*|$tag|"
docker _ 'venue["missing"] = "gone"'
tick
[ "$(when)" = "$was" ]
docker _ 'venue["missing"] = "here"'
tick
on_main
grep -q "$tag" "$R/deploy.json"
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


# 真断档时，旧守护接回后仍按断档内的新高判停。镜像改变也要覆盖。
CASES["gap_image"] = CASES["gap_guard"].replace("change ops/risk/halt.py '# 2'", "swap ops/compose.yaml 's/sha256:3/sha256:4/'")

# 首次读回时才见到指纹硬链接，退回前后都不准改写或解除。
CASES["gap_fingerprint"] = (CASES["gap_guard"].replace(" up -d", " exec -T guard sh")
    .replace(r'(T/\"home/risk/continuity\").write_text(\"{}\")', r'os.link(T/\"home/risk/.tip\", T/\"home/risk/continuity\")')
    .replace('[ -e "$R/continuity" ]', '[ "$R/continuity" -ef "$R/.tip" ]'))

# 磁盘暂时拒写不是断档。只出现一拍的峰值先落判定记录，磁盘恢复后并回主账。
CASES["gap_peak"] = r"""
serve Legacy.1
old=$(where)
change ops/risk/halt.py '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "venue.update(refuse=1, equity=125)"])'
tick
on_main
[ -e "$T/held" ]
stop_kept
[ ! -e "$R/continuity" ]
[ ! -e "$R/halt" ]
[ ! -e "$R/.line" ]
grep -q '"peak":"5/4"' "$R/journal.ndjson"
docker _ 'venue.update(refuse=0, equity="100")'
sleep 0
[ -e "$R/halt" ]
[ ! -s "$R/.writer" ]
docker _ 'assert not rows(find("mingshan", "freqtrade")[0])[0]["is_open"]'
"""
# 连续拒写时退回也不能恢复许可，守护仍要按原峰值平仓。
CASES["gap_pending"] = (CASES["gap_peak"].replace("refuse=1", "refuse=9999")
    .replace("on_main", '[ "$(where)" = "$old" ]')
    .replace('[ ! -e "$R/.line" ]', '[ ! -s "$R/.writer" ]').replace('"$R/journal.ndjson"', '"$R/.line"'))
CASES["gap_late"] = CASES["gap_pending"].replace(" up -d", " exec -T guard sh")
# 只给恢复成功的场景留足读回时间。合并队列繁忙时一次补峰就能耗尽默认的 6 秒。
CASES["gap_peak"] = "export LIMIT=60\n" + CASES["gap_peak"]

# 旧版已接管，退避跨过两次定时。只读回，不能每次重启有仓的主程序和守护。
CASES["back_cooldown"] = r"""
serve Legacy.1
old=$(where)
change $strategy '# 坏：有仓就报错'
docker _ 'plot.append(["-p mingshan .*/old/ops/compose.yaml up -d --force", "plot.append([\"--entrypoint python guard\", \"code=76\"])"])'
fails tick
[ -s "$D/pending" ]
[ "$(where)" = "$old" ]
was=$(when)
docker _ 'plot.append(["--entrypoint python guard", "code=76"])'
fails tick
[ -s "$D/pending" ]
[ "$(when)" = "$was" ]
fails tick
[ ! -e "$D/pending" ]
[ "$(when)" = "$was" ]
[ "$(grep -c -- "^compose -p mingshan .*/old/ops/compose.yaml up -d --force" "$T/calls")" -eq 1 ]
stop_kept
"""


CASES["back_peak_cooldown"] = (CASES["peak"].split("fails tick")[0]
    + CASES["back_cooldown"][CASES["back_cooldown"].index("docker _"):]
    + r"""
grep -q '"peak":"11/10"' "$R/journal.ndjson"
[ "$(grep -c -- "^compose -p mingshan .* stop guard" "$T/calls")" -eq 1 ]
""")


# 换上以后被限频，手里的仓平不掉：等，不算坏
CASES |= {f"limit_{code}": CASES["stuck_net"].replace("stuck=1", f"stuck={code}") for code in (429, 418)}

# 两次读回都到 ready 才动收尾。次轮同版须复读，保留首次已存的核验时间，不再请求 up。
for fault in ("ok", "write", "mv", "ln", "rm", "image", "empty", "mv_dir", "ln_dir", "mark"):
    CASES[f"finish_{fault}"] = f"export fault={fault}\n" + r'''
serve Legacy.1
ln -s "$HOME/old" "$D/live"
echo '{"commit":"old","merged":70,"started":80,"verified":81,"guard":"ready","image":"old","sha256":{},"bad":[]}' > "$R/deploy.json"
change $strategy '# 2'
export original=$PATH now=101
mkdir "$T/finish"
cat > "$T/finish/inject" <<'EOF'
#!/bin/sh
set -e
cmd=${0##*/}
export PATH=$original
if [ "$cmd $*" = "date +%s" ]; then
  if [ -s "$D/pending" ]; then echo "$now"; else echo 100; fi
  exit
fi
if [ -s "$D/pending" ]; then
  case "$cmd $*" in
    "docker logs --since "*" guard"*)
      echo guard >> "$T/reads"
      if [ "$(wc -l < "$T/reads")" -eq 2 ]; then
        cp "$D/pending" "$T/first"
        case "$fault" in
          write) mkdir "$D/.save" ;;
          mv_dir) mv "$R/deploy.json" "$T/prior"; mkdir "$R/deploy.json" ;;
          ln_dir) mv "$D/live" "$T/prior"; mkdir "$D/live" ;;
        esac
      fi ;;
  esac
  if [ -e "$T/first" ]; then
    for last do :; done
    case "$fault:$cmd:$last" in
      mv:mv:"$R/deploy.json"|ln:ln:"$D/live"|rm:rm:"$D/pending"|mark:mv:"$D/pending"|image:docker:--images|empty:docker:--images)
        touch "$T/hit"
        [ "$fault" = empty ] && exit 0
        exit 1 ;;
    esac
  fi
fi
exec "$cmd" "$@"
EOF
chmod +x "$T/finish/inject"
for cmd in date docker mv ln rm; do ln -s inject "$T/finish/$cmd"; done
export PATH=$T/finish:$PATH
rc=0
tick > "$T/said" || rc=$?
[ "$(wc -l < "$T/reads")" -eq 2 ]
on_main
was=$(when)
expected=101
if [ "$fault" = ok ]; then
  [ "$rc" = 0 ]
  [ ! -e "$D/pending" ]
  linked
  cp "$R/deploy.json" "$T/receipt"
else
  [ "$rc" = 1 ]
  fails grep -q '换好了' "$T/said"
  [ -s "$D/pending" ]
  if [ "$fault" = mark ]; then expected=202; fi
  ( . "$D/pending"; [ "$new/ops" = "$(where)" ]; [ "$old" = "$HOME/old" ]
    if [ "$fault" = mark ]; then [ -z "${verified:-}" ]; else [ "$verified" = 101 ]; fi )
  case "$fault" in
    write) rmdir "$D/.save" ;;
    mv_dir) rmdir "$R/deploy.json" ;;
    ln_dir) rmdir "$D/live" ;;
    *) [ -e "$T/hit" ] ;;
  esac
fi
now=202 fault=''
tick >> "$T/said"
[ "$(when)" = "$was" ]
[ "$(grep -c -- "-p mingshan -f $D/.* up -d" "$T/calls")" -eq 1 ]
if [ "$rc" = 0 ]; then cmp "$T/receipt" "$R/deploy.json"; [ "$(wc -l < "$T/reads")" -eq 2 ]
else [ "$(wc -l < "$T/reads")" -eq 4 ]; fi
linked
stop_kept
[ ! -e "$D/pending" ]
. "$T/first"
[ "$(grep -cx "换好了：$sha" "$T/said")" -eq 1 ]
image=freqtradeorg/freqtrade@sha256:3$(printf '%063d' 0)
[ "$(cat "$R/deploy.json")" = "{\"commit\":\"$sha\",\"merged\":$merged,\"started\":100,\"verified\":$expected,\"guard\":\"ready\",\"image\":\"$image\",\"sha256\":$next,\"same\":$expected,\"bad\":[]}" ]
'''


# 只换守护时，收尾中断不能重置原来的对账起点或忘记被否决的版本。
CASES["finish_guard_resume"] = (CASES["finish_mv_dir"]
    .replace("change $strategy", "change ops/risk/halt.py")
    .replace('"verified":81', '"verified":81,"same":71')
    .replace('"bad":[]', '"bad":[{}]')
    .replace(r'\"same\":$expected,\"bad\":[]', r'\"same\":71,\"bad\":[{}]'))


# 新回执落盘后才断电。复读时新版判坏，退回成功必须把回执和 live 一起还给原版。
for fault in ("ln", "rm"):
    CASES[f"finish_back_{fault}"] = CASES[f"finish_{fault}"].split('now=202')[0] + r"""
now=202 fault=''
docker _ 'note(find("mingshan", "freqtrade")[0], "freqtrade.strategy.strategy_wrapper - ERROR - Unexpected error calling custom_exit")'
fails tick >> "$T/said"
[ "$(where)" = "$HOME/old/ops" ]
linked
stop_kept
[ ! -e "$D/pending" ]
. "$T/first"
grep -q '"commit":"old".*"verified":81' "$R/deploy.json"
grep -Fq "\"bad\":[$next]" "$R/deploy.json"
grep -q '已退回' "$T/said"
"""


# 新版复核判坏，退回暂时没有接管。不能先把回执写成旧版，下一次只重试退回。
CASES["finish_back_wait"] = CASES["finish_back_rm"].replace('fails tick >> "$T/said"', r"""
docker _ 'world.update(fail_up=True)'
fails tick >> "$T/said"
[ -s "$D/pending" ]
on_main
fails grep -q '已退回' "$T/said"
fails grep -q '"commit":"old"' "$R/deploy.json"
fails tick >> "$T/said"
""")


# 只改策略一行或只改最多仓数，模拟盘都要到线锁住，重启后仍锁住，两次许可都为空。
for case, update in {
    "strategy_drill": "file=$strategy; change $strategy '# 2'",
    "most": """file=$config; swap $config 's/"max_open_trades": 1,/"max_open_trades": 2,/'""",
}.items():
    CASES[case] = "serve Legacy.1\n" + update + r'''
docker _ 'plot += [["mingshan-drill .* " + c, "r = T/\"home/runtime/drill/risk\"; print((r/\"halt\").exists(), (r/\".writer\").stat().st_size, find(\"mingshan-drill\", \"freqtrade\")[0][\"state\"], file=(T/\"seen\").open(\"a\"))"] for c in ("restart guard", "logs freqtrade guard")]'
tick
on_main
stop_kept
cmp "$main/$file" "$D/live/$file"
[ "$(cat "$T/seen")" = "True 0 paused"$'\n'"True 0 paused" ]
[ "$(grep -c '^compose -p mingshan-drill .* restart guard' "$T/calls")" -eq 1 ]
'''


# 停开旧标签后还会接到原仓。数量不动，交易所那张更紧的单原样保留。
for case, change in {
    "kept": "pass",
    "missing": "venue.update(stops=[])",
    "replaced": 'venue["stops"][0].update(algoId="9002", triggerPrice="1522")',
    "weaker": 'venue["stops"][0].update(triggerPrice="1520")',
    "smaller": 'venue["stops"][0].update(quantity="0.014")',
    "more": 'venue["held"]["ETHUSDT"]="0.016"',
    "less": 'venue["held"]["ETHUSDT"]="0.014"',
}.items():
    CASES[f"cutover_{case}"] = rf'''
serve
old=$(where)
change $strategy '# 2'
docker _ 'eth(); plot.append(["-p mingshan .* up -d", {json.dumps(change)}])'
''' + (r'''
tick
on_main
stop_kept
grep -q '"triggerPrice": "1521"' "$T/world.json"
grep -q '"guard":"ready".*"bad":\[\]' "$R/deploy.json"
[ -z "$(ls "$R/events")" ]
''' if case == "kept" else r'''
fails tick
[ "$(where)" = "$old" ]
grep -q '持仓、止损单.*和换前不同' "$R"/events/deploy-????????.json
''')


# margin 要连续读到两个不同秒的守护回执。假主机默认不等，若两次落在同一秒，会把正常换版判成失败。
# 换版前已放行，新版接住原仓和止损，只有逐仓不符。不能退回重新放行。
for case, wrong in (("margin_cross", r"mode=\"cross\""), ("margin_held", "isolated=False"), ("margin_fee", r'isolated=False, wallet=\"99\"')):
    CASES[case] = r'''
serve Legacy.1
[ "$(cat "$R/.writer")" -ge "$(date +%s)" ]
export STEP=1
change ops/risk/halt.py '# 2'
docker _ 'plot += [["-p mingshan .* up -d", "venue.update(''' + wrong + r''')"], ["-p mingshan .*/old/ops/.* up -d", "venue.update(mode=\"isolated\", isolated=True)"]]'
tick
on_main
linked
stop_kept
[ -f "$R/.writer" ]
[ ! -s "$R/.writer" ]
grep -q '"guard":"margin".*"bad":\[\]' "$R/deploy.json"
'''


# 空仓但共享配置覆盖成全仓，演练应停发，并照常验全停和重启。
CASES["margin_flat"] = r'''
serve
export STEP=1
change ops/risk/halt.py '# 2'
docker _ 'venue.update(mode="cross")'
tick
on_main
linked
grep -q '^compose -p mingshan-drill .* restart guard' "$T/calls"
[ -e "$HOME/runtime/drill/risk/halt" ]
[ ! -s "$HOME/runtime/drill/risk/.writer" ]
[ -f "$R/.writer" ]
[ ! -s "$R/.writer" ]
grep -q '"guard":"margin".*"bad":\[\]' "$R/deploy.json"
'''


# 首次查询有仓，启动演练时最后一仓已退出。
CASES["margin_closed"] = CASES["margin_flat"].replace("serve\n", "serve Legacy.1\n").replace(
    'venue.update(mode="cross")', 'venue.update(mode="cross"); plot.append(["mingshan-drill .* up -d", "leave()"])')


# 复核最后一仓已平时只失败一次，下一轮还能换，不能把版本记坏。
for rc, why in ((2, "持仓读数不一致"), (75, "连不上币安")):
    CASES[f"margin_retry_{rc}"] = CASES["margin_closed"].replace(
        "leave()", rf'leave(); plot.append([\"--entrypoint python guard\", \"code={rc}\"])').replace(
        "\ntick\n", f'\ntick > "$T/result"\ngrep -q "先不换：{why}" "$T/result"\n[ ! -e "$R/deploy.json" ]\ntick\n')


# 最后一仓已平，锁定但撤平没确认的版本不能通过。
CASES["margin_not_flat"] = r'''
serve Legacy.1
swap ops/risk/halt.py 's/return "flat"/return "halt"/'
docker _ 'venue.update(mode="cross"); plot.append(["mingshan-drill .* up -d", "leave()"])'
fails tick
grep -q '模拟盘没过' "$R"/events/deploy-????????.json
'''


# 守护只改口说停发，却仍在写许可，演练不能通过。
CASES["margin_permit"] = r'''
serve
was=$(when)
swap ops/risk/halt.py 's/return "ready"/return "margin"/'
fails tick
[ "$(when)" = "$was" ]
grep -q '模拟盘没过' "$R"/events/deploy-????????.json
fails grep -q '^compose -p mingshan-drill .* restart guard' "$T/calls"
'''


for name, pending in (
    ("margin_stale", r'venue.update(isolated=False, freeze=True); save(); guard(find(\"mingshan\", \"guard\")[0])'),
    ("margin_pending", r'venue.update(isolated=False); plot.append([\"logs --since .* guard\", \"venue.update(freeze=2)\"])'),
    ("margin_mismatch", r'venue.update(isolated=False); plot.append([\"logs --since .* guard\", \"venue.update(freeze=3)\"])'),
):
    CASES[name] = r'''
serve Legacy.1
old=$(where)
change ops/risk/halt.py '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "''' + pending + r'''"])'
fails tick
[ "$(where)" = "$old" ]
stop_kept
fails grep -q '"guard":"margin"' "$R/deploy.json"
'''


CASES["margin_mismatch"] += '[ -e "$T/stale-receipt" ]\n'


for mode in ("stall", "silent"):
    CASES["transfer_" + mode] = rf'''
serve Legacy.1
old=$(where)
change $strategy '# 2'
docker _ 'venue.update(opened=[dict(symbol="AAVEUSDT", orderId=8, side="BUY", type="LIMIT", status="NEW", origQty="0.1", executedQty="0")]);plot.append(["-p mingshan .* up -d", "venue.update(terminal=dict(venue[\"opened\"][0],status=\"CANCELED\"),opened=[]);find(\"mingshan\",\"guard\")[0].update(fault=\"{mode}\")"])'
fails tick
[ "$(where)" = "$old" ]
[ ! -e "$D/pending" ]
stop_kept
grep -q '"bad":\[{{' "$R/deploy.json"
'''

CASES["receipt_start"] = r'''
serve
change ops/risk/halt.py '# 2'
docker _ 'venue.update(entry=True,opened=[dict(symbol="AAVEUSDT", orderId=8, side="BUY", type="LIMIT", status="NEW", origQty="0.1", executedQty="0", price=50, reduceOnly=False)]);plot.append(["-p mingshan .* up -d", "venue.update(terminal=dict(venue[\"opened\"][0],status=\"CANCELED\"),opened=[],entry=False)"])'
sleep 0
tick
on_main
grep -q '"bad":\[\]' "$R/deploy.json"
'''

CASES["receipt_resume"] = r'''
serve Legacy.1
old=$(where)
change $strategy '# 2'
docker _ 'plot.append(["-p mingshan .* up -d", "venue.update(opened=[dict(symbol=\"AAVEUSDT\", orderId=8, side=\"SELL\", type=\"LIMIT\", status=\"NEW\", origQty=\"0.1\", executedQty=\"0\")])"])'
fails tick
[ "$(where)" = "$old" ]
[ ! -e "$D/pending" ]
[ ! -e "$R/deploy.json" ]
docker _ 'venue.update(opened=[])'
tick
on_main
stop_kept
[ ! -e "$D/pending" ]
grep -q '"bad":\[\]' "$R/deploy.json"
'''


def limited_session(tmp_path, monkeypatch, status, cutover, seconds):
    # 换版读回走和守护相同的退避。新的换版进程也必须沿用上次的截止时刻。
    import ccxt, time
    from requests import Response
    script = Path("ops/deploy/deploy.sh").read_text()
    source = script.split("look() {", 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    risk = tmp_path/"user_data/risk"
    risk.mkdir(parents=True)
    account = tmp_path/"test.json"
    account.write_text(json.dumps({"exchange": {"key":"k", "secret":"s"}}))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FT_PRIVATE_CONFIG", str(account))
    before = ""
    if cutover:
        from ops.risk import halt
        nav = dict(peak="1", locked=False, ms=1234567, ledger=[])
        (risk/".tip").write_text("same")
        monkeypatch.setattr(halt, "snapshot", lambda _: (0, dict(sequence=2, nav=nav), "same", ""))
        before = json.dumps(dict(peak="1", locks=[], seq=2, ms=nav["ms"], count=0, ledger=halt.sha256(halt.encode([])).hexdigest()))
    monkeypatch.setattr(sys, "argv", ["-", before, "0", ""])
    now, calls = [1800000000], []
    monkeypatch.setattr(time, "time", lambda: now[0])
    real = ccxt.binanceusdm
    def refused(*a, **kw):
        calls.append(now[0])
        out = Response()
        out.reason = "Too many requests"
        out.status_code, out._content = status, b'{"code":-1003,"msg":"retry"}'
        out.headers["Retry-After"] = str(seconds)
        return out
    def fake(config):
        ex = real(config)
        ex.session.request = refused
        return ex
    monkeypatch.setattr(ccxt, "binanceusdm", fake)
    return source, now, calls


def test_deploy_receipt(tmp_path, monkeypatch, capsys):
    import ccxt
    from types import SimpleNamespace

    source, _, _ = limited_session(tmp_path, monkeypatch, 429, True, 0)
    path = Path("user_data/risk/trades.json")
    row = dict(symbol="AAVEUSDT", orderId=1, side="BUY", executedQty="0", origQty="0.3")
    order = dict(order_id="1", is_open=True, ft_order_side="buy", filled=0, remaining=0.3)
    trade = dict(pair="AAVE/USDT:USDT", trade_id=1, amount=0.3, is_open=True, open_fill_timestamp=1)
    held = [dict(symbol="AAVEUSDT", positionAmt="-0.3")]
    final = dict(row, status="CANCELED")

    def query(params):
        assert params == dict(symbol="AAVEUSDT", orderId="1")
        return final
    ex = SimpleNamespace(fapiPrivateV3GetPositionRisk=lambda: held, fapiPrivateGetOpenAlgoOrders=lambda: [],
                         fapiPrivateGetOpenOrders=lambda: book, fapiPrivateGetOrder=query)
    monkeypatch.setattr(ccxt, "binanceusdm", lambda _: ex)
    def check(before, trades):
        capsys.readouterr()
        path.write_text(json.dumps(trades))
        sys.argv[1] = before
        try: exec(source, {})
        except SystemExit as error:
            return error.code if before else capsys.readouterr().out.strip()

    opening = dict(trade, orders=[order])
    book = [row]
    start = check("", [opening])
    book = [dict(row, orderId="1", origQty="0.30")]
    assert check(start, [opening]) is None
    book = []
    result = check(start, [dict(trade, orders=[])])
    held = [dict(symbol="AAVEUSDT", positionAmt="-0.2")]
    part = dict(order, is_open=False, filled=0.1, remaining=0.2)
    final = dict(row, status="CANCELED", executedQty="0.1")
    partial = check(start, [dict(trade, amount=0.2, orders=[part])])
    held = []
    final = dict(row, status="FILLED", executedQty="0.3")
    shut = dict(trade, is_open=False, orders=[dict(order, is_open=False, filled=0.3, remaining=0)])
    filled = check(start, [shut])
    old = json.loads(check("", []))
    old.pop("orders", None)
    resumed = check(json.dumps(old), [])
    book = [row]
    empty = json.dumps(dict(old, orders=[]))
    added = check(empty, [opening])
    start = check("", [opening])
    book = []
    final = dict(row, status="CANCELED")
    assert [result, partial, filled, resumed, added, check(start, [])] == [None] * 6
    book = [dict(row, symbol="BTCUSDT", orderId=2)]
    assert check(start, [dict(trade, pair="BTC/USDT:USDT", orders=[dict(order, order_id="2")])]) is None
    book = []
    final = dict(row, status="FILLED", executedQty="0.3")
    assert check(start, []) == 78
    held = [dict(symbol="AAVEUSDT", positionAmt="0.3")]
    assert check(start, [dict(shut, is_open=True, open_fill_timestamp=2)]) is None
    final = dict(row, status="NEW")
    assert check(start, []) == 78
    book = [dict(row, orderId=2)]
    assert check(start, [opening]) == 78
    book = [dict(row, origQty="0.4")]
    assert check(start, [dict(trade, orders=[dict(order, remaining=0.4)])]) == 78
    book = [row]
    for changes in (dict(order_id="2"), dict(filled=0.2), dict(remaining=0.1), dict(is_open=False)):
        assert check(start, [dict(trade, orders=[order | changes])]) == 78


@pytest.mark.parametrize("status", [418, 429])
@pytest.mark.parametrize("cutover", [False, True])
def test_deploy_respects_retry_after(tmp_path, monkeypatch, status, cutover):
    source, now, calls = limited_session(tmp_path, monkeypatch, status, cutover, 3600)
    monkeypatch.setattr("time.sleep", lambda _: None)  # 时钟不动时不能提前读
    for elapsed in (0, 10, 3599, 3600):
        now[0] = 1800000000 + elapsed
        with pytest.raises(SystemExit) as caught: exec(source, {})
        assert caught.value.code == (76 if cutover else 75)
    assert calls == [1800000000, 1800003600]


def test_deploy_respects_retry_after_without_polling(tmp_path):
    script = Path("ops/deploy/deploy.sh").read_text()
    settle = script[script.index("settle() {"):].split("\n}", 1)[0] + "\n}"
    code = settle + """
STEP=0 LIMIT=10 back=''
mark() { :; }
check() { echo x >> tries; [ "$(wc -l < tries)" -gt 1 ] || return 76; }
settle demo
"""
    result = subprocess.run(["bash", "-c", code], cwd=tmp_path, timeout=5)
    assert result.returncode and (tmp_path/"tries").read_text() == "x\n"


@pytest.mark.parametrize("seconds,rounds", [(120, 1), (121, 3)])
def test_deploy_limited_bad_version(tmp_path, monkeypatch, seconds, rounds):
    # 真读回处理合成限频。可读时新版一直报断网，每第三次限频，时限累计到点要退回。
    script = Path("ops/deploy/deploy.sh").read_text()
    source, now, calls = limited_session(tmp_path, monkeypatch, 429, True, seconds)
    monkeypatch.setattr("time.sleep", lambda n: now.__setitem__(0, now[0]+n))
    with pytest.raises(SystemExit) as caught: exec(source, {})
    assert calls == [1800000000]
    assert now[0] == 1800000000 + (seconds if rounds == 1 else 0)
    settle = script[script.index("settle() {"):].split("\n}", 1)[0] + "\n}"
    mark = next(line for line in script.splitlines() if line.startswith("mark() {"))
    code = settle + "\n" + mark + """
D=$PWD LIMIT=50 STEP=10 MISS=10 was=ready back='' before=x
sha=x merged=x start=x next=x id=x old=old new=new verified='' book=x
unset SECONDS
sync() { :; }
sleep() { SECONDS=$((SECONDS+$1)); }
check() { (( SECONDS % 30 != 20 )) || return "$limited"; return 8; }
for n in 1 2 3 4; do
  ( [ ! -f pending ] || . ./pending; SECONDS=0; settle new >/dev/null )
  if [ $? -eq 8 ]; then echo "$n"; exit 0; fi
done
exit 1
"""
    result = subprocess.run(["bash", "-c", f"limited={caught.value.code}\n"+code], cwd=tmp_path,
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 0 and result.stdout.strip() == str(rounds)


@pytest.mark.parametrize("mode,work", [
    ("同频", 6), ("同频", 14), ("始终空", 0), ("只好一拍", 0), ("正常", 6), ("稍后", 6),
    ("许可过期", 6), ("没有状态", 6), ("没有许可文件", 6), ("临近截止", 0), ("交替", 6),
])
def test_deploy_permit_sampling(tmp_path, mode, work):
    # 只替换外部读数和时钟。守护每 8 秒有 2 秒清空许可；一轮读回加休眠恰好是 16 或 24 秒。
    script = Path("ops/deploy/deploy.sh").read_text()
    functions = "\n".join(script[script.index(f+"() {"):].split("\n}", 1)[0] + "\n}"
                          for f in ("state", "check", "settle"))
    code = functions + r"""
set -uo pipefail
export LC_ALL=C
unset SECONDS
SECONDS=0 P=live R=. STEP=10 LIMIT=$3 MISS=30 SUM=: before=x was=ready back=''
mode=$1 work=$2
date() { echo 100; }
sleep() { SECONDS=$((SECONDS + $1 + work)); }
dc() { :; }
four() { :; }
on_version() { :; }
ran() { :; }
boxes() { echo guard; }
docker() { echo startup; }
timeout() { [ "$mode" = 没有状态 ] || echo ready; }
look() {
  echo "$SECONDS" >> checks
  case "$mode" in
    没有许可文件) return 0 ;;
    许可过期) printf 99 > .writer ;;
    稍后) printf 110 > .writer; (( SECONDS > 0 )) || return 78 ;;
    正常) printf 110 > .writer ;;
    同频) if (( SECONDS % 8 < 2 )); then : > .writer; else printf 110 > .writer; fi ;;
    交替) if (( SECONDS % 32 == 0 )); then printf 110 > .writer; else : > .writer; fi ;;
    只好一拍) if (( SECONDS == 0 )); then printf 110 > .writer; else : > .writer; fi ;;
    *) : > .writer ;;
  esac
}
settle demo
rc=$?
echo "$rc $SECONDS"
"""
    limit = 32 if mode == "临近截止" else 160
    result = subprocess.run(["bash", "-c", code, "-", mode, str(work), str(limit)], cwd=tmp_path,
                            capture_output=True, text=True, check=True, timeout=5)
    rc, elapsed = map(int, result.stdout.splitlines()[-1].split())
    calls = list(map(int, (tmp_path/"checks").read_text().split()))
    step = work + 10
    assert all(b - a >= step for a, b in zip(calls, calls[1:]))
    if mode == "同频":
        assert rc == 0 and elapsed < limit
        assert all(t % 8 >= 2 for t in calls[-2:]) and calls[-1] - calls[-2] == step
    elif mode == "稍后":
        assert rc == 0 and calls == [0, step, 2 * step]
    elif mode == "正常":
        assert rc == 0 and calls == [0, step]
    else:
        assert rc == 1 and calls[-1] < limit <= elapsed
        if mode in ("始终空", "只好一拍"):
            assert elapsed == limit
        else:
            assert calls == list(range(0, limit, step))


def test_guards_share_one_address():
    """演练的守护 30 秒看一次，正式的不写这个变量，还是 6 秒。几个守护共用一个出口，超了币安会封 IP，平仓都发不出去。"""
    live, drill = (Path("ops", f).read_text() for f in ("compose.yaml", "compose.drill.yaml"))
    assert "GUARD_SECONDS" not in live and live.count('LIVE_GUARD: "1"') == 1 and 'environment: {LIVE_GUARD: "0", GUARD_SECONDS: "30"}' in drill


def test_guard_comes_back():
    # 停着守护的时候断电，开机也要自己起来。两个常驻容器的日志都有上限。
    text = Path("ops/compose.yaml").read_text()
    bot, guard = re.search(r"\n  freqtrade:\n(.*?)\n  guard:\n(.*?)\n  #", text, re.S).groups()
    assert "\n    restart: always" in guard and "\n    logging: *logs" in guard and "\n    logging: *logs" in bot
    assert '&logs {driver: json-file, options: {max-size: 20m, max-file: "5"}}' in text


CASES["drill_warm"] = r'''
serve
change $strategy '# 2'
docker _ 'plot += [["mingshan-drill .* up -d", "find(\"mingshan-drill\", \"freqtrade\")[0].update(loop=1)"],
    ["mingshan-drill .* logs freqtrade$", "r=T/\"home/runtime/drill/risk/.writer\"; print(len(find(\"mingshan-drill\", \"guard\")),r.stat().st_size,file=(T/\"warm\").open(\"w\"))"]]'
tick
on_main
[ "$(cat "$T/warm")" = "0 0" ]
[ "$(grep -c 'mingshan-drill .* up -d --no-deps' "$T/calls")" -eq 1 ]
grep -q '^compose -p mingshan-drill .* restart guard' "$T/calls"
[ -e "$HOME/runtime/drill/risk/halt" ]
[ ! -s "$HOME/runtime/drill/risk/.writer" ]
'''

for case, signal in {
    "drill_http_limit": 'note(find("mingshan-drill","freqtrade")[0], LIMITED[429])',
    "drill_code_limit": 'note(find("mingshan-drill","freqtrade")[0], "binance -1003")',
    "drill_raw_limit": 'note(find("mingshan-drill","freqtrade")[0], "HTTP 429")',
    "drill_guard_limit": '(T/"home/runtime/drill/risk/.read-after").write_text(str(time.time()+60))',
}.items():
    CASES[case] = r'''
serve
was=$(when)
change $strategy '# 2'
docker _ 'plot.append(["mingshan-drill .* up -d", ''' + json.dumps(signal) + r'''])'
tick
[ "$(when)" = "$was" ]
[ ! -e "$R/deploy.json" ]
[ -z "$(docker ps -aq --filter label=com.docker.compose.project=mingshan-drill)" ]
fails grep -q 'mingshan-drill .* up -d --no-deps' "$T/calls"
'''


CASES["drill_history"] = r'''
serve Legacy.1
change $strategy '# 2'
market=data/binance/futures
src="$HOME/runtime/state/$market"
dst="$HOME/runtime/drill/state/$market"
mkdir -p "$src"
echo data > "$src/ETH_USDT_USDT-1m-futures.feather"
echo unrelated > "$src/other.feather"
ln -s other.feather "$src/BTC_USDT_USDT-1m-futures.feather"
tick
on_main
cmp "$src/ETH_USDT_USDT-1m-futures.feather" "$dst/ETH_USDT_USDT-1m-futures.feather"
[ ! "$src/ETH_USDT_USDT-1m-futures.feather" -ef "$dst/ETH_USDT_USDT-1m-futures.feather" ]
[ ! -e "$dst/other.feather" ]
[ ! -e "$dst/BTC_USDT_USDT-1m-futures.feather" ]
'''


CASES["ws_recovery"] = CASES["half"].replace(
    "freqtrade.strategy.strategy_wrapper", "freqtrade.exchange.exchange_ws"
).replace("ccxt.base.errors.NetworkError", "ccxt.base.errors.ChecksumError")


@pytest.mark.parametrize("case", CASES)
def test_deploy(tmp_path, case):
    assert subprocess.call(["bash", "-c", HOST + CASES[case], "-", tmp_path, sys.executable, case]) == 0


def test_deploy_arguments(tmp_path):
    for args in (["--other"], [""], ["--legacy"], ["--legacy", "extra"]):
        assert subprocess.call(["/bin/bash", "ops/deploy/deploy.sh", *args],
                               env={"HOME": str(tmp_path), "PATH": str(tmp_path)}, stderr=subprocess.DEVNULL) == 64
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("receipt", ["一致", "数量不同", "委托号不同", "方向不同", "账已换", "已过期", "许可已换", "摘要不符", "导出较新"])
def test_readback_same_beat(tmp_path, monkeypatch, receipt):
    import ccxt, os
    from unittest.mock import Mock
    from ops.risk import beat

    source, now, _ = limited_session(tmp_path, monkeypatch, 429, True, 0)
    root = Path("user_data/risk")
    before = dict(json.loads(sys.argv[1]), held={}, orders=[], trades={}, stops={})
    sys.argv[1] = json.dumps(before)
    start = now[0]
    sys.argv[2] = str(start - 5)
    path = root/"trades.json"
    path.write_text("[]")
    written = start + 20 if receipt == "导出较新" else start - 2
    os.utime(path, (written, written))
    ex = Mock()
    monkeypatch.setattr(ccxt, "binanceusdm", lambda _: ex)
    for stamp in [start, start + 10]:
        now[0] = stamp
        orders, trades = [], []
        for i in range(37):
            symbol = f"COIN{i}"
            oid = i + stamp
            orders.append(dict(symbol=symbol+"USDT", orderId=oid, side="BUY", executedQty="0", origQty="0.3"))
            order = dict(order_id=str(oid), is_open=True, ft_order_side="buy", filled=0, remaining=0.3)
            trades.append(dict(pair=symbol+"/USDT:USDT", trade_id=i+1, amount=.3, is_open=True,
                               open_fill_timestamp=None, orders=[order]))
        if receipt == "数量不同": trades[1]["orders"][0]["remaining"] = .2
        if receipt == "委托号不同": trades[2]["orders"][0]["order_id"] = "0"
        if receipt == "方向不同": trades[3]["orders"][0]["ft_order_side"] = "sell"
        ex.fapiPrivateV3GetPositionRisk.return_value = ex.fapiPrivateGetOpenAlgoOrders.return_value = []
        ex.fapiPrivateGetOpenOrders.return_value = orders
        tip = "other" if receipt == "账已换" else "same"
        at = stamp - (7 if receipt == "已过期" else 1)
        (root/".writer").write_text(str(stamp+12 if receipt == "许可已换" else at+12))
        beat.publish(root, dict(observed=at*1000, book=({}, None, tip), venue=(orders, [], [], trades)), at+12)
        if receipt == "摘要不符":
            p = root/".guard-beat"
            p.write_text(p.read_text().replace('"COIN0USDT"', '"OTHERUSDT"'))
        if receipt == "一致":
            exec(source, {})
            assert not ex.mock_calls
        else:
            with pytest.raises(SystemExit) as result:
                exec(source, {})
            assert result.value.code == 78


def test_fetch_failure_leaves_running_version(tmp_path):
    # 起点没有网络，不能带着上次未切换的缓存目录重启。
    import os
    unit = Path('ops/deploy/mingshan-deploy.service').read_text().replace('@HOME@', str(tmp_path))
    line = next(line.split("=", 1)[1] for line in unit.splitlines() if line.startswith("ExecStartPre="))
    assert not line.startswith("-")
    (tmp_path/'deploy/main').mkdir(parents=True)
    git = tmp_path/'git'
    git.write_text('#!/bin/sh\nexit 1\n')
    git.chmod(0o700)
    env = dict(os.environ, PATH=str(tmp_path)+":"+os.environ['PATH'])
    assert subprocess.run(line, shell=True, env=env).returncode != 0
    (tmp_path/'deploy/pending').write_text("交接未完成")
    assert subprocess.run(line, shell=True, env=env).returncode == 0


def test_rotate_lead_utc(tmp_path):
    import os
    risk = tmp_path/"risk"
    risk.mkdir()
    (risk/"trades.json").write_text("[]")
    tmp_path = tmp_path/"runtime/state"
    tmp_path.mkdir(parents=True)
    from ops.deploy.host import rotate
    midnight = 1_798_329_600 // 86400 * 86400
    active = tmp_path/"lead_orders.jsonl"
    log = tmp_path/"lead_orders.2020-01-01.jsonl"
    trial = tmp_path/"trial-2020-01-01.json"
    for p in (active, log, trial):
        p.write_bytes(b'order\n')
        os.utime(p, (midnight-1 if p == active else 1,) * 2)
    rotate(tmp_path, midnight, midnight - 5)
    assert not active.exists() and not log.exists() and trial.exists()
    rotated, = tmp_path.glob("lead_orders.*.jsonl")
    active.write_bytes(b'new\n')
    os.utime(active, (midnight + 2,) * 2)
    rotate(tmp_path, midnight + 3, midnight - 5)
    assert rotated.read_bytes() == b'order\n' and active.read_bytes() == b'new\n'
    rotate(tmp_path, midnight + 6 * 86400, midnight + 5 * 86400)
    assert rotated.exists()
    os.utime(risk/"trades.json", (midnight + 7 * 86400,) * 2)
    rotate(tmp_path, midnight + 7 * 86400, midnight + 6 * 86400)
    assert not rotated.exists()


@pytest.mark.parametrize("age,busy,failed", [(179, False, False), (180, False, False), (181, True, False), (181, False, True)])
def test_heartbeat_only_restarts_freqtrade(tmp_path, monkeypatch, age, busy, failed):
    from ops.deploy import host
    import os
    state, risk = tmp_path/"runtime/state", tmp_path/"risk"
    state.mkdir(parents=True)
    risk.mkdir()
    now = 1_798_329_600
    (risk/'.tip').write_text('same')
    (state/'tradesv3.sqlite').write_bytes(b'unchanged')
    quotes = state/'lead_quotes.jsonl'
    quotes.touch()
    os.utime(quotes, (now, now))
    commands = []
    def call(*args):
        commands.append(args)
        if args[0] == 'systemctl': return 'activating' if busy else 'inactive'
        if args[1] == 'ps': return 'bot'
        if args[1] == 'inspect': return '2026-01-01T00:00:00.000000000Z'
        if args[1] == 'logs':
            return host.time.strftime('%Y-%m-%dT%H:%M:%S.000000000Z Bot heartbeat. PID=1', host.time.gmtime(now-age))
        assert args == ('docker', 'restart', 'bot')
        if failed: raise subprocess.CalledProcessError(1, args)
        return 'bot'
    mem = tmp_path/'meminfo'
    mem.write_text('MemTotal: 64 kB\nMemAvailable: 16 kB\n')
    monkeypatch.setattr(host, "call", call)
    host.run(tmp_path, now, mem)
    metrics = json.loads((risk/'host-metrics.json').read_text())
    assert metrics['memory_available'] == 16384 and metrics['disk_total'] >= metrics['disk_free'] > 0
    assert metrics['heartbeat'] == now-age
    assert (risk/'.tip').read_text() == 'same' and (state/'tradesv3.sqlite').read_bytes() == b'unchanged'
    assert [('docker', 'restart', 'bot')] * (age >= 180 and not busy) == [c for c in commands if 'restart' in c]
    assert bool(list((risk/'events').glob('restart_failed-*.json'))) == failed
    host.run(tmp_path, now+181, mem)
    host.run(tmp_path, now+190, mem)
    assert len(list((risk/'events').glob('feed_gap-*.json'))) == 1


def test_host_metrics_use_risk_owner(tmp_path, monkeypatch):
    import os
    from ops.deploy import host
    uid, gid = tmp_path.stat().st_uid, tmp_path.stat().st_gid
    state, risk = tmp_path/'runtime/state', tmp_path/'risk'
    state.mkdir(parents=True)
    risk.mkdir()
    old = state/"lead_quotes.jsonl"
    old.touch()
    os.utime(old, (1, 1))
    mem = tmp_path/"mem"
    mem.write_text("MemTotal: 2 kB\nMemAvailable: 1 kB\n")
    monkeypatch.setattr(host, "call", lambda *a: "")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    calls = []
    monkeypatch.setattr(os, "fchown", lambda fd, u, g: calls.append((os.fstat(fd).st_ino, u, g)))
    host.run(tmp_path, 200, mem)
    files = [risk/'host-metrics.json', risk/'events', risk/'events/feed_gap-200.json']
    for f in files:
        assert (f.stat().st_ino, uid, gid) in calls
        assert not f.stat().st_mode & 0o077


def test_rotate_waits_for_closed_and_reconciled(tmp_path):
    import os
    from ops.deploy.host import rotate
    from ops.risk.cashbook import order_digest
    state, risk = tmp_path/'runtime/state', tmp_path/'risk'
    state.mkdir(parents=True)
    risk.mkdir()
    now, day = 1_800_057_600, 86400
    start = now - 9 * day
    import time
    date = time.strftime('%Y-%m-%d', time.gmtime(start))
    files = [state/f'lead_{name}.{date}.jsonl' for name in ('orders', 'scores', 'quotes', 'skips')]
    for file in files:
        file.write_text('{"trade_id":7}\n')
        os.utime(file, (start, start))
    t = dict(trade_id=7, open_timestamp=start*1000, is_open=True, pair="BTC/USDT:USDT", enter_tag="LeadLimit",
             is_short=False, orders=[dict(order_id='1', filled=1, ft_order_side='buy')])
    receipt = risk/'trial-7.json'
    check = risk/f'replay-{date}.json'
    def remains():
        if (risk/"trades.json").exists(): os.utime(risk/"trades.json", (now,) * 2)
        rotate(state, now, now - day)
        assert len({f.exists() for f in files}) == 1
        return files[0].exists()
    assert remains()
    (risk/'trades.json').write_text("{}")
    assert remains()
    (risk/'trades.json').write_text(json.dumps([t]))
    assert remains()
    t.update(is_open=False, close_timestamp=(start+10)*1000)
    (risk/'trades.json').write_text(json.dumps([t]))
    assert remains()
    receipt.write_text(json.dumps(dict(t, version=1, checked_ms=(start+20)*1000, orders=order_digest(t), quote="100", net="1")))
    check.write_text('[{"trade_id":7,"diff":"未知","close":"2027"}]')
    assert remains()
    check.write_text('[{"trade_id":7,"diff":"","close":"2027"}]')
    assert not remains() and receipt.exists() and check.exists()


def test_heartbeat_resumes_after_missing_one_read(monkeypatch):
    from ops.deploy import host
    import time
    now = 1_800_057_600
    def call(*args):
        if args[1] == "ps": return "bot"
        if args[1] == "inspect": return "2026-01-01T00:00:00.000000000Z"
        if args[1] == "logs":
            return "" if int(args[-2]) > now - 45 else time.strftime("%Y-%m-%dT%H:%M:%S.000000000Z Bot heartbeat. PID=1", time.gmtime(now - 45))
        pytest.fail("应先核实断续期间的原生心跳")
    monkeypatch.setattr(host, "call", call)
    metrics = {}
    host.watch(now, dict(ts=now - 15, heartbeat=now - 181), metrics, set())
    assert metrics["heartbeat"] == now - 45
