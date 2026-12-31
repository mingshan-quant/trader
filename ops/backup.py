"""原生缺口：launchd 不校验异机净值连续性，也不认交易编号。旧快照和半截传输不覆盖现有副本。先存解除事件、旧账和锁，再换账，最后交接锁。"""
import json, os, re, signal, sqlite3, subprocess, tempfile, time
from collections import Counter
from contextlib import closing
from datetime import datetime
from hashlib import sha256
from itertools import islice
from ops.risk.nav import F, snapshot
from pathlib import Path
from ops.board import STATE, TITLES, active_jobs, research_progress, yushi_wait, add, current, entered, ingest, kind, replace_file, review_high

# watch 写的几种提醒。好了以后按这个从看板首行去掉，写法变了这里也要变。
MINE = re.compile(r".+ \d+ 分钟没动|御史有反例等重放|对答案有 \d+ 笔分不清|.+停没停查不了 \w+|\S+ 能送，(?:独验还没登记|本机台账未见独验，先查在途和已揭样本)|\S+和 main 满 3 小时还不一样")
# 和 deploy.sh 的 FOUR 是同一份。
FOUR = ("user_data/strategies", "user_data/config-production.public.json", "ops/compose.yaml", "ops/risk")
SOURCES = (*FOUR, "user_data/DeepBid.py", "user_data/deepbid_live.py", "user_data/deepbid_feed.py", "user_data/deepbid_review.py", "user_data/deepbid_budget.py", "user_data/deepbid_sent.py", "user_data/deepbid_exclude.json", "user_data/native_bid_bot.py", "ops/research/流水.py")
NATIVE = (SOURCES[-2], "user_data/strategies/NativeBid.py")
FLAGS = ("halt", "continuity")

# 锁、提醒和净值账先收，成交、换版和对账记录排最后，断在后面不耽误前面。都带减号，缺哪份都不影响别的。后三样进 risk/，免得当成提醒。
WANT = b"""-get risk/halt
-get risk/continuity
-get risk/events/*.json
-get risk/journal.ndjson
-get risk/.tip .tip
-get risk/.line .line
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


def forward(old, new, *, full=False, restart=False):
    a, b = old["nav"], new["nav"]
    if (new["sequence"] <= old["sequence"] or b["at"] < a["at"]
            or not full and a["locked"] and (restart or not b["locked"])
            or not (full or restart) and F(b["peak"]) < F(a["peak"])
            or not restart and a["ledger"] != b["ledger"][:len(a["ledger"])]):
        raise Clash


def attachment(src, peer):
    # 断档时守护还在判线。同一本账下每拍的序号相同，只看交易所时间，不拿它续主账或报季末。
    path = peer / ".line"
    raw, row, _, parent = snapshot(src / ".line")
    if path.exists():
        text, old, tip, previous = snapshot(path)
        a, b = old["nav"], row["nav"]
        if raw == text or (b["at"], b.get("ms", 0)) < (a["at"], a.get("ms", 0)): return
        if parent == previous:
            if F(b["peak"]) < F(a["peak"]) or a["locked"] and not b["locked"]: return
        else:
            preserve(peer / f".line.{tip}", text.encode())
    replace_file(path, raw)


def preserve(path, data):
    # 中途重启只能补齐同一代的原件。
    if not path.exists(): replace_file(path, data)
    elif path.read_bytes() != data: raise Clash


def linked_lock(peer, uid, raw):
    # 盘满时守护给 .tip 加硬链接。异机只剩内容，须和同代账算出的摘要、实存指纹三方一致。
    # 已换账而交接未完时，用已留底的原件核对，不拿活动的新指纹认旧锁。
    book, tip = peer / f"journal.ndjson.{uid}", peer / f".tip.{uid}"
    if not book.exists(): book = peer / "journal.ndjson"
    if not tip.exists(): tip = peer / ".tip"
    if not book.exists() or not tip.exists() or tip.read_bytes() != raw: raise Clash
    text, state, digest, _ = snapshot(book)
    if digest.encode() != raw: raise Clash
    return json.loads(text).get("ts", state["nav"]["at"])


def release(src, peer, fresh):
    # 解锁先写新账，后发事件，最后删锁。只配对旧锁之后、新锁之前、类别相符的那一条。
    # 旧版可能只给部分原件改了名字，事件还没存下来。这时先不把新账放到空出来的位置。
    empty = not (peer / "journal.ndjson").exists()
    events = peer / "events"
    if empty and any(not (events / (p.suffix[1:] + ".json")).exists() for p in peer.glob("journal.ndjson.*")):
        raise Clash
    if not empty and not any((peer / k).exists() for k in FLAGS): return None
    found = None
    for file in events.glob("*.json"):
        if not unlocked(file): continue
        event = json.loads(file.read_bytes())
        uid, reason, at = file.stem, event.get("reason", ""), event.get("ts")
        if not reason and uid in fresh:
            # 旧格式不授权换锁、降峰，只在收到完全相同的锁时留底。
            marks = {k:(peer / k).read_bytes() for k in FLAGS if (peer / k).exists()}
            if marks and all((src / k).exists() and (src / k).read_bytes() == v for k,v in marks.items()):
                return event, marks
            continue
        if type(at) is not int or not isinstance(reason, str): continue
        full = reason.startswith("全停已解除，")
        if not (full or reason.startswith("断档已解除，")) or not reason.partition("，")[2].startswith(("接着原账算。", "旧账接不上，重新起算。")): continue
        marks = {}
        for key in FLAGS if full else ("continuity",):
            active, archive, remote = peer / key, peer / f"{key}.{uid}", src / key
            if not active.exists() and not (empty and archive.exists()): continue
            raw = (archive if empty and archive.exists() else active).read_bytes()
            # 旧版已经挪走原锁，空位里可能先收到了新锁。只许交接到这把新锁。
            if empty and active.exists() and active.read_bytes() != raw:
                if not remote.exists() or remote.read_bytes() != active.read_bytes(): raise Clash
            try:
                if re.fullmatch(rb"[0-9a-f]{64}", raw):
                    # 只有丞相已发来对应解除回执、旧锁也已撤下，才交接本地副本。
                    if remote.exists() and remote.read_bytes() == raw: break
                    if linked_lock(peer, uid, raw) >= at: break
                    old_id = None
                else:
                    old = json.loads(raw)
                    if old["kind"] != key or not old["id"]: break
                    # 续办时可能已经收到了下一代的另一把锁。它仍在原机，不归入旧档。
                    if old["ts"] > at and remote.exists() and remote.read_bytes() == raw: continue
                    if old["ts"] >= at: break
                    old_id = old["id"]
                if remote.exists():
                    now = json.loads(remote.read_bytes())
                    if now["kind"] != key or not now["id"] or now["id"] == old_id or now["ts"] <= at: break
            except (TypeError, ValueError, KeyError): break
            marks[key] = raw
        else:
            if ("halt" if full else "continuity") not in marks: continue
            if found:
                # 两次断档都在两趟取件之间。最早的回执归手上那把锁，另一条只留底。
                # 同秒、不同锁或全停类别不明，不能拿一条替另一条。
                earlier, held = found
                if (at == earlier["ts"] or marks != held or full
                        or not earlier["reason"].startswith("断档已解除，")): raise Clash
                if earlier["ts"] < at: continue
            found = event, marks
    return found


def advance(prior, current, reason=""):
    raw, state, _, prev = current
    _, old, digest, _ = prior
    restart = "旧账接不上，重新起算。" in reason
    forward(old, state, full=reason.startswith("全停已解除，"), restart=restart)
    # 早期无 ts 也无前指纹的账只能比内容。原生相邻两笔必须相接。
    if state["sequence"] == old["sequence"] + 1 and (prev is not None or reason or "ts" in json.loads(raw)):
        if prev != ("" if restart else digest): raise Clash


def install(src, peer, incoming, fresh, crossed):
    dst, saved = peer / "journal.ndjson", peer / ".tip"
    raw, new, tip, prev = incoming
    staged = peer / ".tip.next"
    event, marks = release(src, peer, fresh) or ({}, {})
    uid, reason = event.get("id"), event.get("reason", "")
    archive = peer / f"journal.ndjson.{uid}"
    active = snapshot(dst) if dst.exists() else None
    # 异机每分钟收一次，可能跨过好几笔。只补已核过的这一代，写账前断电留下的下一代指纹不能拿来接旧账。
    if active and staged.exists() and staged.read_text() == active[2]:
        if not saved.exists() or saved.read_text() != active[2]: replace_file(saved, active[2])
        staged.unlink()
    prior = snapshot(archive) if uid and archive.exists() else active
    if not active or active[0] != raw:
        # 断档期间只写 .line，不写主账。取锁、回执、账不在同一拍，新账晚于还在的锁就留住原账，下一分钟重取。
        gap = src / "continuity"
        if gap.exists() and not re.fullmatch(rb"[0-9a-f]{64}", mark := gap.read_bytes()):
            if json.loads(raw).get("ts", new["nav"]["at"]) > json.loads(mark)["ts"]: raise ValueError
        for key in FLAGS:
            if not (peer / key).exists() or key in marks and reason: continue
            mark = (peer / key).read_bytes()
            if not (src / key).exists() or (src / key).read_bytes() != mark: raise Clash
            # 先取锁后取账时可能正跨解除。换走旧账就无法再核硬链接锁，等下一次收齐。
            if re.fullmatch(rb"[0-9a-f]{64}", mark) and mark != tip.encode(): raise Clash
    if prior:
        text, old, digest, parent = prior
        local = saved.read_text() if saved.exists() else None
        if not active and uid and (peer / f".tip.{uid}").exists(): local = (peer / f".tip.{uid}").read_text()
        # 上次若已换了账，解除只对那次有效，再下一笔必须接活动账。
        first = active if active and active != prior else crossed or incoming
        if first != prior:
            if reason and event["ts"] <= json.loads(text).get("ts", old["nav"]["at"]): raise Clash
            advance(prior, first, reason)
        elif reason: raise Clash
        if first != incoming:
            if crossed and first != crossed: advance(first, crossed)
            advance(crossed or first, incoming)
        if local not in (None, digest, parent, active and active[2], active and active[3]): raise Clash
        if uid:
            preserve(archive, text.encode())
            preserve(peer / f".tip.{uid}", digest.encode())
        # 先追平上一拍指纹。连续两次换账后写指纹失败，也只允许落后一笔。
        if active and active != incoming and local != active[2]: replace_file(saved, active[2])
    if uid and new["nav"]["locked"] and not (src / "halt").exists(): raise Clash
    for key, data in marks.items(): preserve(peer / f"{key}.{uid}", data)
    if incoming != active:
        # 跨代时旧指纹与新账的前指纹并不相邻。先落下收齐的指纹，断在两次改名之间也有同代副本。
        if not active or prev != active[2]: replace_file(staged, tip)
        replace_file(dst, raw)
    if not saved.exists() or saved.read_text() != tip: replace_file(saved, tip)
    staged.unlink(missing_ok=True)
    # 新账和指纹写成后才动旧锁。已再次触线的，直接原子换入新锁。
    for key in reversed(marks):
        if (src / key).exists(): replace_file(peer / key, (src / key).read_bytes())
        else: (peer / key).unlink(missing_ok=True)
    if incoming == active and any((peer / k).exists() for k in FLAGS):
        os.utime(dst, (time.time(),) * 2)  # 锁着时守护不写新账，又收到同一份就算还在
    return incoming != active


def mirror(src, peer, fresh=()):
    dst = peer / "journal.ndjson"
    raw, new, tip, prev = snapshot(src / dst.name)
    verified, crossed = [], None
    expected = (src / ".tip").read_text()
    if expected != tip:
        # 两个文件分开传，可能正好跨一次更新。复读要成对，只认指纹追上同一份账或账追上下一份指纹。
        first = raw, new, tip, prev
        digest = tip
        raw, new, tip, prev = snapshot(src / "next")
        if tip != (src / "next.tip").read_text():
            raise ValueError
        if tip == expected and prev == digest and new["sequence"] == first[1]["sequence"] + 1:
            forward(first[1], new)
            crossed = first
            verified.append(first[1]["nav"])
        elif tip != digest or prev != expected:
            raise ValueError
    if not install(src, peer, (raw, new, tip, prev), fresh, crossed): return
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
                if review := review_high(nav):
                    close["recheck"] = dict(high=review["high"], offset=len(nav["ledger"]))
                replace_file(path, json.dumps(close))
        except (OSError, KeyError, TypeError, ValueError, OverflowError): pass


def fills(trade):
    # 一笔仓可有多次加减仓。已成交部分不能凭相同的交易号抹掉，未成撤单可以消失。
    return {(o["order_id"], o["ft_order_side"]):o["filled"] for o in trade.get("orders") or ()
            if o.get("order_id") is not None and o.get("filled")}


def lost(old, new):
    if (not new or old.get("pair") != new.get("pair") or not old.get("is_open") and new.get("is_open")
            or old.get("close_timestamp") and not new.get("close_timestamp")): return True
    now = fills(new)
    return any(now.get(key, 0) < qty for key, qty in fills(old).items())


def unknown(rows):
    # 重跑可能换顺序、同样的笔数换了一笔，或只补出普通行。
    return sorted(json.dumps(row, sort_keys=True) for row in rows if isinstance(row, dict)
                  and re.match("未知(?!：换版前)", row.get("diff", "")))


def collect(src, cash, wake):
    # 成交原样存进 策略库/真钱/，换版和对账记录存它下面的 risk/，缺了不算错，停久了 watch 会报。
    trades = cash / "trades.json"
    for file in sorted(src.glob("*.json"), reverse=True):  # 先存最新的有效回放，旧日补档才知道是否要单独叫醒
        dest = trades if file.name == trades.name else cash / "risk" / file.name
        try:
            text, old = file.read_text(), json.loads(dest.read_text()) if dest.exists() else None
            new = json.loads(text)  # 半截的读不成，旧的留着
            if dest == trades:
                if not isinstance(new, list): continue
                known, now = ({t["trade_id"]: t for t in rows or () if entered(t) is not None} for rows in (old, new))
                # 已平的少了，或变回没平，就是丞相换了库或回滚，不拿它盖掉真钱记录。大将军核过，把旧的改名，下一分钟重收。没成交就撤的单，原生会删，不算少。
                if any(lost(t, now.get(i)) for i, t in known.items()): continue
                # 头一次有成交的算新开，挂着没成交的不叫；同一编号先挂后成，成了那次才叫。平仓也叫，时刻是原生写的，新冒出来一个算一次。
                if now.keys() - known.keys() or any(t.get("close_timestamp") and not known[i].get("close_timestamp") for i, t in now.items()):
                    wake.touch()  # 先叫醒再存，中间断了，下一分钟再叫
            if new != old:
                if (file.match("replay-*.json") and any(x > dest for x in dest.parent.glob("replay-*.json"))
                        and Counter(unknown(new)) - Counter(unknown(old or []))): wake.touch()
                dest.parent.mkdir(parents=True, exist_ok=True)
                replace_file(dest, text)
            os.utime(dest, (file.stat().st_mtime,) * 2)  # 记丞相导出的时刻，导出停了也看得出
        except (OSError, KeyError, TypeError, ValueError):
            continue


def addendum(file, saved):
    # 对账重跑会沿用提醒编号并追加不符记录。既不能把这次漏掉，也不能让迟到的旧件冲掉新增记录。
    try:
        old, new = (json.loads(p.read_bytes()) for p in (saved, file))
        if not (old["id"] == new["id"] == file.stem and old["kind"] == new["kind"] and new["ts"] >= old["ts"]): return False
        if new["kind"] == "size": return True
        if new["kind"] != "replay" or not all(isinstance(item["rows"], list) for item in (old, new)): return False
        if old["rows"] != new["rows"][:len(old["rows"])]:
            # 远端清理过后重跑从空列表起笔。先另存旧原文，新件原样入档才可再清。
            if new["ts"] <= old["ts"]: return False
            raw = saved.read_bytes()
            preserve(saved.with_suffix("." + sha256(raw).hexdigest()), raw)
        return True
    except (ValueError, TypeError, KeyError): return False


# 清理时可能又出了同名的补报。只删两次对上摘要的那一份，第二次核对前先改名，
# 让后来写的仍在原处。摘要不符或中断则恢复，不覆盖已出现的新文件。
PRUNE = """restore() {
    if [ -n "$pending" ] && [ -f "$pending" ]; then mv -n "$pending" "$original"; fi
}
trap restore EXIT
prune() {
    original=$1
    pending=
    [ "$(sha256sum < "$1")" = "$2  -" ] || return 0
    [ ! -e "$1.$2.pending" ] || return 0
    pending=$1.$2.pending
    mv -n "$1" "$pending" || return 0
    if [ "$(sha256sum < "$pending")" = "$2  -" ]; then rm "$pending"; else restore; fi
    pending=
}
"""


def cleanup(src, events, risk):
    # 每分钟都取一遍，攒多了净值账会收不完。只清收全且本机原文相同的，解锁事件留给换版核锁。
    for folder, pattern, dest, days, prefix in ((src, "*.json", events, 1, "risk/events"), (src / "risk", "replay-*.json", risk, 3, "risk")):
        for file in sorted(folder.glob(pattern)):
            copy = dest / file.name
            try:
                if not re.fullmatch(r"[a-zA-Z0-9_-]+\.json", file.name) or time.time() - copy.stat().st_mtime <= days * 86400: continue
                raw = file.read_bytes()
                if copy.read_bytes() != raw: continue
                data = json.loads(raw)
                if dest == events:
                    if data["id"] != file.stem or data["kind"] not in TITLES or data["kind"] == "unlock" or type(data["ts"]) is not int: continue
                elif not isinstance(data, list): continue
                yield f"prune {prefix}/{file.name} {sha256(raw).hexdigest()}\n"
            except (OSError, ValueError, KeyError, TypeError): continue


def connection(state):
    return ["-F", str(state/"private/ssh/config"), "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
            "-oClearAllForwardings=yes", "-oForwardAgent=no", "chengxiang"]


def backup(state=STATE):
    root = Path(json.loads((state / "host.json").read_text())["root"])
    peer, wake = state / "halt-backup-v5", state / "wake"
    failed, fresh = {}, set()
    events = peer / "events"
    events.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(dir=state) as tmp:
            src = Path(tmp)
            (src / "risk").mkdir()
            # 2026-12-26 00:40 实测四次，取全一遍 22 到 36 秒，净值账 9 到 16 秒才到。加上 watch 的 20 秒会过一分钟，上一轮没完 launchd 不会并着起，只晚几秒。
            try:
                transfer = subprocess.run(["/usr/bin/sftp", "-q", "-b", "-", *connection(state)],
                                          cwd=tmp, timeout=45, capture_output=True, input=WANT)
                complete = transfer is not None and transfer.returncode == 0
            except subprocess.TimeoutExpired:
                complete = False  # 断线也收已核过的账，但不清远端
            for file in src.glob("*.json"):
                saved, raw = events / file.name, file.read_bytes()
                if not raw.rstrip().endswith(b"}"): continue
                try:
                    if saved.exists():
                        if saved.read_bytes() == raw or not addendum(file, saved): continue
                        wake.touch()  # 看板按原编号去重，同日新增的补报单独叫一次
                    replace_file(saved, raw)
                    fresh.add(file.stem)
                except OSError: failed[file] = raw
            try:
                mirror(src, peer, fresh)
            finally:  # 净值账没收成，锁、判线附档和成交也照收。
                for flag in FLAGS:
                    if (src / flag).exists() and not (peer / flag).exists():
                        replace_file(peer / flag, (src / flag).read_bytes())
                try: attachment(src, peer)
                except (OSError, KeyError, TypeError, ValueError, ArithmeticError): pass
                collect(src / "risk", cash := root / "策略库/真钱", wake)
            if complete and (batch := "".join(islice(cleanup(src, events, cash / "risk"), 10))):
                try:
                    subprocess.run(["/usr/bin/ssh", *connection(state), "sh -s"], cwd=tmp,
                                   timeout=15, capture_output=True, input=(PRUNE + batch).encode())
                except subprocess.TimeoutExpired: pass
    except Clash:  # 锁着的时候 watch 不看净值账，丞相却可能丢了锁又在开仓，当时就报
        add("异常", "全停异机快照未确认", time.strftime("mirror-%F"), root=root, wake=wake)
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError):
        pass  # 断一两分钟是常事，旧副本留着，下一分钟再收。一直收不成，watch 看净值和成交 15 分钟没动
    finally: ingest(events, failed, root=root, wake=wake)


# 在丞相的 Freqtrade 容器里跑，SQLite 自带的在线备份，正在写也抄得全，不在丞相落盘。
COPY = b"""import sqlite3, sys
new = sqlite3.connect(":memory:")
sqlite3.connect("file:/freqtrade/user_data/tradesv3.sqlite?mode=ro", uri=True).backup(new)
sys.stdout.buffer.write(new.serialize())
"""


def copies(folder):
    return sorted(folder.glob("[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].sqlite"))


def inventory(path, check=False, *, salvage=False):
    # 只读独立的在线副本，不读旁边的 WAL。SQLite 允许尾部有多余字节，另核总长。
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        if check:
            pages, size = (db.execute("pragma " + key).fetchone()[0] for key in ("page_count", "page_size"))
            if pages * size != path.stat().st_size or db.execute("pragma integrity_check").fetchall() != [("ok",)]:
                raise ValueError("交易库副本损坏")
        def scan(sql):
            try: yield from db.execute(sql)
            except sqlite3.DatabaseError:
                if check or not salvage: raise
        trades = {i:(pair, opened) for i, pair, opened in scan("select id, pair, is_open from trades")}
        orders = {(i, uid, side):filled or 0 for i, uid, side, filled in scan("select ft_trade_id, order_id, ft_order_side, filled from orders")}
        if check and any(i not in trades for i, _, _ in orders): raise ValueError("交易库委托没有对应交易")
        return trades, orders


def covers(copy, trades, orders):
    rows, amounts = copy
    return (all(i in rows and rows[i][0] == pair and rows[i][1] in (0, opened) for i, (pair, opened) in trades.items())
            and all(key in amounts and amounts[key] >= filled for key, filled in orders.items()))


def database(root, state):
    """交易库抄一份到 策略库/真钱/交易库/，日本时间一天一个文件，留最近 30 份。有新委托当场抄，没有就一小时一次。丞相盘坏了靠它认老仓，见 README「丞相坏了」。
    比手上的成交记录少了哪一笔，就是丞相换了库或坏了，不收。抄不成旧的留着，3 小时没新的 watch 报。"""
    cash = root / "策略库/真钱"
    folder, trades = cash / "交易库", json.loads((cash / "trades.json").read_text())
    # 成交可能晚报，半成的单还没有成交时刻。即使时间戳早于上次抄库，也逐单核对。
    expected = {t["trade_id"]:(t["pair"], t["is_open"]) for t in trades if entered(t) is not None}
    orders = {(t["trade_id"], o["order_id"], o["ft_order_side"]):o.get("filled") or 0 for t in trades for o in t.get("orders") or ()}
    order = max((o.get(k) or 0 for t in trades for o in t.get("orders") or () for k in ("order_timestamp", "order_filled_timestamp")), default=0) / 1000
    previous = []
    for i, path in enumerate(reversed(copies(folder))):
        # 副本在本机损坏时及时补抄。只要还能读出成交，换掉前仍要证明没丢。
        if i == 0 and path.stat().st_mtime > max(order, time.time() - 3600):
            try:
                recent = inventory(path, check=True)
                if covers(recent, expected, orders): return
                previous.append(recent)
                break
            except (sqlite3.DatabaseError, ValueError): pass
        try: previous.append(inventory(path))
        except sqlite3.DatabaseError:
            # 旧库一张表坏了，另一张仍能证明平仓或半成。保留可读的行，再向前找完整副本。
            try: previous.append(inventory(path, salvage=True))
            except sqlite3.DatabaseError: pass
            continue
        break
    done = subprocess.run(["/usr/bin/ssh", *connection(state), "sudo -n docker exec -i mingshan-freqtrade-1 python -B -"],
                          input=COPY, capture_output=True, timeout=40, check=True)
    folder.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=folder) as new:
        new.write(done.stdout)
        new.flush()
        copy = inventory(Path(new.name), check=True)
    if not covers(copy, expected, orders): raise ValueError("交易库副本不全")
    for rows, prior in previous:
        # 抄库可能比导出早看见成交。即使下一次导出和库一起回退，也不能抹掉这些成交。
        fills = {k:v for k,v in prior.items() if v > 0}
        active = {i for i, _, _ in fills}
        if not covers(copy, {i:v for i,v in rows.items() if not v[1] or i in active}, fills):
            raise ValueError("交易库成交回退")
    replace_file(folder / time.strftime("%F.sqlite", time.gmtime(time.time() + 32400)), done.stdout)
    for old in copies(folder)[:-30]: old.unlink()


def newest(files):
    # 扫到一半文件可能刚被换掉，没了的不算。一份都没有是 0，当停了很久。
    times = [0]
    for file in files:
        try: times.append(file.stat().st_mtime)
        except FileNotFoundError: continue
    return max(times)


def still(text, minutes, files):
    return [f"{text} {minutes} 分钟没动"] if time.time() - newest(files) > 60 * minutes else []


def screening(name, library, online=None):
    if research_progress(library, active_jobs(online) if online else ()): return []
    # 旧考场没有第一份回执以前沿用挑选记录。开发计分只认同一份输入首次开考的时间。
    old = [x for deep in ("", "*/") for x in library.glob(f"screen*/{deep}每边*/考过.txt")] or list((library/"screen").glob("挑.txt"))
    now, first = time.time(), {}
    for score in (*library.glob("*/开发得分.json"), *library.glob("*/*/开发得分.json")):
        try:
            result = json.loads(score.read_bytes())
            if result["类别"] != "开发，不占独立检验、不晋级" or not isinstance(result["逐笔"], list): continue
            if result["统计"]["计分四线"] not in ("通过", "停", "未判定"): continue
            digest, raw = result["输入摘要"], score.with_name("开发输入.json").read_bytes()
            if digest != sha256(raw).hexdigest() or not json.loads(raw): continue
            start = score.with_name("已启动").read_text().strip()
            if "日本时间" in result:
                stamp = result["日本时间"]
                if start != f"{stamp} {digest}": continue
            else:
                stamp = result["时间"]
                if json.loads(start) != {"时间": stamp, "输入摘要": digest}: continue
            moment = datetime.fromisoformat(stamp)
            if moment.tzinfo and (at := moment.timestamp()) <= now: first[digest] = min(first.get(digest, at), at)
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            continue  # 尚未写全的回执不续时，也不能盖过其他题
    return [f"{name} 120 分钟没动"] if (old or first) and now - max([newest(old), *first.values()]) > 7200 else []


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
    # 当前派工按 PR 和提交建克隆，会话另存。其他审查的回执、额度刷新不能替这份续时。
    active = {p.name: [p] for p in (online/"复审").glob("*") if re.fullmatch(r"\d+-[a-f0-9]{40}", p.name)
              and p.is_dir() and f",{p.name.split('-')[1]}," not in judged}
    if active:
        for order in online.glob("*/prompt.txt"):
            try:
                with order.open() as prompt: title = prompt.readline(200)
            except FileNotFoundError: continue
            match = re.search(r"审 PR #(\d+)，头提交 ([a-f0-9]{40})", title)
            if match and (key := f"{match[1]}-{match[2]}") in active: active[key].append(order.parent)
        for clone, *works in active.values():
            if alarm := stalled(works, clone): return alarm
    return stalled(reviews, ledger, quota) if reviews else []


def unsent(picks, book):
    # 每类只看最近一次的吃单，挂单不送。送过独立检验的，和台账「开发」有了别的结论的，不叫；没看清、等着重开的不算有。
    last = {line.split()[2]: line for line in (picks.read_text().splitlines() if picks.exists() else ()) if " 吃单 " in line}
    book = json.loads(book.read_text())
    over = {kind(key) for key in book["独验登记"]} | {key for key, row in book["开发"].items() if isinstance(row, dict) and row["结论"] != "能送" and not row.get("再开")}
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
    if places == SOURCES:
        seen = git("ls-tree", "-r", "--name-only", "refs/watch/main")
        seen.check_returncode()
        if set(NATIVE).isdisjoint(seen.stdout.splitlines()): places = SOURCES[:-1]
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
    report = ""
    def differences(_):
        nonlocal report
        if not reports: return []
        rows = unknown(json.loads(reports[-1].read_bytes() or b"[]"))
        report = reports[-1].stem + "-" + sha256(json.dumps(rows).encode()).hexdigest()
        return [f"对答案有 {len(rows)} 笔分不清"] if rows else []
    def yushi(name):
        if not json.loads((state / "host.json").read_text()).get("御史"): return []
        usage, mark = state / "online/额度-御史.txt", state / "online/停派-御史"
        stale = still(name, 120, [usage])
        if stale and mark.exists() and usage.exists():
            line = usage.read_text()
            until = yushi_wait(usage.parent, line)
            # 正常余额轮询留 300 秒和 40 秒读数时间，平台给的等待期一过即复查。
            if time.time() < until + (340 if "停派，到时复读" in line else 0): return []
        return stale
    checks = {
        # 锁着的时候守护本来就不写净值账，不是停了。
        "丞相净值": lambda name: still(name, 15, [state / "halt-backup-v5/journal.ndjson"]),
        "真钱成交": lambda name: still(name, 15, [cash / "trades.json"]),
        "交易库副本": lambda name: still(name, 180, copies(cash / "交易库")),
        "对答案": lambda name: still(name, 1560, (cash / "risk").glob("replay-*.json")),  # 一天一份，多给两小时
        "分不清": differences,
        "派工": lambda _: undone(state / "online"),
        "出题": lambda name: screening(name, root / "策略库", state / "online"),
        "新料": lambda _: unsent(root / "策略库/screen/挑.txt", root / "ops/research/登记.json"),
        "御史": yushi,
        "反例": lambda _: ["御史有反例等重放"] if any((root / "策略库/御史/活").glob("*.json")) else [],
        "现场和 main": lambda name: latest(state / "host") or behind(name, state / "host", SOURCES, json.loads((cash / "risk/deploy.json").read_text())["commit"]),
        "本机和 main": lambda name: behind(name, state / "host", ["ops"]),
    }
    for name, check in checks.items():
        try: said = check(name)
        except Exception as exc: said = [f"{name}停没停查不了 {type(exc).__name__}"]  # 一样查不了，别的照查，也不能当没事
        for text in said:
            key = text.replace("本机台账未见独验，先查在途和已揭样本", "独验还没登记")  # 沿用旧事件名，当天改字不重复唤醒
            add("异常", text, f"watch {key} {report if name == '分不清' and report else time.strftime('%F')}", root=root, wake=state / "wake")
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
        root = Path(json.loads((state / "host.json").read_text())["root"])
        signal.alarm(0)  # 抄库有自己的 SSH 超时，先存库再等看板锁。
        try: database(root, state)
        except (OSError, KeyError, TypeError, ValueError, sqlite3.Error, subprocess.SubprocessError): pass  # 丞相在换版、断网都是常事，下一分钟再抄
        signal.alarm(limit)
        watch(root, state)
        signal.alarm(0)
        trim(state)


if __name__ == "__main__":
    main()
