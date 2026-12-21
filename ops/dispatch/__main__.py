import fcntl, json, os, subprocess, time, uuid
from pathlib import Path
from ops.board import STATE, add, daily, replace_file

def tick(state=STATE):
    with (state / "writer.lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return
        cursor, wake = state / "next.json", state / "wake"
        old = json.loads(cursor.read_text()) if cursor.exists() else {}
        root = Path(json.loads((state / "host.json").read_text())["root"])
        queue, stop = old.get("research", []), old.get("stop", "")
        with (root / ".board.lock").open("ab") as board:
            fcntl.flock(board, fcntl.LOCK_EX)
            try: daily(root)
            except (OSError, ValueError, TypeError, KeyError, AttributeError): print("看板统计待核", flush=True)
            mark = wake.stat().st_mtime_ns if wake.exists() else 0
        due = 0 < old.get("next", 0) <= time.time()
        if mark == old.get("seen", 0) and not due:
            if stop == "20%全停" or (old.get("next") and (stop == "Codex额度用尽" or stop == "本人验证" and not queue)): return
        work = state / "online" / uuid.uuid4().hex
        work.mkdir(mode=0o700, parents=True)
        schema, result = work / "schema.json", work / "result.json"
        props = {"next": {"type": "integer"}, "checkpoint": {"type": "string"},
                 "research": {"type":"array","items":{"type":"string"}},
                 "stop": {"type":"string","enum":["","本人验证","20%全停"]}}
        schema.write_text(json.dumps(dict(type="object", properties=props, required=list(props), additionalProperties=False)))
        replace_file(cursor, json.dumps(dict(old, attempt=work.name), ensure_ascii=False))
        prompt = f"""大将军，继承写锁，按 main 的 AGENTS.md、Dajiangjun.md 和明山最新持续令施工，不设终点。
先读原看板、{state} 下的阶段验收.md、next.json、receipts.jsonl 和上一轮 {old.get('attempt') or old.get('last')}。资金异常优先，未回执先核远端，不重复发送。证据存 {work}。
研究队列：{queue or '从全成本损益主动出题'}。有题即做，独验、PR、合并和运维按需并行，用订阅 claude -p 调军师独立研究和审查，不代签。按登记.json 的原生复核执行。按日本日期更新登记与阶段验收，持 .board.lock 更新项目看板，保留第五行自动统计与待办，按日归档。research 返回全部可做未结题与下一题，checkpoint 写结果和下一步。正常 stop 为空且 next=1，整轮暂停 next 写复查 Unix 秒，全停写 0。"""
        env = {k: os.environ[k] for k in ("HOME","USER","LOGNAME","PATH","LANG","TMPDIR") if k in os.environ}
        proc = subprocess.run(["codex", "-a", "never", "exec", "--ephemeral", "--ignore-user-config",
                 "--sandbox", "workspace-write", "-c", "sandbox_workspace_write.network_access=true",
                 "--add-dir", str(state), "-C", str(root), "--output-schema", str(schema),
                 "-o", str(result), "--json", "-"], input=prompt, text=True, cwd=root, env=env,
                 pass_fds=(lock.fileno(),), capture_output=True)
        if proc.returncode:
            text = "Codex 未完成，保留原事项"
            for row in proc.stdout.splitlines():
                try: event = json.loads(row)
                except ValueError: continue
                error = event.get("error") if isinstance(event, dict) and event.get("type") == "turn.failed" else None
                reset = error.get("resets_at") if isinstance(error, dict) else None
                if type(reset) is int and error.get("code") == "usage_limit_reached" and reset > time.time():
                    replace_file(cursor, json.dumps(dict(old, seen=mark, stop="Codex额度用尽", next=reset, attempt=work.name)))
                    text = time.strftime("Codex 额度已尽，%m-%d %H:%M %Z 再试", time.localtime(reset))
            add("异常", text, text + time.strftime("%F"), root=root)
            return
        out = json.loads(result.read_text())
        if type(out["next"]) is not int or out["next"] < 0 or not out["checkpoint"].strip():
            raise ValueError("原接续点保留")
        if out["stop"]: add("暂停", out["stop"], "pause-"+work.name, root=root)
        replace_file(cursor, json.dumps(dict(out, seen=mark, last=work.name), ensure_ascii=False))
if __name__ == "__main__": tick()
