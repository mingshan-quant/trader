"""launchd 定时调用。复用既有轮次库、研究登记、写锁和客户端订阅。"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from tempfile import TemporaryDirectory
from uuid import uuid4
from ops.board import add, ingest

STATE = Path.home() / "Library/Application Support/mingshan-quant"


def wake(db, state, now):
    # 只看登记和证据索引。主张、参数和行情都不在定时器中计算。
    changes = set()
    for folder in (state / "research").glob("r[0-9]*"):
        key = folder.name
        if not re.fullmatch(r"r[0-9]+[a-z]?", key) or folder.is_symlink():
            continue
        files = {}
        for name in ("registration.md", "review.json", "archive-index.json"):
            path = folder / name
            if path.is_file() and not path.is_symlink():
                files[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        if "registration.md" not in files:
            continue
        watch = db.execute("SELECT watch FROM waits WHERE topic=?", (key,)).fetchone()
        if not watch and key not in {"r002", "r003", "r004", "r005", "r006"}:
            reg = files["registration.md"]
            if db.execute("INSERT INTO research_registrations VALUES(?,?) ON CONFLICT(topic) "
                          "DO UPDATE SET digest=excluded.digest WHERE digest!=excluded.digest",
                          (key, reg)).rowcount:
                db.execute("INSERT INTO waits VALUES(?,?,3600,1,'',NULL)", (key, now))
        digest = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
        if db.execute("UPDATE waits SET deadline=?,baseline=? WHERE topic=? AND watch=1 "
                      "AND baseline!=?", (now, digest, key, digest)).rowcount:
            changes.add(key)
    for topic, deadline, watch in db.execute(
            "SELECT topic,deadline,watch FROM waits WHERE deadline<=? AND pending IS NULL", (now,)).fetchall():
        if watch and topic not in changes:
            continue
        code = f"{topic}:{deadline}"
        db.execute("INSERT OR IGNORE INTO events(kind,key,created) VALUES('wake',?,?)", (code, now))
        db.execute("UPDATE waits SET pending=(SELECT id FROM events WHERE kind='wake' AND key=?) "
                   "WHERE topic=?", (code, topic))


def sync_board(state, root):
    # 已落地的事件先收，远端为空、临时不可达都不影响本机续做。
    ingest(state / "offline-events", root=root)
    config = state / "private/ssh/config"
    if not config.is_file():
        return
    with TemporaryDirectory(dir=state) as tmp:
        try:
            subprocess.run(["/usr/bin/sftp", "-q", "-b", "-", "-F", str(config),
                            "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
                            "-oClearAllForwardings=yes", "-oForwardAgent=no", "chengxiang"],
                           cwd=tmp, input=b"-get risk/events/*.json\n-get risk/journal.ndjson\n-get risk/halt\n-get risk/continuity\n", timeout=15,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        except (OSError, subprocess.SubprocessError):
            return
        ingest(Path(tmp), root=root)
        if any((Path(tmp) / n).exists() for n in ("journal.ndjson", "halt", "continuity")):
            from ops.risk.halt import mirror
            try:
                mirror(Path(tmp), state / "halt-backup")
            except Exception:
                add("异常", "异机记录同步未确认，保留已有副本。", time.strftime("mirror-%F"), root=root)


def client_failure(root, result):
    # 只展示客户端明确给出的结构化错误，不解析错误文案，不产生停调条件。
    reason = "Codex 本轮未完成，原事件保留，下一次定时检查继续。"
    for line in (result.stdout or "").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "turn.failed":
            continue
        error = event.get("error")
        if isinstance(error, dict) and error.get("code") == "usage_limit_reached":
            reason = "Codex 客户端报告额度已尽，重置时间以客户端为准。"
            if type(error.get("resets_at")) is int and 0 < error["resets_at"] < 4102444800:
                reason += time.strftime("重置 %m-%d %H:%M %Z", time.localtime(error["resets_at"]))
    try:
        status = subprocess.run(["codex", "login", "status"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        status = None
    if status and status.returncode and "Not logged in" in (status.stdout + status.stderr):
        reason = "Codex 登录失效，需明山在 Codex 重新登录。"
    add("异常", reason, reason + time.strftime("%Y-%m-%d"), root=root)


def run(state, root, ident, ids, lock):
    work = state / "online" / ident
    work.mkdir(mode=0o700, parents=True)
    result = work / "result.json"
    schema = work / "schema.json"
    fields = {"done": {"type": "array", "items": {"type": "integer"}},
              "checkpoint": {"type": "string"}, "resume": {"type": "boolean"}}
    schema.write_text(json.dumps(dict(type="object", properties=fields, required=list(fields),
                                      additionalProperties=False)))
    prompt = f"""大将军，沿用轮次 {ident} 的写入权，按项目 AGENTS.md 和 Dajiangjun.md 施工。
先核看板、{state} 的 dispatch.sqlite3 与 receipts.jsonl，核对事件 {ids} 及上一轮终态。
未回执、曾试过或中断的先读回实际结果，不重复发送。先处置资金异常。只读明山和两个登记 App 的任务。
实际执行研究、PR、独立审查、合并和运维，按需以订阅调用 claude -p 作为军师，不代签、不读出密钥。
用 {work} 存证，更新原看板。done 只列已办妥或已登记恢复条件移交的事件号，未办的不核销。
checkpoint 写脱敏结果、证据和下一步。仍有可做工作且本批已核销才设 resume，等外部条件就登记原 waits。"""
    cmd = ["codex", "-a", "never", "exec", "--ephemeral", "--ignore-user-config",
           "--sandbox", "workspace-write", "-c", "sandbox_workspace_write.network_access=true",
           "--add-dir", str(state), "-C", str(root), "--output-schema", str(schema), "-o", str(result), "-"]
    env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "PATH", "LANG", "TMPDIR") if k in os.environ}
    # 同一个 launchd 作业不会重入。长轮次也持续收取看板事件，不启动第二个写入方。
    with subprocess.Popen([*cmd[:-1], "--json", "-"], text=True, stdin=subprocess.PIPE,
                          cwd=root, env=env, stdout=subprocess.PIPE, pass_fds=(lock.fileno(),)) as proc:
        while True:
            try:
                stdout, _ = proc.communicate(prompt, timeout=60)
                break
            except subprocess.TimeoutExpired:
                prompt = None
                sync_board(state, root)
        if proc.returncode:
            client_failure(root, subprocess.CompletedProcess(cmd, proc.returncode, stdout))
            raise subprocess.CalledProcessError(proc.returncode, cmd)
    return json.loads(result.read_text())


def tick(state=STATE, runner=run):
    os.umask(0o077)
    root = Path(json.loads((state / "host.json").read_text())["root"])
    sync_board(state, root)
    with (state / "writer.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        db = sqlite3.connect((state / "dispatch.sqlite3").as_uri() + "?mode=rw", uri=True)
        now = time.time()
        with db:
            db.execute("UPDATE rounds SET state='interrupted',finished=? WHERE state='running'", (now,))
            wake(db, state, now)
            ids = [i for i, in db.execute("SELECT id FROM events WHERE done_by IS NULL "
                                          "ORDER BY kind NOT IN ('risk','interrupt'),id")]
            rid = uuid4().hex
            if ids:
                db.execute("INSERT INTO rounds(id,owner,state,started,snapshot) VALUES(?,?,'running',?,?)",
                       (rid, os.getpid(), now, json.dumps(ids)))
                db.executemany("INSERT INTO attempts VALUES(?,?)", [(rid, i) for i in ids])
        if not ids:
            db.close()
            return
        try:
            out = runner(state, root, rid, ids, lock)
            done = set(out["done"])
            if not done.issubset(ids):
                raise ValueError("回执不属于本轮")
            with db:
                for i in done:
                    db.execute("UPDATE events SET done_by=? WHERE id=? AND done_by IS NULL", (rid, i))
                    db.execute("UPDATE waits SET pending=NULL,deadline=?+period WHERE pending=?", (time.time(), i))
                db.execute("UPDATE rounds SET state='done',finished=?,checkpoint=?,summary=? WHERE id=?",
                           (time.time(), out["checkpoint"], out["checkpoint"], rid))
                if out["resume"] and done == set(ids):
                    db.execute("INSERT INTO events(kind,key,created) VALUES('resume',?,?)", (rid, time.time()))
        except Exception as exc:
            with db:
                db.execute("UPDATE rounds SET state='interrupted',finished=?,summary=? WHERE id=?",
                           (time.time(), type(exc).__name__, rid))
            if not isinstance(exc, subprocess.CalledProcessError):
                add("异常", "Codex 派工中断，未决事件保留。", time.strftime("dispatch-%F"), root=root)
            raise
        finally:
            db.close()


if __name__ == "__main__":
    tick()
