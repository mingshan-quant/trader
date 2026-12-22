"""原生缺口：launchd 不认识未回执动作、单写锁和交易事件唤醒。"""
import fcntl, json, os, re, signal, subprocess, time, uuid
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
        if re.fullmatch(r"(?i)(?:error: )?(?:you.ve hit your usage limit|usage limit reached)[^\r\n]{0,350}",line):
            return line
    return why


def tick(state=STATE, timeout=1800):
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
研究队列：{queue or '主动出题'}。按日本日期更新登记、阶段验收和看板，写看板持 .board.lock。
research 返回未结题与下一题，checkpoint 写结果和下一步。正常 stop 为空且 next=1，暂停时 next 写复查 Unix 秒，全停写 0。"""
        env = {k: os.environ[k] for k in ("HOME","USER","LOGNAME","PATH","LANG","TMPDIR") if k in os.environ}

        try:
            sync(root, env)
            with subprocess.Popen(["codex", "-a", "never", "exec", "--ephemeral", "--ignore-user-config",
                 "--sandbox", "workspace-write", "-c", "sandbox_workspace_write.network_access=true",
                 "--add-dir", str(state), "-C", str(root), "--output-schema", str(schema),
                 "-o", str(result), "--json", "-"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    cwd=root, env=env, text=True, errors="replace", pass_fds=(lock.fileno(),), start_new_session=True) as proc:
                try:
                    stdout, stderr = proc.communicate(prompt, timeout=timeout)
                except subprocess.TimeoutExpired:
                    try: os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError: pass
                    proc.wait()
                    raise
            if proc.returncode:
                raise ValueError(reason(stdout, stderr, proc.returncode))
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
