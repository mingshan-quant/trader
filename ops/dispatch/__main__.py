"""launchd 定时检查一次。登记新事时写入原看板或阶段验收，并 touch 状态目录的 wake。"""
import fcntl, json, os, subprocess, time
from pathlib import Path
from uuid import uuid4
from ops.board import STATE, add, replace_file


def tick(state=STATE):
    with (state / "writer.lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        cursor, wake = state / "next.json", state / "wake"
        old = json.loads(cursor.read_text()) if cursor.exists() else {}
        root = Path(json.loads((state / "host.json").read_text())["root"])
        with (root / ".board.lock").open("ab") as board:
            fcntl.flock(board, fcntl.LOCK_SH)
            mark = wake.stat().st_mtime_ns if wake.exists() else 0
        if mark == old.get("seen", 0) and not 0 < old.get("next", 0) <= time.time():
            return
        work = state / "online" / uuid4().hex
        work.mkdir(mode=0o700, parents=True)
        schema, result = work / "schema.json", work / "result.json"
        props = {"next": {"type": "integer"}, "checkpoint": {"type": "string"}}
        schema.write_text(json.dumps(dict(type="object", properties=props, required=list(props),
                                          additionalProperties=False)))
        replace_file(cursor, json.dumps(dict(old, attempt=work.name), ensure_ascii=False))
        prompt = f"""大将军，继承当前写锁，按 main 的 AGENTS.md 和 Dajiangjun.md 施工。
先读明山看板、{state} 下的阶段验收.md、next.json、receipts.jsonl 和上一轮 {old.get('attempt') or old.get('last')}。
先处理资金异常，中断和未回执动作先核远端，不重复发送。仅处理明山和两个登记 App 的任务。
实际做研究、PR、合并和运维，按需用订阅 claude -p 调军师独立研究、审查，不代签。
证据存 {work}。持 .board.lock 重读后更新原看板首页并按日归档，保留事件标记。
请同步阶段验收.md 里的所有复查和唤醒条件。checkpoint 写结果、未决动作和下一步。
next 写 1 继续、有复查则写最近复查的 Unix 秒、仅余外部条件写 0，登记人 touch 状态目录的 wake 唤醒。"""
        env = {k: os.environ[k] for k in ("HOME","USER","LOGNAME","PATH","LANG","TMPDIR") if k in os.environ}
        proc = subprocess.run(["codex", "-a", "never", "exec", "--ephemeral", "--ignore-user-config",
                 "--sandbox", "workspace-write", "-c", "sandbox_workspace_write.network_access=true",
                 "--add-dir", str(state), "-C", str(root), "--output-schema", str(schema),
                 "-o", str(result), "--json", "-"], input=prompt, text=True, cwd=root, env=env,
                 pass_fds=(lock.fileno(),), capture_output=True)
        if proc.returncode:
            text = "Codex 未完成，保留原事项"
            for row in proc.stdout.splitlines():
                try:
                    event = json.loads(row)
                except ValueError:
                    continue
                if not isinstance(event, dict) or event.get("type") != "turn.failed":
                    continue
                error = event.get("error")
                reset = error.get("resets_at") if isinstance(error, dict) else None
                if type(reset) is int and error.get("code") == "usage_limit_reached" and reset > time.time():
                    replace_file(cursor, json.dumps(dict(old, seen=mark, next=reset, attempt=work.name)))
                    text = time.strftime("Codex 额度已尽，%m-%d %H:%M %Z 再试", time.localtime(reset))
            add("异常", text, text + time.strftime("%F"), root=root)
            return
        out = json.loads(result.read_text())
        if type(out["next"]) is not int or out["next"] < 0 or not out["checkpoint"].strip():
            raise ValueError("原接续点保留")
        replace_file(cursor, json.dumps(dict(out, seen=mark, last=work.name), ensure_ascii=False))


if __name__ == "__main__":
    tick()
