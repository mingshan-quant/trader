"""原生缺口：launchd 不认识未回执动作、单写锁和交易事件唤醒。"""
import selectors, fcntl, json, os, re, signal, subprocess, time, uuid
from pathlib import Path
from ops.board import STATE, add, daily, replace_file

def sync(root, env):
    def git(*args):
        return subprocess.run(["git", *args], cwd=root, env=dict(env, GIT_TERMINAL_PROMPT="0"),
                              check=True, timeout=60, capture_output=True).stdout.strip()
    if git("symbolic-ref", "--short", "HEAD") != b"main" or git("status","--porcelain","-uno"):
        raise ValueError("本机分支或已跟踪文件待核")
    git("fetch", "--no-tags", "origin", "main")
    ref = git("rev-parse", "FETCH_HEAD").decode()
    git("merge", "--ff-only", ref)
    if git("rev-parse", "HEAD").decode() != ref:
        raise ValueError("本地主线领先，待核")


def quota(text):
    return re.fullmatch(r"(?i)(?:error: )?(?:you[’']ve hit your (?:usage |weekly |session |[0-9]+-hour )?limit|usage limit reached)(?:[ .,:·—–][^\r\n]{0,350})?", text)


def reason(stdout, stderr, code):
    why = f"Codex 退出码 {code}"
    for line in [*stderr.splitlines(), *stdout.splitlines()]:
        try: evt = json.loads(line)
        except ValueError: evt = {}
        if isinstance(evt,dict) and evt.get("type") in ("error","turn.failed"):
            err = evt.get("error",evt)
            line = str(err.get("message","")) if isinstance(err,dict) else str(err)
        if re.fullmatch(r"Failed to read output schema file [\w.-]+\.json: No such file or directory \(os error 2\)",line):
            why = line
        if quota(line) and not re.search(r"(?i)token=|key=|bearer |[0-9]{8,}|(?:[0-9]{1,3}\.){3}[0-9]{1,3}",line):
            return line
    return why


def read_run(proc, prompt, idle, total):
    # 客户端 JSON 流有进度时延长空闲截止点，原始工具输出不落盘。
    with selectors.DefaultSelector() as poll:
        streams = [proc.stdout, proc.stderr]
        tails = [bytearray(), bytearray()]
        for i, stream in enumerate(streams):
            poll.register(stream, selectors.EVENT_READ, i)
        now = time.monotonic()
        hard, until = now + total, now + idle
        data = memoryview(prompt.encode())
        poll.register(proc.stdin, selectors.EVENT_WRITE, -1)
        while poll.get_map():
            left = min(hard, until) - time.monotonic()
            if left <= 0:
                raise subprocess.TimeoutExpired(proc.args, idle)
            for key, _ in poll.select(left):
                if key.data == -1:
                    try:
                        data = data[os.write(key.fd, data[:512]):]
                    except BrokenPipeError:
                        data = b""
                    if not data:
                        poll.unregister(proc.stdin)
                        proc.stdin.close()
                    continue
                part = os.read(key.fd, 65536)
                if not part:
                    poll.unregister(key.fileobj)
                    continue
                buf = tails[key.data]
                buf.extend(part)
                del buf[:-65536]
                if key.data == 0:
                    until = time.monotonic() + idle
        proc.wait(timeout=max(0, min(hard, until) - time.monotonic()))
        return [buf.decode(errors="replace") for buf in tails]


def invoke(args, prompt, root, env, lock, timeout, ceiling):
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          cwd=root, env=env, pass_fds=(lock.fileno(),), start_new_session=True) as proc:
        try:
            out, err = read_run(proc, prompt, timeout, ceiling)
        except subprocess.TimeoutExpired:
            try: os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError: pass
            proc.wait()
            raise
        return proc.returncode, out, err


def assist(root, env, lock, work, queue, before):
    last = (work.parent/before/"junshi.txt").read_text() if before else ""
    prompt = f"""军师，按 AGENTS.md 从可信项目资料做一项只读独立研究、反证或判卷，先查 ops/research/登记.json，未登记不打开新窗。不读凭据，不联网，不操作生产或签署。写依据和下一项，结果由派工存本机。队列 {queue}。承接前次，不重复：{last[-2400:]}"""
    args = ["claude","-p","--no-session-persistence","--strict-mcp-config","--tools","Read",
            "--permission-mode","dontAsk","--output-format","json"]
    code, out, err = invoke(args, prompt, root, env, lock, 1800, 21600)
    data = json.loads(out)
    answer = data["result"]
    if code or data.get("is_error") or not isinstance(answer,str) or not answer.strip():
        raise ValueError("limit" if isinstance(answer,str) and quota(answer) else "failed")
    replace_file(work/"junshi.txt", f"前次 {before}\n"+answer)
    return work.name


def tick(state=STATE, timeout=1800, ceiling=21600):
    with (state / "writer.lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return
        cursor, wake = state / "next.json", state / "wake"
        old = json.loads(cursor.read_text()) if cursor.exists() else {}
        root = Path(json.loads((state / "host.json").read_text())["root"])
        queue, stop = old.get("research", []), old.get("stop", "")
        try: daily(root, state)
        except (OSError, ValueError, TypeError, KeyError, AttributeError): print("看板统计待核", flush=True)
        with (root / ".board.lock").open("ab") as board:
            fcntl.flock(board, fcntl.LOCK_EX)
            mark = wake.stat().st_mtime_ns if wake.exists() else 0
        due = 0 < old.get("next", 0) <= time.time()
        if mark == old.get("seen", 0) and not due:
            if old.get("retry") or stop == "20%全停" or (old.get("next") and stop == "本人验证" and not queue): return
        work = state / "online" / uuid.uuid4().hex
        work.mkdir(mode=0o700, parents=True)
        schema, result = work / "schema.json", work / "result.json"
        props = {"next": {"type": "integer"}, "checkpoint": {"type": "string"},
                 "research": {"type":"array","items":{"type":"string"}},
                 "stop": {"type":"string","enum":["","本人验证","20%全停"]}}
        schema.write_text(json.dumps(dict(type="object", properties=props, required=list(props), additionalProperties=False)))
        replace_file(cursor, json.dumps(dict(old, attempt=work.name), ensure_ascii=False))
        prompt = f"""大将军，已继承写锁，按 AGENTS.md 施工。
本轮先读项目看板、{state} 下的阶段验收.md、next.json、receipts.jsonl 和上轮 {old.get('attempt') or old.get('last')}。未回执先核远端，不重复发送。证据存 {work}。
有军师独立回执时沿 online 下的轮次目录读取 junshi.txt，核后合批，最近一份 {old.get('review')}。研究队列：{queue or '主动出题'}。按日本日期更新登记、阶段验收和看板，写看板持 .board.lock。
research 返回未结题与下一题，checkpoint 写结果和下一步。正常 stop 为空且 next=1，暂停时 next 写复查 Unix 秒，全停写 0。"""
        env = {k: os.environ[k] for k in ("HOME","USER","LOGNAME","PATH","LANG","TMPDIR") if k in os.environ}

        try:
            sync(root, env)
            args = ["codex", "-a", "never", "exec", "--ephemeral", "--ignore-user-config",
                 "--sandbox", "workspace-write", "-c", "sandbox_workspace_write.network_access=true",
                 "--add-dir", str(state), "-C", str(root), "--output-schema", str(schema),
                 "-o", str(result), "--json", "-"]
            code, stdout, stderr = invoke(args, prompt, root, env, lock, timeout, ceiling)
            if code:
                why = reason(stdout, stderr, code)
                if quota(why):
                    try:
                        old["review"] = assist(root, env, lock, work, queue, old.get("review"))
                        why += "，军师已留本地回执"
                    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as review_error:
                        why += "，军师额度用尽" if str(review_error)=="limit" else "，军师未完成"
                raise ValueError(why)
            out = json.loads(result.read_text())
            if not (isinstance(out,dict) and type(out.get("next")) is int and out["next"]>=0
                    and isinstance(out.get("checkpoint"),str) and out["checkpoint"].strip()
                    and isinstance(out.get("research"),list) and out.get("stop") in props["stop"]["enum"]):
                raise ValueError("回执字段不完整")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            why = ("子进程超时" if isinstance(exc,subprocess.TimeoutExpired) else
                   str(exc) if type(exc) is ValueError else type(exc).__name__)
            delay = min(3600, 2*old.get("retry",60))
            replace_file(cursor, json.dumps(dict(old, attempt=work.name, seen=mark,
                         next=int(time.time())+delay, retry=delay),ensure_ascii=False))
            (work/"failure.txt").write_text(why+"\n")
            add("异常", f"后台待重试 {why}", work.name, root=root)
            return
        if old.get("retry"):
            with (root/".board.lock").open("ab") as board:
                fcntl.flock(board, fcntl.LOCK_EX)
                panel = root/"明山看板.md"
                if panel.exists():
                    header, sep, body = panel.read_text().partition("\n")
                    replace_file(panel, " ｜ ".join(s for s in header.split(" ｜ ") if not s.startswith("后台待重试 "))+sep+body)
        if out["stop"]: add("暂停", out["stop"], "pause-"+work.name, root=root)
        replace_file(cursor, json.dumps(dict(out, seen=mark, last=work.name), ensure_ascii=False))
if __name__ == "__main__": tick()
