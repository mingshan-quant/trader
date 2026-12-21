"""launchd 每分钟核对原 next.json。research 是可做的研究，复查条件保留在阶段验收。"""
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
        queue, stop = old.get("research", []), old.get("stop", "")
        with (root / ".board.lock").open("ab") as board:
            fcntl.flock(board, fcntl.LOCK_SH)
            mark = wake.stat().st_mtime_ns if wake.exists() else 0
        due = 0 < old.get("next", 0) <= time.time()
        if mark == old.get("seen", 0) and not due:
            if stop == "20%全停" or (old.get("next") and (stop == "Codex额度用尽" or stop == "本人验证" and not queue)): return
        work = state / "online" / uuid4().hex
        work.mkdir(mode=0o700, parents=True)
        schema, result = work / "schema.json", work / "result.json"
        props = {"next": {"type": "integer"}, "checkpoint": {"type": "string"},
                 "research": {"type":"array","items":{"type":"string"}},
                 "stop": {"type":"string","enum":["","本人验证","20%全停"]}}
        schema.write_text(json.dumps(dict(type="object", properties=props, required=list(props), additionalProperties=False)))
        replace_file(cursor, json.dumps(dict(old, attempt=work.name), ensure_ascii=False))
        prompt = f"""大将军，继承写锁，按 main 的 AGENTS.md、Dajiangjun.md 和明山最新持续令施工，不设终点。
先读明山看板、{state} 下的阶段验收.md、next.json、receipts.jsonl 和上一轮 {old.get('attempt') or old.get('last')}。
先处理资金异常，中断和未回执动作先核远端，不重复发送。仅处理明山和两个登记 App 的任务。
研究队列：{queue or '从全成本损益提出不同机制的新题，先登记再实测'}。有题立即做，等待的另记恢复条件，空队列主动出题。
实际做独验、PR、合并和运维，按需用订阅 claude -p 调军师独立研究、审查，不代签。只按 main 部署、读回、报差异。
证据存 {work}。持 .board.lock 重读后更新原看板首页并按日归档，保留事件标记。每轮按收尾时日本日期核研究登记和当日回执，首页写今日独验总数、各类别独验数和过第二项数。按候选首次独验结论去重，否定也计，开发与复跑不计，跨日归零，无记录和已核零项分开。同步阶段验收的复查和唤醒条件。
比较已结束的可比日同类通过率，仍升则次日加倍并行推进，不升先校方向，不能以调参复跑扩量。research 保留所有可做未结题并补下一题，checkpoint 写结果和下一步。正常 stop 为空、next 为 1，局部等待继续做其他题。
只有平台强制本人验证、20%全停导致整体暂停才填 stop，原因写看板。本人验证写下次复查 Unix 秒，全停等明山填0，绝不自行解锁。军师额度不足只记看板与重置时间，继续独立工作。"""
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
if __name__ == "__main__":
    tick()
