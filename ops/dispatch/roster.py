"""原生缺口：launchd 不认识 PR 优先级、写审并发和额度切换。
每分钟起一次，先派活再追平主线，下一分钟用的就是新合入的代码。每件活单独一个进程、一张上了锁的单子，单子在 online/在办。"""
import contextlib, csv, fcntl, hashlib, json, os, re, signal, subprocess, sys, time
from pathlib import Path
from ops.board import STATE, TITLES, add, alarm_name, current, daily, replace_file
from ops.dispatch import pending, __main__ as dispatch
from ops.dispatch.__main__ import availability, broken, claim, codex_limited, environment, halted, interrupted, ledger, notice, pace, sync, week_band, writer

FILE = re.compile(r"(?:\.[A-Za-z]\w*|file)$")
try: FOLD = os.path.samefile(__file__, Path(__file__).with_suffix(".PY"))
except OSError: FOLD = False
MOST = 8
MINUTE_TIMEOUT = 150  # 核待审和入队实测 12 份 132 秒、15 份 109 秒。含 App 收尾的 6 秒。
MATERIAL = "出题并开考"
BATCH = re.compile(r"策略库/新料/(续料-\d+)/、策略库/开考/\1/")
REPAIR = ("修大将军后台，codex 连着起不来", "状态目录 next.json 里 attempt 那一轮的 failure.txt 和 session.jsonl，先分清是没登录、没额度、命令行坏了还是派工代码坏了",
          "明山看板.md 写原因和怎么修的", "%F 这天 codex exec --ephemeral --skip-git-repo-check 只回一个好字 退出 0；要明山本人登录的，写进「等明山的事」就停")

def paths(cell, root):
    # 先去仓库前缀和行号，避免把带空格的绝对路径拆坏。引号里也可能是一串文件。
    cell = re.sub(r"(?::|#L)\d+\b|\b\w+(?:\.\w+)+\(\)", "", cell.replace(f"{root}/", "./"))
    for i, group in enumerate(re.split(r"""[`'"“”‘’「」]""", cell)):
        for item in re.split(r"[、，,；;。（）()]+", group):
            words = item.split()
            if i % 2 and len(words) > 1 and ((root/item).is_file() or not (FILE.search(words[0]) or any("/" in w or w.startswith(".") for w in words[1:]))):
                words = [item.strip()]
            for j, word in enumerate(words):
                name = re.split(r"[:：#]", word, 1)[0]
                if FILE.search(name) or "/" in name and not (j and name.isupper()): yield name

def rank(cell, root):
    # 分类按仓库里的相对路径，避免把带行号或链接到本机策略库的新料误认作真钱。
    if BATCH.fullmatch(cell): return 2
    return pending.rank([{"filename": os.path.relpath(root/name, root) + ("/" if name.endswith("/") else ""),
                          "status": "modified" if (root/name).exists() else "added"} for name in paths(cell, root)])

def rows(online, root, report):
    try:
        with (online/"待写.csv").open(newline="") as f:
            reader, jobs = csv.reader(f), []
            next(reader, None)
            line = reader.line_num + 1
            for row in reader:
                if len(row) == 4 and all(x.strip() for x in row): jobs.append(tuple(row))
                else:
                    why = "格数不对" if len(row) != 4 else "有空栏"
                    report("异常", f"待写.csv 第{line}行{why}", time.strftime(f"待写-{line}-%F"), root=root)
                line = reader.line_num + 1
            return jobs
    except (OSError, ValueError, csv.Error) as exc:
        report("异常", f"待写名单读不到 {type(exc).__name__}", time.strftime("待写-%F"), root=root)
        return []

def taken(online, busy=None, *, include_open=False):
    for note in online.glob("*/领写.json"):
        try: job = tuple(json.loads(note.read_bytes())["任务"])
        except FileNotFoundError: continue
        if include_open or note.with_name("result.json").exists(): yield job
        elif busy is not None and job not in busy: note.rename(note.with_name("待续.json"))  # 断电后续原树

def automatic(job):
    return len(job) == 4 and job[0] in (MATERIAL, "找证据", "接续研究选题", "接续交易所新料") and job[2].startswith("策略库/新料/续料-")

def proposal(root, job):
    return (root / job[2].split("、")[0] / "题意.json").is_file()

def replenish(online, root, queue, busy, done, resting=(), *, propose=False, waiting=None):
    # 同一把 roster.lock 下，原单交回才续。先派手工单，退避中的也算待派，不能换个目录绕过。
    def material(job):
        return len(job) == 4 and any(os.path.relpath(root/p, root).startswith(("策略库/新料/", "策略库/料/", "ops/research/料/"))
                                     for p in paths(job[2], root))
    if not (root/"策略库/令/现行.md").is_file(): return
    # 空题回执跨轮次、进程和审查唤醒有效，只推迟自动出题。
    until = dispatch.balance(online/"下次出题.json").get("until", 0)
    if time.time() < until: return
    # 每轮给御史留一张独立的单。它只交题意，随后原单转给写手。
    cycle = max(dispatch.phase(online.parent), int(until))
    tag = f"{'御史先交题意' if propose else '写手自选'}（轮次{cycle}）"
    def idea(job):
        return automatic(job) and job[1].startswith("御史先交题意") and not proposal(root, job)
    ready = [j for j in queue if j not in busy and j not in done and material(j) and idea(j) == propose]
    if any(j in resting or not automatic(j) and (waiting is None or j in waiting) for j in ready): return
    # 保留旧单历史，未派的改用新口径。
    ready = [j for j in ready if j[0] == MATERIAL and BATCH.fullmatch(j[2])
             and dispatch.NO_TOPIC in j[3] and dispatch.balance(root/j[2].split("、")[0]/"题意.json").get("题意") != dispatch.NO_TOPIC]
    ready.sort(key=lambda j: not proposal(root, j))
    if not ready and any(automatic(j) and j[1].startswith(tag) and dispatch.NO_TOPIC in j[3] for j in queue): return
    # 只续刚才读全的原名单。丢失、损坏或有人刚补了下一份，留给下一轮。
    try:
        with open(online/"待写.csv", "r+", newline="", opener=lambda path, flags: os.open(path, flags | os.O_APPEND)) as f:
            reader = csv.reader(f, strict=True)
            if next(reader, None) != ["活", "读", "写", "验"] or list(map(tuple, reader)) != queue: return
            if not ready:
                batch = f"续料-{time.time_ns()}"
                job = (MATERIAL, tag + "，本机策略库/令/现行.md、ops/research/登记.json、策略库/新料和开考目录（含御史题意，仅读数据）",
                       f"策略库/新料/{batch}/、策略库/开考/{batch}/",
                       "禁止单币行情题，行情规则在全部够条件的币上合考一道。先核本单御史题意。先查重，避开在考、已停和 Bitstamp 现货固定八小时。任何市场、任何打法、旧数据的新问题均可。"
                       "先写谁付钱、为何还付，推断可，附数据链接。触发时刻只用已收完数据，独立事件日至少 40，识别率按有数日历天算，至少三成。"
                       "按不利价成交，市价用下根开加成本，限价严格穿价。通过才补公告、盘口排队和回执。缺项写清，不凑题。"
                       "登记前不看收益。同源同标的同进出时刻归组，及格线按已考题数收紧。按 ops/research/开考.py 的格式写考.py 或料，"
                       "整批登记.json 最后落盘，程序开考。先看已有登记及成绩，别重考。有合格的题就开考，没有时 checkpoint 只写「没有合格的题」，五小时后再派。"
                       "开考后交成绩.json 的路径、成绩和复核命令。不赚写不赚。")
                end = f.seek(0, os.SEEK_END)
                if os.pread(f.fileno(), 1, end-1) != b"\n": f.write("\n")
                csv.writer(f).writerow(job)
            else: job = ready[0]
    except (OSError, ValueError, csv.Error): return
    if not any(material(j) and idea(j) == propose for j in busy): return job

def choose(state, reviews, writes, busy, cap, *, codex=False, claude=False, level=2, root=None, occupied=None, fixes=None, serial=False, resting=None):
    auditing = [j[0] for j in busy if len(j) == 2]
    booked, available = {}, {"claude": not claude, "codex": not codex}
    for number, head, *who in reviews:
        if len(auditing) + len(booked) >= cap: break
        client = who[0] if who else "claude"
        if number in auditing or number in booked or not available.get(client): continue
        booked[number] = head
        if serial and client == "claude": available[client] = False
    jobs = list(booked.items())
    if not writes or codex and claude: return jobs
    root = Path(root or state)
    base = root.resolve()
    def target(name):
        path = (root/name).resolve()
        # 已有的根文件和 ./裸名只指根目录，其余保留旧单的后缀与通配符写法。
        if path != base and path.is_relative_to(base) and (path.parent != base or "/" not in name and path.suffix and not path.exists()):
            path = path.relative_to(base)
        return Path(str(path).casefold()) if FOLD else path
    held = {target(f) for j in busy if len(j) == 4 for f in paths(j[2], root)}
    opened = {n: {target(f) for f in files} for n, files in (occupied or {}).items()}
    if resting is None: resting = set(taken(state / "online", include_open=True))
    for job in dict.fromkeys(writes):
        if job in busy or job in resting or level < 2 and rank(job[2], root) > level and not (job[0] == MATERIAL and BATCH.fullmatch(job[2])): continue
        owner = (fixes or {}).get(job)
        files = opened[owner] if owner else {target(f) for f in paths(job[2], root)}
        other = held.union(*(v for k, v in opened.items() if k != owner))
        if any(a.match(b) or b.match(a) for a in files for b in other): continue
        jobs.append(job)
        held.update(files)
    return jobs

def desks(state, clients=None):
    busy, resting = {} if clients is None else clients, set()
    for note in (state / "online/在办").glob("*.json"):
        with note.open("rb") as lock:
            try: job = tuple((data := json.load(lock))["任务"])
            except ValueError: continue  # 手动那边刚领、还没写完，或断电留下的空单
            try: fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError: busy[job] = data.get("会话类型")
            else:
                due = os.fstat(lock.fileno()).st_mtime
                if due > time.time(): resting.add(job)
                elif due < time.time() - 86400: note.unlink()
    return set(busy), resting

def start(job, lock):
    subprocess.Popen([sys.executable, "-B", "-m", "ops.dispatch", "--lock", str(lock.fileno())], cwd=Path(__file__).resolve().parents[2],
                     pass_fds=(lock.fileno(),), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, start_new_session=True)

def capacity():
    # 第一拍是开机以来的均值。按第二拍现有空闲留三成，每新起一件预留一核，避免挤掉看护。
    try:
        report = subprocess.check_output(["top", "-l", "2", "-n", "0", "-s", "1"], timeout=6, text=True)
        idle = float(re.findall(r"^CPU usage:.*?([0-9.]+)% idle", report, re.M)[1])
        return max(0, int((idle-30) * (os.cpu_count() or 1) / 100))
    except (OSError, subprocess.SubprocessError, ValueError, IndexError): return 0

def money_alerts(lines):
    title, *body = lines[:9] or [""]
    alerts = [s for s in title.split(" ｜ ")[1:] if alarm_name(s).startswith((
        *(v for k, v in TITLES.items() if k not in ("first_fill", "unlock")), "全停提醒待核", "丞相净值", "真钱成交", "交易库副本", "现场和 main",
        "实盘对账", "对答案", "守护", "止损", "持仓", "真钱故障"))]
    for line in body:
        if line.startswith("现在的故障　"):
            alerts.extend(s for s in ("净值读不到","持仓或成交待核") if s in line)
    return alerts

def handoff(state, root, busy):
    # 看板每分钟重写，不能用它的修改时间。只存故障摘要和首次见到的秒数，恢复就撤，
    # 同一秒报的不同故障各交一单，领写、退避和交回仍由在办锁及原回执判定。
    online, now = state/"online", time.time()
    record = online/"真钱故障.json"
    try:
        with (root/"明山看板.md").open() as panel:
            alerts = money_alerts([line.rstrip() for _, line in zip(range(9), panel)])
        if not alerts:
            record.unlink(missing_ok=True)
            return
        try: old = json.loads(record.read_bytes())
        except (FileNotFoundError, ValueError): old = {}
        faults = {hashlib.sha256(text.encode()).hexdigest(): text for text in alerts}
        live = {key: old.get(key, int(now)) for key in faults}
        if live != old: replace_file(record, json.dumps(live))
        if now - min(live.values()) < 900: return
        # 桌面和通用后台的心跳没有指明故障。只认仍持锁、有新活动、点名这条故障的修复单。
        active = set()
        if busy:
            for note in online.glob("*/领写.json"):
                try: job = tuple(json.loads(note.read_bytes())["任务"])
                except (OSError, ValueError, KeyError, TypeError): continue
                if job in busy and len(job) == 4 and rank(job[2], root) == 0 and any(
                        f.exists() and now - f.stat().st_mtime < 900 for f in (note, note.with_name("session.jsonl"))):
                    active.add(re.sub(r"^(?:修复|修|处理)[：: ]*", "", job[0]))
        for key, start in sorted(live.items(), key=lambda item: item[1]):
            alert = faults[key]
            if now - start >= 900 and alert not in active and alarm_name(alert) not in active:
                yield ("真钱故障已满15分钟，军师只在本机先查先写，不登录丞相，不下单，不解锁，不推送",
                       f"本机明山看板.md 首页「{alert}」、现行令、已脱敏快照和 main，先复核是否已恢复",
                       f"策略库/验收/真钱接手-{start}-{key}/",
                       "已恢复只记核验结果，否则在交付目录留离线反例、修复补丁和重跑结果。只交大将军复核，不改实盘，不公开细节")
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return  # 临时读不到不挡其他派工，下轮重取。

def run(state=STATE):
    if (state/"停").exists():
        if (state/"online/待审.json").exists(): replace_file(state/"online/待审.json", "[]")
        return
    with (state / "roster.lock").open("ab") as single:
        try: fcntl.flock(single, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return
        online, host = state / "online", json.loads((state / "host.json").read_text())
        root, env, clients = Path(host["root"]), environment(), {}
        try:
            busy, resting = desks(state, clients)
            done = set(taken(online, busy))
            resting.update(done)
            pace_row = {} if codex_limited(state) or broken(state) else pace(state, env)
            stopped, bands, limit = availability(state, host, pace_row)
            path, sheet, alerts = online/"派工.json", {}, []
            try:
                stamp = path.stat() if path.exists() else None
                queue = json.loads(subprocess.check_output(host["待审"], timeout=MINUTE_TIMEOUT))
                # 旧入口只交四格，不能捡上轮遗留的红单或反例。
                if path.exists() and not (stamp and os.path.samestat(stamp, path.stat())): sheet = json.loads(path.read_bytes())
                occupied = sheet.get("占用", {})
                for n, h, who in sheet.get("待判", []):
                    if who and pending.report(root/"策略库/御史", n): queue.append([rank("、".join(occupied[str(n)]), root), n, h, who])
                halt = halted(state)
                known = {(str(n), h): (level, who) for level, n, h, who in sorted(queue) if not (halt and level)}
            except (OSError, KeyError, ValueError, subprocess.SubprocessError) as exc:
                alerts = [f"待审名单读不到 {type(exc).__name__}"]
                add("异常", alerts[0], time.strftime("watch 待审-%F"), root=root)
                known, occupied, sheet = {}, {}, {"待写": []} if "待审" in host else {}
            if (root/"明山看板.md").is_file() and not (state/"停").exists():
                current(root, re.compile(r"待审名单读不到 [A-Za-z_]\w*"), alerts)
            until, used = limit.get("resetsAt"), limit.get("utilization")
            # 军师余量未知时，审、判、写和在办合计只领一件。
            serial, author = week_band(used, until, None) is None, writer(bands, stopped)
            cap = MOST if not serial and (until-time.time() < 9000 and used < .5 or -1 in bands.values()) else 6
            active = serial and any((c or ("claude" if len(j) == 2 else author)) == "claude" for j, c in clients.items())
            prior = {(who, n) for who, n, *_ in ledger(state)} if 1 in bands.values() else set()
            def reviewable(number, who, level):
                band = bands.get(who, 3)
                if not level: return band < 3
                return band <= 0 or band == 1 and (("实跑-" + pending.NAMES[who], number) in prior or
                                                    pending.report(root/"策略库/御史", number))
            routes, reviews, reserved = {}, [], active
            for job, (priority, first) in known.items():
                number, head = job
                preferred = first if reviewable(number, first, priority) else "yushi"
                if preferred == "claude" and reserved: preferred = "yushi"
                who = clients.get(job) or pending.reviewer(preferred, stopped)
                if serial and who == "claude" and job not in resting: reserved = True
                routes[number] = [head, who]
                if who in pending.AUTHORS and job not in resting: reviews.append((*job, who))
            if not alerts:
                replace_file(online/"审者.json", json.dumps(routes))
                replace_file(online/"待审.json", json.dumps([] if (state/"停").exists() else list(known)))
            level = 0 if halted(state) or pace_row.get("未知") or bands.get(author, 3) >= 2 else 2
            # 同一头补交理由仍是同一单，不能绕过退避或另开工作树。
            fixes, reasons = {}, {}
            for n, h, why in sheet.get("待修", []):
                job = pending.repair(n, h), f"取 refs/pull/{n}/head 核对现头", "、".join(occupied[str(n)]), "在原分支修好并更新原 PR，不另开"
                fixes[job], reasons[job] = str(n), why
            entries = list(map(tuple, sheet["待写"] if "待写" in sheet else rows(online, root, add)))
            resumed = set(interrupted(state)) if 1 in bands.values() else set()
            def writable(job, who):
                band = bands.get(who, 3)
                return band <= 0 or band == 1 and (job in resumed or job in fixes) or band < 3 and rank(job[2], root) == 0
            waiting = [*fixes, *(j for j in entries if not automatic(j) and writable(j, author))]
            if broken(state) and bands.get(author, 3) < 2:
                repair = REPAIR[:3] + (time.strftime(REPAIR[3]),)
                reasons[repair] = "后台中断，恢复在办任务"
                waiting.insert(0, repair)
            available = [c for c in ("codex", "yushi", "claude") if c not in stopped and bands.get(c, 0) < 3
                         and not (c == "claude" and active)]
            if not author: waiting = []
            exams = {}
            if available and not halted(state) and not (state/"停").exists():
                if alerts and "待写" in sheet: entries = rows(online, root, add)
                for examiner in available:
                    if examiner == "claude":
                        if "codex" in available: continue
                        if "yushi" in available and not any(proposal(root, j) for j in entries if automatic(j) and j not in done): continue
                    exam = replenish(online, root, entries, busy, done, resting, propose=examiner == "yushi", waiting=waiting)
                    if exam:
                        exams[exam] = examiner
                        if exam not in entries: entries.append(exam)
                waiting.extend(exams)
            jobs = choose(state, reviews, waiting, busy, cap, resting=resting,
                          claude=active, serial=serial, level=level, root=root, occupied=occupied, fixes=fixes)
            if exams:
                # 先真钱，再保留一份开考任务，普通队列不能一直占满。
                def order(job):
                    if job in exams: return 1
                    return 2 if (known[job][0] if len(job) == 2 else rank(job[2], root)) else 0
                jobs.sort(key=order)
            urgent = next((j for j in handoff(state, root, busy) if j not in resting and j not in busy), None)
            if urgent and not active and "claude" not in stopped and bands.get("claude", 3) < 3:
                jobs.insert(0, urgent)
            for job in jobs[:capacity()] if jobs else ():
                if (state/"停").exists(): return
                client = exams[job] if job in exams else "claude" if job == urgent else known[job][1] if len(job) == 2 else author
                if client == "claude" and active:
                    if len(job) == 2 or "codex" in stopped or not writable(job, "codex"): continue
                    client = "codex"
                if lock := claim(state, job, client, reasons.get(job)):
                    with lock: start(job, lock)
                    if client == "claude" and serial: active = True
        finally:
            # 先派活，出错也追平。否则坏掉的单子会挡住派工程序自己的修复。
            for tree in filter(Path.exists, (root, state / "host")):
                try:
                    with (state / "verify.lock").open("ab") if tree == root else contextlib.nullcontext() as stable:
                        if stable: fcntl.flock(stable, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        sync(tree, env)
                    notice(root, tree.name + "没追平主线")
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    if tree != root: add("异常", f"{tree.name}没追平主线 {type(exc).__name__}", time.strftime("host-%F"), root=root)
            try: daily(root, state)
            except (OSError, ValueError, TypeError, KeyError, AttributeError): print("看板统计待核", flush=True)
            # 会话记录留 14 天，回执、领取记录和审查台账不动。
            for log in online.glob("*/session.jsonl"):
                if time.time() - log.stat().st_mtime > 14 * 86400: log.unlink()

if __name__ == "__main__":
    signal.alarm(170)
    run()
