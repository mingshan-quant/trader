"""原生缺口：launchd 不校验异机净值连续性，也不认交易编号。独立的 launchd 异机备份。收到过锁就保留，旧快照和半截传输不覆盖现有副本。丞相送来解锁事件，旧账旧锁才改名留底、重新收。"""
import hashlib, json, os, re, signal, subprocess, tempfile, time
from contextlib import suppress
from ops.risk.nav import F, snapshot
from pathlib import Path
from types import SimpleNamespace
from ops.board import STATE, TITLES, add, current, ingest, kind, replace_file

# watch 写的几种提醒。好了以后按这个从看板首行去掉，写法变了这里也要变。
MINE = re.compile(r".+ \d+ 分钟没动|.+停没停查不了 \w+|\S+ 能送，独验还没登记|\S+和 main 满 3 小时还不一样")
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


def unlocked(file, raw=None):
    # True 是解除，False 是其他整件，None 是坏件。
    if raw is None: raw = file.read_bytes()
    with suppress(KeyError, ValueError, TypeError, OverflowError, OSError, RecursionError):
        event = json.loads(raw.decode())
        if event["id"] != file.stem: raise ValueError
        name = event["kind"]
        if name == "hold": return False
        if name in TITLES and type(event["ts"]) in (int, float):
            time.localtime(event["ts"])
            return name == "unlock"


def received(file):
    # 旧版已经占过正本名，损坏前可能已处理过解除。新传来的半截件只进 .bad，补齐后照收。
    release, used = unlocked(file), file.with_suffix(".used")
    if release is not False and not used.exists(): replace_file(used, "")
    if release is not None: return True
    file.replace(file.with_suffix(".bad"))
    return False


def archive(peer, used):
    # 同一解除只归档一次。即使当时没有旧账，也要留下与提醒正本分开的回执。
    old = [(peer/f, peer/f"{f}.{used.stem}") for f in ("journal.ndjson", ".tip", "halt", "continuity") if (peer/f).exists()]
    # 归档中断后仍会收新锁和新账。重试只认初次那一代，不能把后来收的也归掉。
    pending = peer / f".unlock-{used.stem}"
    generation = {path.name: path.stat().st_ino for path, _ in old}
    if pending.exists():
        first = json.loads(pending.read_bytes())
        old = [(p, dst) for p, dst in old if first.get(p.name) == generation[p.name]]
    try:
        if any(dst.exists() for _, dst in old): raise FileExistsError
        try:
            for path, dst in old: path.rename(dst)
        except OSError:
            # 改名中断先还原，否则 mirror 会在原位另收一份，下一轮就接不上。
            for path, dst in reversed(old):
                if not path.exists(): dst.rename(path)
            raise
        replace_file(used, "")
    except OSError:
        if not pending.exists(): replace_file(pending, json.dumps(generation))
        raise
    pending.unlink(missing_ok=True)


class Clash(ValueError):
    """账传全了，却和手上那份接不上：锁没了、峰值低了、序号倒退。和断线、传一半不是一回事。"""


def forward(old, new, tip):
    a, b = old["nav"], new["nav"]
    if (new["sequence"] <= old["sequence"] or a["locked"] and not b["locked"]
            or F(b["peak"]) < F(a["peak"]) or b["at"] < a["at"]
            or a["ledger"] != b["ledger"][:len(a["ledger"])]):
        raise Clash(tip)


def mirror(src, peer):
    dst = peer / "journal.ndjson"
    raw, new, tip, _ = snapshot(src / dst.name)
    expected = (src / ".tip").read_text()
    if expected != tip:
        # 两个文件分开传，可能正好跨一次更新。复读要成对，只认指纹追上同一份账或账追上下一份指纹。
        first, digest = new, tip
        raw, new, tip, prev = snapshot(src / "next")
        if tip != (src / "next.tip").read_text():
            raise ValueError
        if tip == expected and prev == digest and new["sequence"] == first["sequence"] + 1:
            forward(first, new, tip)
        elif tip != digest or prev != expected:
            raise ValueError
    if dst.exists():
        text, old, _, _ = snapshot(dst)
        if raw == text:
            if not (peer / ".tip").exists() or (peer / ".tip").read_text() != tip:
                replace_file(peer / ".tip", tip)
            if any((peer / lock).exists() for lock in ("halt", "continuity")): os.utime(dst, (time.time(),) * 2)  # 锁着时守护不写新账，又收到同一份就算还在
            return
        forward(old, new, tip)
    replace_file(dst, raw)
    replace_file(peer / ".tip", tip)


def collect(src, cash, wake):
    # 成交原样存进 策略库/真钱/，换版和对账记录存它下面的 risk/，缺了不算错，停久了 watch 会报。
    trades = cash / "trades.json"
    for file in src.glob("*.json"):
        dest = trades if file.name == trades.name else cash / "risk" / file.name
        try:
            text, old = file.read_text(), json.loads(dest.read_text()) if dest.exists() else None
            new = json.loads(text)  # 半截的读不成，旧的留着
            if dest == trades:
                known, now = ({t["trade_id"]: t.get("is_open") for t in rows or ()} for rows in (old, new))
                # 已平的少了，或变回没平，就是丞相换了库或回滚，不拿它盖掉真钱记录。大将军核过，把旧的改名，下一分钟重收。没成交就撤的单，原生会删，不算少。
                if any(not known[i] and now.get(i, True) for i in known):
                    continue
                # 平仓也叫：量成本那类标签，上一笔入了账才开下一笔，没人叫就停在那里。平仓时刻是原生写的，新冒出来一个算一次。
                closed = [{(t["trade_id"], t["close_timestamp"]) for t in rows or () if t.get("close_timestamp")} for rows in (old, new)]
                if now.keys() - known.keys() or closed[1] - closed[0]:
                    wake.touch()  # 先叫醒再存，中间断了，下一分钟再叫
            if new != old:
                dest.parent.mkdir(parents=True, exist_ok=True)
                replace_file(dest, text)
            os.utime(dest, (file.stat().st_mtime,) * 2)  # 记丞相导出的时刻，导出停了也看得出
        except (OSError, KeyError, TypeError, ValueError):
            continue


def backup(state=STATE):
    root = Path(json.loads((state / "host.json").read_text())["root"])
    peer, wake = state / "halt-backup-v5", state / "wake"
    events = peer / "events"
    events.mkdir(mode=0o700, parents=True, exist_ok=True)
    alerts = {}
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
                try:
                    dest = events / file.name
                    if dest.exists() and received(dest): continue
                    raw = file.read_bytes()
                    release = unlocked(file, raw)
                    if release and not (used := dest.with_suffix(".used")).exists(): archive(peer, used)
                    if release is None: replace_file(dest.with_suffix(".bad"), raw)
                    else:
                        try: replace_file(dest, raw)
                        except OSError:
                            event = json.loads(raw)
                            if event["kind"] != "hold":
                                alerts["risk-" + file.stem] = time.strftime("%m-%d %H:%M ", time.localtime(event["ts"])) + TITLES[event["kind"]]
                except OSError: alerts["invalid-" + file.stem] = "全停提醒待核"
            # 先归档解锁前的旧副本，再保留这次收到的锁。断联期间可能已经再次触线。
            for flag in ("halt", "continuity"):
                try:
                    if (src / flag).exists() and not (peer / flag).exists():
                        replace_file(peer / flag, (src / flag).read_bytes())
                except OSError:
                    alerts[time.strftime(flag + "-%F")] = ("全停" if flag == "halt" else "断档") + "锁备份未确认"
            try:
                mirror(src, peer)
            except Clash as exc:
                # 留下当天首次冲突时收到的指纹，等锁被终止、下轮账又接上也能补报。
                clash = events / time.strftime("mirror-%F.clash")
                try:
                    if not clash.exists(): replace_file(clash, str(exc))
                except OSError: alerts[clash.stem] = "全停异机快照未确认"
            finally:  # 净值账没收成，成交也照收。净值和锁都落了盘才碰成交
                collect(src / "risk", root / "策略库/真钱", wake)
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
        pass  # 断一两分钟是常事，旧副本留着，下一分钟再收。一直收不成，watch 看净值和成交 15 分钟没动
    finally:
        # 旧件只查一次首页和归档，新报仍由看板在锁内复核。
        marked = set()
        for page in (root/"明山看板.md", *(root/"明山看板归档").glob("*.md")):
            try: marked.update(re.findall(r"<!-- ([0-9a-f]{64}) -->", page.read_text()))
            except FileNotFoundError: continue
        def unseen(key):
            return hashlib.sha256(key.encode()).hexdigest() not in marked
        unread = []
        for file in events.glob("*.json"):
            try:
                if unseen("risk-" + file.stem) and received(file): unread.append(file)
            except OSError: alerts["invalid-" + file.stem] = "全停提醒待核"
        # 正本写不进时，先把原键和提醒存到 events 之外。等看板锁超时，下一轮仍能补报。
        pending = state / "backup-alerts.json"
        saved = False
        with suppress(OSError):
            if pending.exists(): alerts.update(json.loads(pending.read_bytes()))
            if alerts:
                replace_file(pending, json.dumps(alerts))
                saved = True
        for mask, prefix, title in (("mirror-*.clash", "", "全停异机快照未确认"), ("*.bad", "invalid-", "全停提醒待核")):
            alerts.update((prefix + file.stem, title) for file in events.glob(mask))
        for key, title in alerts.items():
            if unseen(key): add("异常", title, key, root=root, wake=wake)
        if saved:
            with suppress(OSError): pending.unlink()
        ingest(SimpleNamespace(glob=lambda _: unread), root=root, wake=wake)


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
    if any(not (work / "result.json").exists() and not (work / "已接管.json").exists() for work in writers):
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
    return [f"{pool} 能送，独验还没登记" for pool, line in last.items() if line.startswith("能送 ") and pool not in over]


def latest(host):
    # 自己取一次 main，派工停了也看得出差。放在单独的 refs/watch/main，不碰派工正在用的 origin/main 和 FETCH_HEAD。取不到就拿上次取到的比。
    try:
        subprocess.run(["git", "fetch", "-q", "--no-tags", "--no-write-fetch-head", "--refmap=", "origin", "+refs/heads/main:refs/watch/main"], cwd=host, timeout=8,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=os.environ | {"GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.SubprocessError):
        pass


def behind(name, host, places, *live):
    # main 上这几处最近一次提交满 3 小时，跑着的还不一样。live 是丞相在跑的提交，不给就比 host 目录里的文件。比内容，改了又改回去的不算。
    def git(*args):
        return subprocess.run(["git", *args, "--", *places], cwd=host, timeout=5, capture_output=True, text=True, env=os.environ | {"GIT_OPTIONAL_LOCKS": "0"})
    same = git("diff", "--quiet", *live, "refs/watch/main").returncode
    if same not in (0, 1): raise ValueError
    return [f"{name} 满 3 小时还不一样"] if same and time.time() - int(git("log", "-1", "--first-parent", "--format=%ct", "refs/watch/main").stdout) >= 10800 else []


def watch(root, state=STATE):
    """后台停了自己报警。launchd 只管进程在不在，不知道数据还写不写。同一样一天只叫醒一次，好了就从首行去掉。不等写锁。"""
    data, cash, bad = root.parent / "明山数据", root / "策略库/真钱", []
    checks = {
        "binance 强平录制": lambda name: still(name, 3, (data / "binance").glob("*.csv")),
        "bybit 强平录制": lambda name: still(name, 3, (data / "bybit").glob("*.csv")),
        "okx 强平录制": lambda name: still(name, 3, (data / "okx").glob("*.csv")) if (data / "okx").exists() else [],  # 装上才有文件夹
        # 锁着的时候守护本来就不写净值账，不是停了。
        "丞相净值": lambda name: still(name, 15, [state / "halt-backup-v5/journal.ndjson"]),
        "真钱成交": lambda name: still(name, 15, [cash / "trades.json"]),
        "对答案": lambda name: still(name, 1560, (cash / "risk").glob("replay-*.json")),  # 一天一份，多给两小时
        "派工": lambda _: undone(state / "online"),
        "出题": lambda name: still(name, 1440, done) if (done := [x for deep in ("", "*/") for x in (root / "策略库").glob(f"screen*/{deep}每边*/跑满/*.npz")]) else [],  # 成绩在 考场/<类>/每边*/，以前的没有中间那层
        "新料": lambda _: unsent(root / "策略库/screen/挑.txt", root / "ops/research/登记.json"),
        # 这两样要连 GitHub，放最后，断网也不耽误上面的。
        "现场和 main": lambda name: latest(state / "host") or behind(name, state / "host", FOUR, json.loads((cash / "risk/deploy.json").read_text())["commit"]),
        "本机和 main": lambda name: behind(name, state / "host", ["ops"]),
    }
    for name, check in checks.items():
        try: said = check(name)
        except Exception as exc: said = [f"{name}停没停查不了 {type(exc).__name__}"]  # 一样查不了，别的照查，也不能当没事
        for text in said:
            add("异常", text, f"watch {text} {time.strftime('%F')}", root=root, wake=state / "wake")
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
    # 取件最多 45 秒，收完再写板。等锁到时由下一轮补报，巡检单独计时。
    try: backup(state)
    finally:
        signal.alarm(limit)
        watch(Path(json.loads((state / "host.json").read_text())["root"]), state)
        signal.alarm(0)
        trim(state)


if __name__ == "__main__":
    main()
