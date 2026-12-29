"""原生缺口：GitHub App 的令牌要拿私钥现换，gh 命令行不会换，也不会按来源和 CI 挑待审。「写作」、issue、comment 和双绿后不碰真钱的入队用大将军的令牌，「御史」用御史的，其余用军师。
身份读本机状态目录的 identities.json 和 private/身份名.pem。令牌只在内存里换，用完即撤，不打印、不落盘。
  app.py 写作 分支 标题                推当前分支，向 main 开 PR，正文走标准输入。同头重试沿用原 PR
  app.py                               列待审，给 host.json 的「待审」。先给合并队列里审过的补发结论
  app.py PR号 头提交 success|failure    理由走标准输入，给 host.json 的「junshi-shencha」。退出 75 是 ci 还没出结果，过会儿再发
  app.py perm | get 路径                只读
  app.py issue 标题 | pr 分支 标题 [底] | comment 号   正文走标准输入
  app.py 草稿 号 | 转正 号
  app.py 御史 号                       用御史自己的名字在 PR 或 Issue 上写评论，正文走标准输入
用 python -IB 起部署好的 host 里的这一份。代码只从它自己那棵树导入，不从当前目录导入，防 PR 里没审的代码拿着身份跑。"""
import base64, http.client, json, os, re, signal, ssl, stat, subprocess, sys, tempfile, time
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ops.board import STATE, add
from ops.dispatch import pending

REPO, WRITER = "mingshan-quant/trader", "lianghua-dajiangjun"


class Refused(RuntimeError):
    """平台明确拒绝或要求退避，不能按普通断网重试。"""


def ask(auth, route, method="GET", data=None, ok=(200,)):
    # 读不到、超时、状态码不对都抛错，不拿空的顶，也不自己重发。
    conn = http.client.HTTPSConnection("api.github.com", timeout=20, context=ssl.create_default_context())
    try:
        body = None if data is None else json.dumps(data, ensure_ascii=False).encode()
        conn.request(method, route, body, {"User-Agent": REPO, "Accept": "application/vnd.github+json", "Authorization": "Bearer " + auth,
                                           "X-GitHub-Api-Version": "2022-11-28", **({"Content-Type": "application/json"} if body else {})})
        res = conn.getresponse()
        if res.status not in ok:
            denied = 400 <= res.status < 500 and res.status != 408 or res.getheader("Retry-After")
            try: why = str(json.loads(res.read()).get("message", ""))
            except (ValueError, AttributeError, OSError, http.client.HTTPException): why = ""  # 正文丢了也得认拒绝码
            raise (Refused if denied else RuntimeError)(f"GitHub {method} {route.split('?')[0]} {res.status} {why[:200]}")
        raw = res.read()
        return json.loads(raw) if raw else None
    finally: conn.close()


class App:
    def __init__(self, *, writer=False, queue=False, yushi=False, issues=False, workflows=False, until=None):
        self.name = "dajiangjun" if writer or queue or issues else "yushi" if yushi else "junshi"
        self.queue, self.until = queue, until
        self.issues, self.workflows = issues, writer and workflows

    def request(self, *args, **kwargs):
        # 单次连接的超时管不住总时长。发检查、取文件和入队共用派工给的 60 秒，留时间撤令牌、报看板。
        if self.until is None: return ask(*args, **kwargs)
        left = self.until - time.monotonic()
        if left <= 0: raise TimeoutError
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
        got = self.request(auth, f"/app/installations/{ids['installation']}/access_tokens", "POST", scope, (201,))
        self.token, self.perm = got["token"], got["permissions"]
        return self

    def __exit__(self, *_):
        if self.until is not None: self.until += 2
        try: self.request(self.token, "/installation/token", "DELETE", ok=(204,))
        except Exception: pass  # 撤不掉也会自己过期，不能盖掉前面的结果

    def call(self, route, method="GET", data=None, ok=(200,)):
        return self.request(self.token, f"/repos/{REPO}/{route}", method, data, ok)


def unresolved(number, head):
    box = Path(json.loads((STATE / "host.json").read_text())["root"], "策略库/御史")
    # 先查待驳再查活，免得错过移交。做过已写、待驳还没删就断电，也不会卡死。
    name = f"审-{number}-{head}.json"
    if (box / "待驳" / name).exists() and not (box / "做过" / name).exists(): return True
    return any((box / "活").glob(f"审-{number}-*"))


def dequeue(number, head):
    # 反例来得晚，合并组已补过绿灯。只退回这一份，等大将军重放，不改独审结论。
    with App(queue=True) as app:
        pr = app.call(f"pulls/{number}")
        if pr["state"] != "open" or pr["head"]["sha"] != head or not unresolved(number, head): return
        query = "mutation($p:ID!){dequeuePullRequest(input:{id:$p}){mergeQueueEntry{id}}}"
        done = app.request(app.token, "/graphql", "POST", {"query": query, "variables": {"p": pr["node_id"]}})
        if done.get("errors") or not done.get("data", {}).get("dequeuePullRequest"): raise RuntimeError(f"PR #{number} 退队未确认")


def enqueue(app, number, head):
    query = "mutation($p:ID!,$h:GitObjectID!){enqueuePullRequest(input:{pullRequestId:$p,expectedHeadOid:$h}){mergeQueueEntry{id}}}"
    for attempt in range(3):
        if time.monotonic() + (5 if attempt else 0) >= app.until: break
        if attempt: time.sleep(5)
        try:
            # 文件按 PR 号取，最后核对头和总数，不能拿换头或缺页的清单判不用换版。
            files = pending.pages(app.call, f"pulls/{number}/files?", 100)
            pr = app.call(f"pulls/{number}")
            if pr["state"] != "open" or pr["draft"] is not False or pr["base"]["ref"] != "main" or pr["head"]["sha"] != head: return
            if len(files) != pr["changed_files"]: raise ValueError("文件没取全")
            if any(pending.LIVE.match(f[k]) for f in files for k in ("filename", "previous_filename") if f.get(k)): return
            if unresolved(number, head): return  # 有没重放的反例，大将军清完自己入队
            with App(queue=True, until=app.until) as general:
                done = general.request(general.token, "/graphql", "POST", {"query": query, "variables": {"p": pr["node_id"], "h": head}})
                # GraphQL 的业务拒绝也是 HTTP 200。只重试明确的临时错误。
                if errors := done.get("errors"):
                    if any((e.get("type") or (e.get("extensions") or {}).get("code")) not in
                           ("INTERNAL", "INTERNAL_SERVER_ERROR", "TIMEOUT", "SERVICE_UNAVAILABLE") for e in errors): break
                elif done["data"]["enqueuePullRequest"]["mergeQueueEntry"]["id"]: return
        except Refused: break
        except Exception: pass  # 不把响应里的原话带上看板，结论已发成，不重发。
    add("异常", f"PR #{number} 自动入队未确认，请大将军核对", f"queue-{number}-{head}",
        root=json.loads((STATE / "host.json").read_text())["root"], wake=STATE / "wake")


def draft(app, number, way):
    verb = {"草稿": "convertPullRequestToDraft", "转正": "markPullRequestReadyForReview"}[way]
    done = ask(app.token, "/graphql", "POST", {"query": f"mutation($i:ID!){{{verb}(input:{{pullRequestId:$i}}){{pullRequest{{number isDraft}}}}}}",
                                               "variables": {"i": app.call(f"pulls/{number}")["node_id"]}})
    if isinstance(done, dict) and done.get("errors"): raise RuntimeError(f"GraphQL 拒绝了 PR #{number} 的{way}请求")
    try:
        pr = done["data"][verb]["pullRequest"]
        confirmed = type(pr["number"]) is int and pr["number"] == number and pr["isDraft"] is (way == "草稿")
    except (KeyError, TypeError): confirmed = False
    if not confirmed: raise ValueError(f"未确认 PR #{number} 的{way}操作成功")
    return done["data"]


def write(branch, title, body):
    def git(*args, cwd=None, **extra):
        env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0", **extra}
        return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, check=True, timeout=120).stdout.decode().rstrip("\n")

    ref = f"refs/heads/{branch}"
    if branch == "main" or git("symbolic-ref", "HEAD") != ref: raise ValueError("只推当前工作分支，不能推 main")
    head = git("rev-parse", "--verify", ref)
    objects = git("rev-parse", "--path-format=absolute", "--git-path", "objects")
    # 工作树的配置能改写目标地址、执行凭据助手。带令牌的 git 只借对象库，推刚才读到的提交。
    with tempfile.TemporaryDirectory(dir="/tmp") as bare:
        git("init", "--bare", "--template=", cwd=bare)
        # 只按本次提交相对主线的改动申请权限，未提交的工作流不推也不申请。
        workflows = git("diff", "--no-ext-diff", "--no-textconv", "--name-only", "--no-renames", "-z",
                        f"origin/main...{head}", "--", ":(top).github/workflows/")
        with App(writer=True, workflows=bool(workflows)) as app:
            query = urlencode({"state": "open", "base": "main", "head": f"{REPO.split('/')[0]}:{branch}"})
            rows = app.call("pulls?" + query)
            junshi = os.environ.get("JUNSHI") or any(pending.written(STATE, row["number"]).exists() for row in rows)
            if junshi:
                if pending.reserved(git, head): raise ValueError("军师写过的，不碰真钱、规矩、派工和独验。这几样大将军另开分支写")
                # 老 PR 先记号再推，新 PR 先开草稿。即使远端成功却没收到回执，也不会把军师的活派回给他审。
                for row in rows: pending.written(STATE, row["number"]).touch()
            auth = base64.b64encode(f"x-access-token:{app.token}".encode()).decode()
            git("--config-env=http.extraHeader=AUTH", "-c", "http.followRedirects=false", "push", "--no-verify",
                f"https://github.com/{REPO}.git", f"{head}:{ref}", cwd=bare, HOME=bare, GIT_OBJECT_DIRECTORY=objects,
                GIT_ALLOW_PROTOCOL="https", AUTH="Authorization: Basic " + auth)
            rows = app.call("pulls?" + query)
            if rows == []:
                pr = app.call("pulls", "POST", {"title": title, "body": body, "head": branch, "base": "main", **({"draft": True} if junshi else {})}, (201,))
            else: pr, = rows
            source = pr["head"]
            if (source["repo"]["full_name"], source["ref"], source["sha"], pr["base"]["ref"], pr["user"]["login"]) != (
                    REPO, branch, head, "main", WRITER + "[bot]"): raise ValueError("PR 来源、头提交或作者不符")
            if junshi:
                pending.written(STATE, pr["number"]).touch()
                if pr["draft"]: draft(app, pr["number"], "转正")
            print(pr["number"], pr["html_url"], pr["user"]["login"])


def main(*args):
    def post(route, **data):
        made = app.call(route, "POST", {**data, "body": said}, (201,))
        print(made.get("number", made["id"]), made["html_url"], made["user"]["login"])
    if os.environ.get("JUNSHI") and (not args or args[0].isdigit() or args[0] in ("pr", "转正")): sys.exit("军师写过的只走写作入口，先记号再转正")
    # 先读正文再换令牌，等正文时手里没有令牌。
    said = sys.stdin.read() if args and args[0] not in ("perm", "get", "草稿", "转正") else ""
    if args[:1] == ("写作",):
        if len(args) != 3: sys.exit(__doc__)
        return write(args[1], args[2], said)
    with App(yushi=args[:1] == ("御史",), issues=args[:1] in (("issue",), ("comment",)), until=time.monotonic()+55 if len(args) == 3 and args[0].isdigit() else None) as app:
        match args:
            case ():
                try: pending.vouch(app.call, blocked=unresolved, withdraw=dequeue)  # 一分钟来一次，顺手给合并队列补发
                except Exception as exc:  # 不拖累待审名单。一天在看板上说一次，不然排着的一直合不了，没人知道
                    print("合并队列没补发成", type(exc).__name__, exc, file=sys.stderr)
                    add("异常", f"合并队列没补发成 {type(exc).__name__}", time.strftime("vouch-%F"), root=json.loads((STATE / "host.json").read_text())["root"], wake=STATE / "wake")
                heads = pending.serve(app.call)
                try:
                    from ops.dispatch.yushi import retire
                    retire(Path(json.loads((STATE / "host.json").read_text())["root"]), heads)
                except (OSError, ValueError, KeyError, TypeError):
                    print("御史旧提醒待核", file=sys.stderr)
            case ("perm",): print(json.dumps(app.perm))
            case ("get", route): print(json.dumps(app.call(route), ensure_ascii=False))
            case ("issue", title): post("issues", title=title)
            case ("pr", head, title, *base): post("pulls", title=title, head=head, base=(base or ["main"])[0])
            case ("comment" | "御史", number): post(f"issues/{int(number)}/comments")
            case ("草稿" | "转正" as way, number):
                number = int(number)
                print(draft(app, number, way))
            case (number, head, light):
                if pending.written(STATE, number).exists() and not said.startswith(pending.STAND): raise ValueError("军师写过，只能御史审")
                if said.startswith(pending.STAND):
                    from ops.dispatch.__main__ import ledger
                    if ["御史", number, head, light, said] not in ledger(STATE): raise ValueError("缺这份提交的御史独审回执")
                try: green = pending.send(app.call, number, head, light, said)
                except pending.Early: sys.exit(os.EX_TEMPFAIL)
                if green: enqueue(app, int(number), head)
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
