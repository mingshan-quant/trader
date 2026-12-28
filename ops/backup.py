"""原生缺口：launchd 不校验异机净值连续性，也不认交易编号。独立的 launchd 异机备份。收到过锁就保留，旧快照和半截传输不覆盖现有副本。丞相送来解锁事件，旧账旧锁才改名留底、重新收。"""
import json, os, re, signal, subprocess, tempfile, time
from ops.risk.nav import F, snapshot
from pathlib import Path
from ops.board import STATE, add, current, entered, ingest, kind, replace_file

# watch 写的几种提醒。好了以后按这个从看板首行去掉，写法变了这里也要变。
MINE = re.compile(r".+ \d+ 分钟没动|御史有反例等重放|对答案有 \d+ 笔分不清|.+停没停查不了 \w+|\S+ 能送，(?:独验还没登记|本机台账未见独验，先查在途和已揭样本)|\S+和 main 满 3 小时还不一样")
# 和 deploy.sh 的 FOUR 是同一份。
FOUR = ("user_data/strategies", "user_data/config-production.public.json", "ops/compose.yaml", "ops/risk")

# 锁、提醒和净值账先收，成交、换版和对账记录排最后，断在后面不耽误前面。都带减号，缺哪份都不影响别的。后三样进 risk/，免得当成提醒。
WANT = b"""-get risk/halt
-get risk/continuity
-get risk/events/*.json
-get risk/journal.ndjson
-get risk/.tip .tip
-get -p risk/trades.json risk/
-get -p risk/deploy.json risk/
-get -p risk/replay-*.json risk/
-get risk/journal.ndjson next
-get risk/.tip next.tip
"""


def unlocked(file):
    # 只认编号等于文件名的解锁事件。读不懂的不算，照常进看板待核。
    try: event = json.loads(file.read_text())
    except ValueError: return False
    return isinstance(event, dict) and (event.get("kind"), event.get("id")) == ("unlock", file.stem)


class Clash(ValueError):
    """账传全了，却和手上那份接不上：锁没了、峰值低了、序号倒退。和断线、传一半不是一回事。"""


def forward(old, new):
    a, b = old["nav"], new["nav"]
    if (new["sequence"] <= old["sequence"] or a["locked"] and not b["locked"]
            or F(b["peak"]) < F(a["peak"]) or b["at"] < a["at"]
            or a["ledger"] != b["ledger"][:len(a["ledger"])]):
        raise Clash


def mirror(src, peer):
    dst = peer / "journal.ndjson"
    raw, new, tip, _ = snapshot(src / dst.name)
    verified = []
    expected = (src / ".tip").read_text()
    if expected != tip:
        # 两个文件分开传，可能正好跨一次更新。复读要成对，只认指纹追上同一份账或账追上下一份指纹。
        first, digest = new, tip
        raw, new, tip, prev = snapshot(src / "next")
        if tip != (src / "next.tip").read_text():
            raise ValueError
        if tip == expected and prev == digest and new["sequence"] == first["sequence"] + 1:
            forward(first, new)
            verified.append(first["nav"])
        elif tip != digest or prev != expected:
            raise ValueError
    if dst.exists():
        text, old, _, _ = snapshot(dst)
        if raw == text:
            if not (peer / ".tip").exists() or (peer / ".tip").read_text() != tip:
                replace_file(peer / ".tip", tip)
            if any((peer / lock).exists() for lock in ("halt", "continuity")): os.utime(dst, (time.time(),) * 2)  # 锁着时守护不写新账，又收到同一份就算还在
            return
        forward(old, new)
    replace_file(dst, raw)
    replace_file(peer / ".tip", tip)
    # 看板刷新之间可能跨季。备份已落地，只另留交易所季末当日最后一份核平的净值。
    verified.append(new["nav"])
    if expected == tip and len(verified) == 1:
        # 两份都合法时，第二份可能是午夜前最后的读数。只供报表，净值副本的接续规则不变。
        try:
            _, second, fingerprint, previous = snapshot(src / "next")
            if (fingerprint != tip and fingerprint == (src / "next.tip").read_text()
                    and (second["sequence"] != new["sequence"] + 1 or previous == tip)):
                forward(new, second)
                verified.append(second["nav"])
        except (OSError, KeyError, TypeError, ValueError, ArithmeticError): pass
    for nav in verified:
        try:
            day, after = (time.gmtime(nav["at"] + 32400 + dt) for dt in (0, 86400))
            if nav["sure"] is True and day.tm_mon % 3 == 0 and after.tm_mday == 1:
                path = peer / time.strftime("季末-%F.json", day)
                try:
                    if json.loads(path.read_bytes())["at"] > nav["at"]: continue
                except (FileNotFoundError, KeyError, TypeError, ValueError): pass
                close = {k: nav[k] for k in ("at", "value", "peak")}
                # 复核可能跨午夜，甚至直接全停。保留当时判线用的高点，不用旧读数代替。
                if "high" in nav.get("recheck", {}):
                    close["recheck"] = dict(high=nav["recheck"]["high"], offset=len(nav["ledger"]))
                replace_file(path, json.dumps(close))
        except (OSError, KeyError, TypeError, ValueError, OverflowError): pass


def collect(src, cash, wake):
    # 成交原样存进 策略库/真钱/，换版和对账记录存它下面的 risk/，缺了不算错，停久了 watch 会报。
    trades = cash / "trades.json"
    for file in sorted(src.glob("*.json"), reverse=True):  # 先存最新的有效回放，旧日补档才知道是否要单独叫醒
        dest = trades if file.name == trades.name else cash / "risk" / file.name
        try:
            text, old = file.read_text(), json.loads(dest.read_text()) if dest.exists() else None
            new = json.loads(text)  # 半截的读不成，旧的留着
            if dest == trades:
                known, now = ({t["trade_id"]: t for t in rows or ()} for rows in (old, new))
                # 已平的少了，或变回没平，就是丞相换了库或回滚，不拿它盖掉真钱记录。大将军核过，把旧的改名，下一分钟重收。没成交就撤的单，原生会删，不算少。
                if any(entered(t) is not None and (i not in now or entered(now[i]) is None
                       or not t.get("is_open") and now[i].get("is_open")) for i, t in known.items()):
                    continue
                # 平仓也叫：量成本那类标签，上一笔入了账才开下一笔，没人叫就停在那里。平仓时刻是原生写的，新冒出来一个算一次。
                closed = [{(t["trade_id"], t["close_timestamp"]) for t in rows or () if t.get("close_timestamp")} for rows in (old, new)]
                if now.keys() - known.keys() or closed[1] - closed[0]:
                    wake.touch()  # 先叫醒再存，中间断了，下一分钟再叫
            if new != old:
                if old is None and file.match("replay-*.json") and re.search('"diff":"未知(?!：换版前)', text) and any(x > dest for x in dest.parent.glob("replay-*.json")): wake.touch()
                dest.parent.mkdir(parents=True, exist_ok=True)
                replace_file(dest, text)
            os.utime(dest, (file.stat().st_mtime,) * 2)  # 记丞相导出的时刻，导出停了也看得出
        except (OSError, KeyError, TypeError, ValueError):
            continue


def backup(state=STATE):
    root = Path(json.loads((state / "host.json").read_text())["root"])
    peer, wake = state / "halt-backup-v5", state / "wake"
    failed, deferred = {}, False
    events = peer / "events"
    events.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(dir=state) as tmp:
            src = Path(tmp)
            (src / "risk").mkdir()
            # 2026-12-26 00:40 实测四次，取全一遍 22 到 36 秒，净值账 9 到 16 秒才到。加上 watch 的 20 秒会过一分钟，上一轮没完 launchd 不会并着起，只晚几秒。
            try:
                subprocess.run(["/usr/bin/sftp", "-q", "-b", "-", "-F", str(state/"private/ssh/config"),
                    "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oClearAllForwardings=yes",
                    "-oForwardAgent=no", "chengxiang"], cwd=tmp, timeout=45, capture_output=True, input=WANT)
            except subprocess.TimeoutExpired:
                pass  # 退出码和超时都不作数，收没收全看内容：净值账对指纹，成交要读得成
            for file in src.glob("*.json"):
                if not (events / file.name).exists() and file.read_bytes().rstrip().endswith(b"}"):
                    moved = {}
                    if unlocked(file):
                        for name in ("journal.ndjson", ".tip", "halt", "continuity"):
                            if (peer / name).exists():
                                moved[peer / name] = (peer / name).rename(peer / f"{name}.{file.stem}")
                    try:
                        replace_file(events / file.name, file.read_text())
                    except (OSError, UnicodeDecodeError):
                        # 解除事件没收到，旧副本仍是当前账。普通提醒失败不影响收锁和账。
                        if moved and not (events / file.name).exists():
                            for active, old in moved.items(): old.rename(active)
                            deferred = True
                        failed[file] = file.read_bytes()
            # 先归档解锁前的旧副本，再保留这次收到的锁。断联期间可能已经再次触线。
            for flag in ("halt", "continuity"):
                if (src / flag).exists() and not (peer / flag).exists():
                    replace_file(peer / flag, (src / flag).read_text())
            try:
                if not deferred: mirror(src, peer)
            finally:  # 净值账没收成，成交也照收。净值和锁都落了盘才碰成交
                collect(src / "risk", root / "策略库/真钱", wake)
    except Clash:  # 锁着的时候 watch 不看净值账，丞相却可能丢了锁又在开仓，当时就报
        add("异常", "全停异机快照未确认", time.strftime("mirror-%F"), root=root, wake=wake)
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError):
        pass  # 断一两分钟是常事，旧副本留着，下一分钟再收。一直收不成，watch 看净值和成交 15 分钟没动
    finally: ingest(events, failed, root=root, wake=wake)


def newest(files):
    # 扫到一半文件可能刚被换掉，没了的不算。一份都没有是 0，当停了很久。
    times = [0]
    for file in files:
        try: times.append(file.stat().st_mtime)
        except FileNotFoundError: continue
    return max(times)


def still(text, minutes, files):
    return [f"{text} {minutes} 分钟没动"] if time.time() - newest(files) > 60 * minutes else []


def undone(online):
    # 写和审分开看，防一边还在动，盖住另一边停了。后台大将军的会话也不算。
    def stalled(works, *other):
        names = "领写.json", "prompt.txt", "session.jsonl", "result.json", "check.txt"
        return still("派出去没交的活", 120, [*other, *(work / f for work in works for f in names)])
    writers = [p.parent for p in online.glob("*/领写.json")]
    if any(not (work / "result.json").exists() for work in writers):
        if alarm := stalled(writers): return alarm

    quota = online / "额度.json"
    limit = json.loads(quota.read_text()) if quota.exists() else {}
    if limit.get("status") == "rejected" and time.time() < limit.get("resetsAt", 0) + 7200:
        return []  # Claude 用尽只放过审查，恢复后两小时还没动才算停
    # 审查不写领取记录，看它自己克隆的 repo，审完不论成败都删。
    # 断电会留下 repo。这个头提交已有结论的不算；没有结论又不用审的，大将军删掉那个目录就不再报。
    reviews, ledger = [], online / "审查.csv"
    judged = ledger.read_text() if ledger.exists() else ""
    for clone in online.glob("*/repo"):
        order = clone.with_name("prompt.txt")
        head = re.search("审 PR #.*?头提交 ([0-9a-f]{40})", order.read_text()) if order.exists() else None
        if head and f",{head[1]}," not in judged: reviews.append(clone.parent)
    return stalled(reviews, ledger, quota) if reviews else []


def unsent(picks, book):
    # 每类只看最近一次的吃单，挂单不送。送过独立检验的，和台账「开发」写着停的，不叫。
    last = {line.split()[2]: line for line in (picks.read_text().splitlines() if picks.exists() else ()) if " 吃单 " in line}
    book = json.loads(book.read_text())
    over = {kind(key) for key in book["独验登记"]} | {key for key, row in book["开发"].items() if isinstance(row, dict) and row["结论"] == "停"}
    return [f"{pool} 能送，本机台账未见独验，先查在途和已揭样本" for pool, line in last.items() if line.startswith("能送 ") and pool not in over]


def latest(host):
    # 自己取一次 main，派工停了也看得出差。放在单独的 refs/watch/main，不碰派工正在用的 origin/main 和 FETCH_HEAD。取不到就拿上次取到的比。
    try:
        subprocess.run(["git", "fetch", "-q", "--no-tags", "--no-write-fetch-head", "--refmap=", "origin", "+refs/heads/main:refs/watch/main"], cwd=host, timeout=8,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=os.environ | {"GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.SubprocessError):
        pass


def behind(name, host, places, *live):
    # main 上这几处头一份没换上的提交满 3 小时，跑着的还不一样。live 是丞相在跑的提交，不给就比 host 目录里的文件。比内容，改了又改回去的不算。
    def git(*args):
        return subprocess.run(["git", *args, "--", *places], cwd=host, timeout=5, capture_output=True, text=True, env=os.environ | {"GIT_OPTIONAL_LOCKS": "0"})
    same = git("diff", "--quiet", *live, "refs/watch/main").returncode
    if same not in (0, 1): raise ValueError
    if not same: return []
    times = git("log", "--reverse", "--first-parent", "--format=%ct", f"{live[0] if live else 'HEAD'}..refs/watch/main")
    times.check_returncode()
    first = times.stdout.splitlines()
    return [f"{name} 满 3 小时还不一样"] if first and time.time() - int(first[0]) >= 10800 else []


def watch(root, state=STATE):
    """后台停了自己报警。launchd 只管进程在不在，不知道数据还写不写。同一样一天只叫醒一次，好了就从首行去掉。不等写锁。"""
    cash, bad = root / "策略库/真钱", []
    reports = sorted((cash / "risk").glob("replay-*.json"))
    def yushi(name):
        if not json.loads((state / "host.json").read_text()).get("御史"): return []
        usage, mark = state / "online/额度-御史.txt", state / "online/停派-御史"
        stale = still(name, 120, [usage])
        if stale and mark.exists() and usage.exists():
            pause = json.loads(mark.read_text())
            # 报表确认的计划停派，留一次空闲轮询和读数时间。复读或写入失败仍唤醒。
            if (pause["refused"] is False and pause.get("reported") == pause["until"] and time.time() < pause["until"] + 300 + 40
                    and "停派，到时复读" in usage.read_text()): return []
        return stale
    checks = {
        # 锁着的时候守护本来就不写净值账，不是停了。
        "丞相净值": lambda name: still(name, 15, [state / "halt-backup-v5/journal.ndjson"]),
        "真钱成交": lambda name: still(name, 15, [cash / "trades.json"]),
        "对答案": lambda name: still(name, 1560, (cash / "risk").glob("replay-*.json")),  # 一天一份，多给两小时
        "分不清": lambda _: [f"对答案有 {n} 笔分不清" for x in reports[-1:] if (n := len(re.findall('"diff":"未知(?!：换版前)', x.read_text())))],
        "派工": lambda _: undone(state / "online"),
        "出题": lambda name: still(name, 120, done) if (done := [x for deep in ("", "*/") for x in (root / "策略库").glob(f"screen*/{deep}每边*/考过.txt")] or list((root / "策略库/screen").glob("挑.txt"))) else [],  # 切换后第一份回执出来前沿用挑选记录
        "新料": lambda _: unsent(root / "策略库/screen/挑.txt", root / "ops/research/登记.json"),
        "御史": yushi,
        "反例": lambda _: ["御史有反例等重放"] if any((root / "策略库/御史/活").glob("*.json")) else [],
        "现场和 main": lambda name: latest(state / "host") or behind(name, state / "host", FOUR, json.loads((cash / "risk/deploy.json").read_text())["commit"]),
        "本机和 main": lambda name: behind(name, state / "host", ["ops"]),
    }
    for name, check in checks.items():
        try: said = check(name)
        except Exception as exc: said = [f"{name}停没停查不了 {type(exc).__name__}"]  # 一样查不了，别的照查，也不能当没事
        for text in said:
            key = text.replace("本机台账未见独验，先查在途和已揭样本", "独验还没登记")  # 沿用旧事件名，当天改字不重复唤醒
            add("异常", text, f"watch {key} {reports[-1].stem if name == '分不清' and reports else time.strftime('%F')}", root=root, wake=state / "wake")
        bad += said
    current(root, MINE, bad)


def trim(state, most=1 << 20):
    # launchd 对错误日志只往后写，不管多大。超过 1 MB 只留后一半。它是追加着写的，截短了照样接着写。
    for log in state.glob("launchd-*.err"):
        if log.stat().st_size > most:
            tail = log.read_bytes()[-most // 2:]
            with log.open("r+b") as file:
                file.write(tail)
                file.truncate()


def main(state=STATE, limit=20):
    signal.alarm(limit + 45)
    # 先收真钱账，收没收成都接着看停没停。看板锁被人占着，满 limit 秒系统就结束本进程，下一分钟再看，不拖住下一次备份。
    try: backup(state)
    finally:
        signal.alarm(limit)
        watch(Path(json.loads((state / "host.json").read_text())["root"]), state)
        signal.alarm(0)
        trim(state)


if __name__ == "__main__":
    main()
