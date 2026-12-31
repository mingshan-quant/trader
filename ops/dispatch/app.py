"""原生缺口：gh 不会换 App 令牌或按来源和 CI 挑待审。用 python -IB 起 host 里这份，只从自己的树导入。
无参数列待审、核队列并入队一份。PR号 头提交 success|failure 从标准输入读理由，退出 75 等 CI。
写作 分支 标题 推当前分支开 PR。issue 标题 | comment 号 | 御史 号 都从标准输入读正文。
只读用 get 路径，转换状态用 草稿 号 | 转正 号。"""
import base64, contextlib, hashlib, http.client, io, json, os, re, signal, ssl, stat, subprocess, sys, tarfile, tempfile, time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ops.backup import FOUR, NATIVE, SOURCES, connection
from ops.board import STATE, add, current, entered, replace_file
from ops.dispatch import __main__ as dispatch, pending, roster

REPO, WRITER = "mingshan-quant/trader", "lianghua-dajiangjun"

class Refused(RuntimeError):
    """平台明确拒绝或要求退避，不能按普通断网重试。"""

def ask(auth, route, method="GET", data=None, ok=(200,)):
    with contextlib.closing(http.client.HTTPSConnection("api.github.com", timeout=20, context=ssl.create_default_context())) as conn:
        body = None if data is None else json.dumps(data, ensure_ascii=False).encode()
        conn.request(method, route, body, {"User-Agent": REPO, "Accept": "application/vnd.github+json", "Authorization": "Bearer " + auth,
                                           "X-GitHub-Api-Version": "2022-11-28", **({"Content-Type": "application/json"} if body else {})})
        if (res := conn.getresponse()).status not in ok:
            denied = 400 <= res.status < 500 and res.status != 408 or res.getheader("Retry-After")
            try: why = str(json.loads(res.read()).get("message", ""))
            except (ValueError, AttributeError, OSError, http.client.HTTPException): why = ""  # 正文丢了也得认拒绝码
            raise (Refused if denied else RuntimeError)(f"GitHub {method} {route.split('?')[0]} {res.status} {why[:200]}")
        return json.loads(raw) if (raw := res.read()) else None

class App:
    def __init__(self, *, writer=False, queue=False, yushi=False, issues=False, workflows=False, until=None):
        self.name = "dajiangjun" if writer or queue or issues else "yushi" if yushi else "junshi"
        self.queue, self.until = queue, until
        self.issues, self.workflows = issues, writer and workflows

    def request(self, *args, **kwargs):
        # 单次连接的超时管不住总时长。待审和发检查分别留 6 秒和 5 秒撤令牌、报看板。
        if self.until is None: return ask(*args, **kwargs)
        if (left := self.until - time.monotonic()) <= 0: raise TimeoutError
        def timeout(*_): raise TimeoutError
        old = signal.signal(signal.SIGALRM, timeout)
        signal.setitimer(signal.ITIMER_REAL, left)
        try: return ask(*args, **kwargs)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old)

    def __enter__(self):
        import jwt  # 只有换令牌用得着，CI 的主机上没有
        ids, pem = json.loads((STATE / "identities.json").read_text())[self.name], STATE / f"private/{self.name}.pem"
        found = pem.lstat()
        if not stat.S_ISREG(found.st_mode) or stat.S_IMODE(found.st_mode) != 0o600 or found.st_uid != os.getuid(): raise RuntimeError("钥匙文件权限不对")
        now = int(time.time())
        auth = jwt.encode({"iat": now - 60, "exp": now + 420, "iss": str(ids["app"])}, pem.read_bytes(), algorithm="RS256")
        scope = {"repositories": [REPO.split("/")[1]]}
        if self.name == "dajiangjun":
            if self.request(auth, "/app")["slug"] != WRITER: raise ValueError("写作身份不是大将军")
            scope["permissions"] = {"contents": "write", "pull_requests": "write", "metadata": "read"}
            if self.issues: scope["permissions"] = {"issues": "write", "metadata": "read"}
            if self.workflows: scope["permissions"]["workflows"] = "write"
            if self.queue: scope["permissions"]["merge_queues"] = "write"
        if self.name == "yushi": scope["permissions"] = {"issues": "write", "pull_requests": "write", "metadata": "read"}
        self.token = self.request(auth, f"/app/installations/{ids['installation']}/access_tokens", "POST", scope, (201,))["token"]
        return self

    def __exit__(self, *_):
        if self.until is not None: self.until += 2
        with contextlib.suppress(Exception): self.request(self.token, "/installation/token", "DELETE", ok=(204,))

    def call(self, route, method="GET", data=None, ok=(200,)):
        return self.request(self.token, f"/repos/{REPO}/{route}", method, data, ok)

def vetoes():
    authors = {"实跑-" + name for name in pending.NAMES.values()}
    return {(n, h): why for who, n, h, light, why in dispatch.ledger(STATE) if light == "failure" and who in authors}

def unresolved(number, head, reports_only=False):
    box = Path(json.loads((STATE / "host.json").read_text())["root"], "策略库/御史")
    # 先查待驳再查活，免得错过移交。做过已写、待驳还没删就断电，也不会卡死。
    name = f"审-{number}-{head}.json"
    if (box / "待驳" / name).exists() and not (box / "做过" / name).exists(): return True
    return bool(pending.report(box, number)) or not reports_only and (str(number), head) in vetoes()

def dequeue(number, head, until=None):
    # 反例来得晚，合并组已补过绿灯。只退回这一份，等独审判完，不改独审结论。
    with App(queue=True, until=until) as app:
        pr = app.call(f"pulls/{number}")
        if not pending.trusted(pr) or pr["number"] != number or pr["head"]["sha"] != head or not unresolved(number, head): return
        query = "mutation($p:ID!){dequeuePullRequest(input:{id:$p}){mergeQueueEntry{id}}}"
        done = app.request(app.token, "/graphql", "POST", {"query": query, "variables": {"p": pr["node_id"]}})
        if done.get("errors") or not done.get("data", {}).get("dequeuePullRequest"): raise RuntimeError(f"PR #{number} 退队未确认")

def release(tree):
    # 和 deploy.sh 的 stamp 同口径，只读归档，不解包、不执行候选代码。
    entry, flow = SOURCES[-2:]
    prefix = "user_data/strategies/"
    # 旧包只列英文路径。中文名由 Git 配置决定是否转义，按已知原名单查，不解析显示名。
    names = pending.host_git("ls-tree", "-r", "--name-only", tree, "--", *SOURCES[:-1]).splitlines()
    native = not set(NATIVE).isdisjoint(names)
    if native and pending.host_git("ls-tree", "--name-only", tree, "--", flow):
        names.append(flow)
    tar = subprocess.run(["git", "archive", "--format=tar", tree, "--", *names], cwd=Path(__file__).resolve().parents[2],
                         timeout=8, capture_output=True, check=True).stdout
    files, packed = {}, set()
    with tarfile.open(fileobj=io.BytesIO(tar)) as archive:
        for item in archive:
            if item.isdir(): continue
            if not item.isfile() or (item.name != flow and not item.name.isascii()) or any(c.isspace() or c == "\\" for c in item.name):
                raise ValueError("换版文件无法核对")
            name = item.name
            packed.add(name)
            if name == entry: name = prefix+"native_bid_bot.py"
            elif name in SOURCES[4:]: name = prefix + name
            if name in files: raise ValueError("换版文件重名")
            files[name] = hashlib.sha256(archive.extractfile(item).read()).hexdigest()
    if packed != set(names): raise ValueError("换版清单与归档不符")
    if native:
        if not {entry, flow, prefix+"NativeBid.py", prefix+"BouncePair.py", "user_data/DeepBid.py",
                "ops/risk/beat.py", "ops/risk/nav.py"} <= set(names):
            raise ValueError("候选依赖未装齐")
        for src in ("ops/risk/beat.py", "ops/risk/nav.py"):
            files[prefix+src] = files[src]
    sent = "user_data/strategies/user_data/deepbid_sent.py"
    if sent in files: files["ops/risk/deepbid_sent.py"] = files[sent]
    def digest(path):
        if path in files: return files[path]
        rows = "".join(f"{files[n]}  ./{n[len(path)+1:]}\n" for n in sorted(files) if n.startswith(path+"/") and "/__pycache__/" not in n)
        if not rows: raise ValueError("换版目录为空")
        return hashlib.sha256(rows.encode()).hexdigest()
    return {k: digest(k) for k in FOUR}

def deployment_sources(tree):
    return SOURCES if pending.host_git("ls-tree", "--name-only", tree, "--", *NATIVE) else SOURCES[:-1]

def repairing(head, main, diff, bad, sources=None):
    # 只准改退回的那批文件，不准把别的实盘改动一起带过。
    if not re.fullmatch("[0-9a-f]{40}", head): return False
    pending.host_git("fetch", "-q", "--no-tags", "--no-write-fetch-head", "origin", head)
    # 按 deploy.sh 认坏版的实盘提交。早于它分出的同文件改动也会改变摘要，不能拿来重试。
    if sources is None: sources = deployment_sources(main)
    broken = pending.host_git("log", "-1", "--first-parent", "--format=%H", main, "--", *sources)
    if not re.fullmatch("[0-9a-f]{40}", broken): return False
    try:
        pending.host_git("merge-base", "--is-ancestor", broken, head)
        tree = pending.host_git("merge-tree", "--write-tree", main, head)
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1: return False  # 只跳过这一份，后面的修复和普通 PR 仍可入队。
        raise
    # 主线和合并结果都没有候选，交收程序才不属于这次换版。
    if sources != SOURCES: sources = deployment_sources(tree)
    changes = pending.host_git("diff", "--name-only", "--no-renames", main, tree, "--", *sources, "ops/deploy/deploy.sh")
    return bool(changes) and set(changes.splitlines()) <= set(diff.splitlines()) and release(tree) not in bad

def restored(book, receipt, main):
    # 判坏时旧版可能还没接管。pending 已清、live 指回核过的旧版、异机回执仍和现场一致才算退完。
    if not isinstance(book.get("bad"), list) or not book["bad"] or release(main) not in book["bad"] or release(book["commit"]) != book["sha256"]: return False
    proof = f"""cd "$HOME/deploy"
[[ ! -e pending && ! -L pending && -L live ]] || exit 1
test "$(readlink -f live)" = "$PWD/{book['commit']}-{int(book['started'])}"
sha256sum "$HOME/risk/deploy.json" | cut -d' ' -f1"""
    return subprocess.check_output(["/usr/bin/ssh", *connection(STATE), "bash -se"], input=proof, timeout=8,
                                   text=True, stderr=subprocess.DEVNULL).strip() == hashlib.sha256(receipt).hexdigest()

def deployed(root, main, rollback=None):
    # deploy.sh 核过版本、交易所持仓和止损才落 verified。还要看换后导出的仓，不能拿旧快照或漏单放下一版。
    cash = root / "策略库/真钱"
    try:
        receipt = (cash / "risk/deploy.json").read_bytes()
        book = json.loads(receipt)
        with (cash / "trades.json").open("rb") as f:
            rows, at = json.load(f), os.fstat(f.fileno()).st_mtime
        if not (0 < book["merged"] <= book["started"] <= book["verified"] <= at <= time.time() <= at + 900): return False
        restricted = book["guard"] in ("hold", "halt", "flat")
        if book["guard"] not in ("ready", "margin") and not (restricted and rollback is not None): return False
        if not book["image"] or not isinstance(rows, list): return False
        def verified():
            if restricted: rollback.update(guard_only=True, expires=at+900)
            return not restricted
        if not all(re.fullmatch("[0-9a-f]{64}", book["sha256"][k]) for k in FOUR): return False
        for trade in rows:
            if trade["is_open"] is False: continue
            if trade["is_open"] is not True or not trade["orders"]: return False
            if entered(trade) is None:  # 只放过明确尚未成交的入场挂单。
                side = "sell" if trade.get("is_short") else "buy"
                if not any(o["ft_order_side"] == side and o["is_open"] is True and not o["filled"] for o in trade["orders"]): return False
                continue
            stop, = (o for o in trade["orders"] if o["is_open"] is True and o["ft_order_side"] == "stoploss")
            if not stop["order_id"] or not 0 < trade["amount"] <= stop["amount"]: return False
        if not all(re.fullmatch("[0-9a-f]{40}", sha) for sha in (book["commit"], main)): return False
        script = "ops/deploy/deploy.sh"
        diff = pending.host_git("diff", "--name-only", "--no-renames", book["commit"], main, "--", *SOURCES, script)
        # 旧包没有候选时，单改交收程序不触发换版。
        sources = None
        if "ops/research/" in diff:
            sources = deployment_sources(main)
            if sources != SOURCES:
                diff = pending.host_git("diff", "--name-only", "--no-renames", book["commit"], main, "--", *sources, script)
        if not diff: return verified()
        if diff != script:
            if rollback is not None and restored(book, receipt, main):
                if sources is None: sources = deployment_sources(main)
                rollback.update(diff=diff, bad=book["bad"], expires=at+900, sources=sources, guard_only=restricted)
            return False
        # 只改脚本时，按纳秒核主进程严格晚于脚本变更。
        proof = f"""cd "$HOME/deploy/main"
s=$(LC_ALL=C TZ=UTC systemctl show --timestamp=us mingshan-deploy.service -p ActiveState,Result,ExecStart,ExecMainStartTimestamp)
grep -Fxq ActiveState=inactive <<<"$s"; grep -Fxq Result=success <<<"$s"
grep -F "argv[]=/bin/bash $PWD/{script} ;" <<<"$s" | grep -Fq 'code=exited ; status=0 '
start=$(sed -n 's/^ExecMainStartTimestamp=//p' <<<"$s"); changed=$(TZ=UTC stat -c %z {script})
stamp='[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}} [0-9]{{2}}:[0-9]{{2}}:[0-9]{{2}}[.]'
[[ $start =~ ^[a-zA-Z]{{3}}[[:space:]]$stamp[0-9]{{6}}[[:space:]]UTC$ && $changed =~ ^$stamp[0-9]{{9}}[[:space:]][+]0000$ ]] || exit 1
test "$(date -d "$start" +%s%N)" -gt "$(date -d "$changed" +%s%N)"
[[ ! -e ../pending && ! -L ../pending ]] || exit 1
sha256sum {script} | cut -d' ' -f1"""
        blob = subprocess.run(["git", "cat-file", "blob", f"{main}:{script}"], cwd=Path(__file__).resolve().parents[2],
                              timeout=8, capture_output=True, check=True).stdout
        expected = hashlib.sha256(blob).hexdigest()
        return subprocess.check_output(["/usr/bin/ssh", *connection(STATE), "bash -se"], input=proof,
                                       timeout=8, text=True, stderr=subprocess.DEVNULL).strip() == expected and time.time() <= at + 900 and verified()
    except (OSError, KeyError, TypeError, ValueError, tarfile.TarError, subprocess.SubprocessError): return False

def retryable(pr, node, head, last):
    # 只认同一头最后一次进退事件，超时沿用原来的补入，其余等离队满十五分钟。
    if (pr["id"] != node or pr["headRefOid"] != head or pr["state"] != "OPEN" or pr["isDraft"] is not False): return False
    events = pr["timelineItems"]["nodes"]
    if len(events) != 1 or not (event := events[0]) or event["__typename"] != "RemovedFromMergeQueueEvent": return False
    removed = datetime.fromisoformat(event["createdAt"].replace("Z", "+00:00")).timestamp()
    if not event["id"] or removed <= last or event["reason"] == "merged": return False
    if event["reason"] != "checks_timed_out" and (time.time() < removed+900 or
            pr.get("mergeable") not in ("MERGEABLE", "CONFLICTING")): return False
    # beforeCommit 可能是合并组，按 pending.vouch 的顺序核第二父。
    before = event["beforeCommit"] or {}
    parents = before.get("parents") or {}
    nodes = parents.get("nodes") or []
    return (before.get("oid") == head or
            parents.get("totalCount") == len(nodes) == 2 and nodes[1]["oid"] == head)


def land(app, sheet, root):
    # 合并组分支晚于入队。回执丢了也等下一分钟读到完整队列再补，不在发独审时另开一路。
    seen = sheet["已入"]
    stamps = sheet.setdefault("入队时间", {})
    handled = sheet.setdefault("补入事件", {})
    if not (candidates := [r for r in sheet["双绿"] if r[1] not in sheet["拒绝"]
                           and (r[1] not in seen or time.time() >= stamps.get(r[1], 0)+60)]): return
    with App(queue=True, until=app.until) as general:
        def snapshot(number=None, retry=False):
            history = """mergeable timelineItems(last:1,itemTypes:[ADDED_TO_MERGE_QUEUE_EVENT,REMOVED_FROM_MERGE_QUEUE_EVENT]){
                nodes{__typename ... on RemovedFromMergeQueueEvent{id createdAt reason
                    beforeCommit{oid parents(first:2){totalCount nodes{oid}}}}}}""" if retry else ""
            detail = "" if number is None else f"pullRequest(number:{int(number)}){{id headRefOid state isDraft baseRef{{name target{{oid}}}} {history}}}"
            query = '{repository(owner:"mingshan-quant",name:"trader"){' + detail + """
                       ref(qualifiedName:"refs/heads/main"){target{oid}}
                       mergeQueue(branch:"main"){entries(first:100){totalCount nodes{pullRequest{number headRefOid}}}}}}"""
            answer = general.request(general.token, "/graphql", "POST", {"query": query})
            if answer.get("errors"): raise ValueError("队列读不到")
            return answer["data"]["repository"]
        repo = snapshot()
        entries = repo["mergeQueue"]["entries"]
        queued = {r["number"]: r["headRefOid"] for r in (x["pullRequest"] for x in entries["nodes"])}
        if not len(queued) == len(entries["nodes"]) == entries["totalCount"]: raise ValueError("队列没读全")
        seen.extend(h for h in queued.values() if h not in seen)
        # 在队的头换过、转红或不在可信名单里，都不能断言它不换版。
        queued_live = any([n, h, False] not in sheet["双绿"] for n, h in queued.items())
        waiting = False
        rollback = {}
        for number, head, live in candidates:
            if number in queued or head in queued.values() or live and queued_live: continue
            # 单改交收时按队列读回的主线判，不能拿 PR 创建时的旧基线代替。
            paths = sheet.get("占用", {}).get(str(number), ())
            if live and {p for p in paths if pending.LIVE.match(p)} == {SOURCES[-1]}:
                live = SOURCES[-1] in deployment_sources(repo["ref"]["target"]["oid"])
            if live and waiting: continue
            pr = app.call(f"pulls/{number}")
            if not pending.trusted(pr) or pr["number"] != number or pr["head"]["sha"] != head: continue
            retry_id = None
            if head in seen:
                again = snapshot(number, retry=True)
                if again["ref"] != repo["ref"] or again["mergeQueue"] != repo["mergeQueue"]: return
                if not retryable(again["pullRequest"], pr["node_id"], head, stamps.get(head, 0)): continue
                retry_id = again["pullRequest"]["timelineItems"]["nodes"][0]["id"]
                if handled.get(head) == retry_id: continue
                if again["pullRequest"].get("mergeable") == "CONFLICTING":
                    if [number, head] not in sheet["已派"]:
                        sheet["待修"].append([number, head, "与 main 冲突"])
                    continue
            if live:
                main = repo["ref"]["target"]["oid"]
                # #542 的 base.sha 长期留在旧基线。只有实时目标、可信头和整份队列仍一致才用原快照。
                if pr["base"].get("sha", main) != main:
                    now = snapshot(number)
                    if now["ref"] != repo["ref"] or now["mergeQueue"] != repo["mergeQueue"]: return
                    live_pr = now["pullRequest"]
                    if (live_pr["id"] != pr["node_id"] or live_pr["headRefOid"] != head or live_pr["state"] != "OPEN"
                            or live_pr["isDraft"] is not False or live_pr["baseRef"] != {"name": "main", "target": {"oid": main}}): continue
                if not rollback:
                    current_version = deployed(root, main, rollback)
                    if (waiting := not current_version and not rollback): continue
                if rollback.get("guard_only"):
                    changed = {p for p in paths if not p.startswith("tests/")}
                    if not changed or not changed <= {"ops/risk/halt.py", "ops/risk/nav.py", "ops/risk/beat.py"}: continue
                if "diff" in rollback:
                    # 修复共用本轮读回的交付清单。旧回执缺清单时仍按全部路径核祖先。
                    sources = rollback.get("sources", SOURCES)
                    if not repairing(head, main, rollback["diff"], rollback["bad"], sources): continue
                if rollback and time.time() > rollback["expires"]: continue
            if pending.lights(app.call, head) != ("success", "success") or unresolved(number, head): continue
            if (STATE / "停").exists(): return
            query = "mutation($p:ID!,$h:GitObjectID!){enqueuePullRequest(input:{pullRequestId:$p,expectedHeadOid:$h}){mergeQueueEntry{id}}}"
            try:
                done = general.request(general.token, "/graphql", "POST", {"query": query, "variables": {"p": pr["node_id"], "h": head}})
                if errors := done.get("errors"):
                    if any((e.get("type") or (e.get("extensions") or {}).get("code")) not in
                           ("INTERNAL", "INTERNAL_SERVER_ERROR", "TIMEOUT", "SERVICE_UNAVAILABLE") for e in errors): raise Refused
                elif done["data"]["enqueuePullRequest"]["mergeQueueEntry"]["id"]:
                    if head not in seen: seen.append(head)
                    stamps[head] = time.time()
                    if retry_id: handled[head] = retry_id
                    return
                raise RuntimeError("入队未确认")
            except Refused:
                sheet["拒绝"].append(head)  # 明确拒绝的头不重试，写手修正、换头再进。
                raise

def minute(app):
    host = json.loads((STATE / "host.json").read_text())
    root, down, online = Path(host["root"]), dispatch.unavailable(STATE, host), STATE / "online"
    path, halt = online / "派工.json", dispatch.halted(STATE)
    previous = json.loads(path.read_bytes()) if path.exists() else {}
    def publish(sheet):
        # 四格待审仍走标准输出。文件占用、待判和红头用同一次读回，只有读全才整份替换。
        if (STATE / "停").exists() or halt != dispatch.halted(STATE): raise ValueError("停派状态已变")
        if (online/"待写.csv").exists(): sheet["待写"] = roster.rows(online, root, add)
        sheet.update({k: previous.get(k, []) for k in ("已入", "拒绝")})
        for key in ("入队时间", "补入事件"): sheet[key] = previous.get(key, {})
        alarms = None
        if len(down) < 2:
            try:
                pending.vouch(app.call, blocked=unresolved, withdraw=lambda n, h: dequeue(n, h, app.until))
                land(app, sheet, root)
                # 另一份仍被拒绝时，只清已恢复的超时。再次核对失败不能抹掉旧提醒。
                blocked = any(h in sheet["拒绝"] for _, h, _ in sheet["双绿"])
                mine = "合并队列待核 TimeoutError" if blocked else r"合并队列待核 [A-Za-z_]\w*"
                alarms = []
            except Exception as exc:
                alarms = [f"合并队列待核 {type(exc).__name__}"]
                mine = re.escape(alarms[0])
        replace_file(path, json.dumps(sheet, ensure_ascii=False))
        if alarms: add("异常", alarms[0], time.strftime("queue-%F"), root=root, wake=STATE / "wake")
        if alarms is not None and (root/"明山看板.md").is_file():
            if not alarms:
                mine += r"|PR #\d+ 与 main 冲突，已转待修"
                alarms = [f"PR #{n} 与 main 冲突，已转待修" for n, _, why in sheet["待修"] if why == "与 main 冲突"]
            current(root, re.compile(mine), alarms)
    heads = pending.serve(app.call, query=lambda q: app.request(app.token, "/graphql", "POST", {"query": q}),
                          publish=publish, taken={j[0] for j in roster.taken(online)}, vetoes=vetoes(),
                          down=down, blocked=lambda n, h: unresolved(n, h, True), halt=halt)
    try:
        from ops.dispatch.yushi import retire
        retire(root, heads)
    except (OSError, ValueError, KeyError, TypeError): print("御史旧提醒待核", file=sys.stderr)

def draft(app, number, way):
    verb = {"草稿": "convertPullRequestToDraft", "转正": "markPullRequestReadyForReview"}[way]
    done = ask(app.token, "/graphql", "POST", {"query": f"mutation($i:ID!){{{verb}(input:{{pullRequestId:$i}}){{pullRequest{{number isDraft}}}}}}",
                                               "variables": {"i": app.call(f"pulls/{number}")["node_id"]}})
    if isinstance(done, dict) and done.get("errors"): raise RuntimeError(f"GraphQL 拒绝了 PR #{number} 的{way}请求")
    with contextlib.suppress(KeyError, TypeError):
        pr = done["data"][verb]["pullRequest"]
        if type(pr["number"]) is int and pr["number"] == number and pr["isDraft"] is (way == "草稿"): return done["data"]
    raise ValueError(f"未确认 PR #{number} 的{way}操作成功")

def write(branch, title, body):
    def git(*args, cwd=None, **extra):
        env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0", **extra}
        return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, check=True, timeout=120).stdout.decode().rstrip("\n")

    ref = f"refs/heads/{branch}"
    if branch == "main" or git("symbolic-ref", "HEAD") != ref: raise ValueError("只推当前工作分支，不能推 main")
    head = git("rev-parse", "--verify", ref)
    # --amend 会沿用旧作者。合写的稿子不能只剩一家署名，否则会把另一位写手派回来自审。
    if os.environ.get("GIT_AUTHOR_NAME") == pending.JOINT:
        names = set(git("log", "--format=%an", f"origin/main..{head}").splitlines())
        if pending.JOINT not in names and not set(pending.AUTHORS.values()) <= names:
            raise ValueError("缺合写署名，在接写会话中用 git commit --amend --only --reset-author --no-edit 保留两家署名后再推")
    objects = git("rev-parse", "--path-format=absolute", "--git-path", "objects")
    # 工作树的配置能改写目标地址、执行凭据助手。带令牌的 git 只借对象库，推刚才读到的提交。
    with tempfile.TemporaryDirectory(dir="/tmp") as bare:
        git("init", "--bare", "--template=", cwd=bare)
        # 只按本次提交相对主线的改动申请权限，未提交的工作流不推也不申请。
        workflows = git("diff", "--no-ext-diff", "--no-textconv", "--name-only", "--no-renames", "-z",
                        f"origin/main...{head}", "--", ":(top).github/workflows/")
        with App(writer=True, workflows=bool(workflows)) as app:
            query = urlencode({"state": "open", "base": "main", "head": f"{REPO.split('/')[0]}:{branch}"})
            auth = base64.b64encode(f"x-access-token:{app.token}".encode()).decode()
            git("--config-env=http.extraHeader=AUTH", "-c", "http.followRedirects=false", "push", "--no-verify",
                f"https://github.com/{REPO}.git", f"{head}:{ref}", cwd=bare, HOME=bare, GIT_OBJECT_DIRECTORY=objects,
                GIT_ALLOW_PROTOCOL="https", AUTH="Authorization: Basic " + auth)
            if (rows := app.call("pulls?" + query)) == []:
                pr = app.call("pulls", "POST", {"title": title, "body": body, "head": branch, "base": "main"}, (201,))
            else: pr, = rows
            source = pr["head"]
            if (source["repo"]["full_name"], source["ref"], source["sha"], pr["base"]["ref"], pr["user"]["login"]) != (
                    REPO, branch, head, "main", WRITER + "[bot]"): raise ValueError("PR 来源、头提交或作者不符")
            print(pr["number"], pr["html_url"], pr["user"]["login"])

def main(*args):
    def post(route, **data):
        made = app.call(route, "POST", {**data, "body": said}, (201,))
        print(made.get("number", made["id"]), made["html_url"], made["user"]["login"])
    if os.environ.get("JUNSHI") and (not args or args[0].isdigit() or args[0] == "转正"): sys.exit("军师写作只走写作入口")
    if not args or args[0] in ("get", "草稿", "转正"): said = ""
    elif args[0].isdigit() or args[0] in ("写作", "issue", "comment", "御史"): said = sys.stdin.read()
    else: sys.exit(__doc__)
    if args[:1] == ("写作",):
        if len(args) != 3: sys.exit(__doc__)
        return write(args[1], args[2], said)
    if not args and (STATE / "停").exists(): return print("[]")
    until = time.monotonic() + roster.MINUTE_TIMEOUT - 6 if not args else time.monotonic() + 55 if args[0].isdigit() else None
    with App(yushi=args[:1] == ("御史",), issues=args[:1] in (("issue",), ("comment",)), until=until) as app:
        match args:
            case (): minute(app)
            case ("get", route): print(json.dumps(app.call(route), ensure_ascii=False))
            case ("issue", title): post("issues", title=title)
            case ("comment" | "御史", number): post(f"issues/{int(number)}/comments")
            case ("草稿" | "转正" as way, number): print(draft(app, int(number), way))
            case (number, head, ("success" | "failure") as light):
                down = dispatch.unavailable(STATE, json.loads((STATE / "host.json").read_text()))
                try: pending.send(app.call, number, head, light, said, records=dispatch.ledger(STATE), down=down)
                except pending.Early: sys.exit(os.EX_TEMPFAIL)
            case _: sys.exit(__doc__)


def cli(*args):
    try: main(*args)
    except Exception as exc:
        if len(args) != 3 or not args[0].isdigit(): raise
        err = exc.__cause__ or exc
        if status := re.match(r"GitHub [A-Z]+ \S+ ([45][0-9]{2})(?: |$)", str(err)):
            sys.exit("GitHub HTTP " + status[1])
        for kind, reason in ((PermissionError, "本机权限不足"), (FileNotFoundError, "本机文件缺失"),
                             (TimeoutError, "请求超时"), (ConnectionError, "连接失败"), (json.JSONDecodeError, "回复格式不对")):
            if isinstance(err, kind): sys.exit(reason)
        sys.exit(pending.public_reason(str(exc)) or 1)


if __name__ == "__main__": cli(*sys.argv[1:])
