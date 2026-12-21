"""用原派工库中的受信登记开展独立研究，不能发布、审查或交易。"""

import fcntl
from hashlib import file_digest
import json
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

from ops.review.instructions import verify_instructions
from . import Outcome, ResearchDeferred, Unavailable, _digest, _note
from .child import observe_state
from .receipts import _unique
from .versions import Proof, Registry

_PATH = re.compile(r"ops/research/(?:r[0-9]{3}/(?:evidence|registration)|R[0-9]{3}-evidence)\.md")
_FIELDS = ("baseline", "hypothesis", "refutation", "decision", "sample")
_FLAGS = ("-p", "--model", "opus", "--effort", "high", "--no-session-persistence",
          "--no-chrome", "--strict-mcp-config", "--disable-slash-commands", "--restricted",
          "--setting-sources", "", "--append-system-prompt-file", "AGENTS.md",
          "--permission-mode", "dontAsk", "--output-format", "stream-json", "--verbose",
          "--safe-mode", "--tools", "Read", "--allowedTools")


def _require(value):
    if not value:
        raise ResearchDeferred()


def task_key(relative, evidence_sha256, order, agents):
    """在独立核准提交者和材料之后，用既有登记摘要构造稳定操作号。"""
    _require(_PATH.fullmatch(relative))
    _require(all(re.fullmatch("[a-f0-9]{64}", v) for v in (evidence_sha256, order, agents)))
    return "junshi.v1." + _digest(json.dumps([relative, evidence_sha256, order, agents]).encode())


def research_key(files, order, agents):
    """调用者先核准来源，再以材料相对路径和内容摘要投递既有 research 事件。"""
    _require(isinstance(files, dict) and files and all(
        isinstance(v, str) and re.fullmatch("[a-f0-9]{64}", v)
        for v in (order, agents, *files.values())))
    return "junshi.v2." + _digest(json.dumps([files, order, agents], sort_keys=True).encode())


def _materials(ctx, state, root, key, files):
    from .local import registered_topics, RESEARCH_TOPICS
    _require(verify_instructions(root) == {
        "Dajiangjun.md": ctx.snapshot["order"], "AGENTS.md": ctx.snapshot["agents"]})
    _require(research_key(files, ctx.snapshot["order"], ctx.snapshot["agents"]) == key)
    topics = set(registered_topics(state)).union(RESEARCH_TOPICS)
    approved = {}
    for relative, sha in files.items():
        p = Path(relative)
        _require(str(p) == relative and not p.is_absolute() and ".." not in p.parts)
        if p.parts[:1] == ("research",):
            _require(len(p.parts) >= 3 and p.parts[1] in topics
                     and f"research/{p.parts[1]}/registration.md" in files)
            path = state / p
        else:
            _require(p.parts[:2] == ("ops", "research"))
            path = root / p
        _require(path.resolve(strict=True) == path and path.is_file())
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            _require(info.st_uid == os.getuid() and not info.st_mode & 0o022 and info.st_nlink == 1
                     and info.st_size and file_digest(stream, "sha256").hexdigest() == sha)
        approved[path] = relative
    return approved


def _last(db, event):
    return db.execute("SELECT round_id,result FROM junshi_results WHERE event_id=? "
                      "ORDER BY rowid DESC LIMIT 1", (event.id,)).fetchone()


def select(db, events, signals, approval, *, first_formal_only=False):
    """不核销未满足条件的任务。已有未决尝试时，须另行核准该次没有有效结果。"""
    if (not isinstance(approval, dict) or approval.get("enabled") is not True
            or any(signals.get(k) != "subscription" for k in ("codex", "claude"))):
        return ()
    held = db.execute("SELECT 1 FROM hold WHERE topic='claude_quota'").fetchone()
    eligible = []
    for event in events:
        if event.kind != "research":
            continue
        if event.key.startswith("junshi.v2."):
            tasks = approval.get("tasks")
            job = tasks.get(event.key) if isinstance(tasks, dict) else None
            if not isinstance(job, dict):
                continue
        elif not first_formal_only and event.key == approval.get("key"):
            job = approval
        else:
            continue
        prev = _last(db, event)
        if held and (not prev or prev["result"] is None):
            continue
        if (not prev or prev["result"] is not None
                or job.get("confirmed_no_result_for") == prev["round_id"]):
            # 尚未发出的某题预检一直失败时，先让其他题推进。
            attempts, = db.execute("SELECT count(*) FROM attempts WHERE event_id=?", (event.id,)).fetchone()
            if not first_formal_only or not attempts:
                eligible.append((attempts, event.id, event))
    return (min(eligible)[2],) if eligible else ()


def _writer(ctx, state, event):
    ctx._check()
    lock = state / "writer.lock"
    _require(not lock.is_symlink() and os.path.samestat(os.fstat(ctx.lock_fd), lock.stat()))
    # 只检查已有独占锁，不把失效上下文重新升级为写入者。
    with lock.open("rb") as probe:
        try:
            fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise ResearchDeferred()
    _require(ctx._db.execute(
        "SELECT 1 FROM rounds r JOIN attempts a ON r.id=a.round_id JOIN events e ON e.id=a.event_id "
        "WHERE r.id=? AND r.owner=? AND r.state='running' AND e.id=? AND e.key=? "
        "AND e.kind='research' AND e.done_by IS NULL",
        (ctx.round_id, os.getpid(), event.id, event.key)).fetchone() and not ctx.pending)


def _source(ctx, root, relative, key):
    verified = verify_instructions(root)
    _require(verified == {"Dajiangjun.md": ctx.snapshot["order"], "AGENTS.md": ctx.snapshot["agents"]})
    # 先验证相对路径，只有预先受控的单个项目文件才允许进入 Read。
    _require(_PATH.fullmatch(relative))
    path = root / relative
    _require(path.resolve(strict=True) == path and path.is_file()
             and path.stat().st_nlink == 1 and 0 < path.stat().st_size <= 65536)
    _require(task_key(relative, _digest(path.read_bytes()), ctx.snapshot["order"],
                      ctx.snapshot["agents"]) == key)
    return path


def _answer(data, formal=False):
    _require(type(data) is dict and set(data) == set(_FIELDS))
    for text in data.values():
        _require(type(text) is str and text.strip())
        if formal:
            # 私有研究正文与公开摘要分开。比较符、文件路径均是可复核的研究内容。
            _require(not any(c in text for c in "\r\n\0"))
        else:
            _require(len(text) <= 400 and _note(text))
    return data


def _check_quota(stream):
    """只认 CLI 顶层限额拒绝。非零退出或其他行解析失败也不丢掉已收到的拒绝。"""
    stream.seek(0)
    for line in stream:
        try:
            item = json.loads(line, object_pairs_hook=_unique)
        except (ValueError, RecursionError):
            continue
        if isinstance(item, dict) and item.get("type") == "rate_limit_event":
            info = item.get("rate_limit_info")
            if isinstance(info, dict) and info.get("status") == "rejected":
                raise Unavailable("quota", "claude_quota")


def _result(stream, root, source, usage=None):
    stream.seek(0)
    formal = usage is not None
    if not formal:
        _require(len(stream.read(2_000_001)) <= 2_000_000)
        stream.seek(0)
    calls, read, initialized, reply = {}, set(), False, None
    for line in stream:
        item = json.loads(line, object_pairs_hook=_unique)
        denials = item.get("permission_denials", [])
        _require(item.get("is_error", False) is False and isinstance(denials, list))
        if formal and denials:
            # 受拒的操作不再执行。保留本机答复与受阻标记，不把它当作已验证计算。
            usage["restricted"] = True
        if not formal:
            _require(reply is None and not denials)
        kind = item["type"]
        if not initialized or formal and kind == "system" and item.get("subtype") == "init":
            reply = None
            _require(kind == "system" and item["subtype"] == "init" and item["cwd"] == str(root)
                     and item["apiKeySource"] == "none" and item["mcp_servers"] == [])
            tools = item["tools"]
            _require(isinstance(tools, list) and (formal or tools == ["Read"]))
            initialized = True
        elif kind in ("assistant", "user"):
            for part in item["message"]["content"]:
                if kind == "user":
                    if formal and part["type"] == "text":
                        continue
                    token = part["tool_use_id"]
                    _require(part["type"] == "tool_result" and token in calls and token not in read)
                    name, material = calls[token]
                    if part.get("is_error", False) is not False:
                        _require(formal and part["is_error"] is True)
                        usage.setdefault("failed_tools", []).append(name)
                    elif formal and name == "Read":
                        if material:
                            usage["reads"].append(material)
                        else:
                            usage["other_reads"] = usage.get("other_reads", 0) + 1
                    read.add(token)
                elif part["type"] == "tool_use":
                    token = part["id"]
                    data = part["input"]
                    if formal:
                        name = part["name"]
                        _require(isinstance(token, str) and token and token not in calls and name in tools)
                        # 只记已核准的材料名。辅助检索和计算不作登记材料的读取凭证。
                        path = (root / data["file_path"]).resolve() if name == "Read" else None
                        calls[token] = (name, source.get(path))
                        usage["tools"].append(name)
                        continue
                    relative = str(source.relative_to(root))
                    _require(part["name"] == "Read" and isinstance(token, str) and token
                             and not calls and (set(data) == {"file_path"} or (
                                 set(data) == {"file_path", "allow_large"}
                                 and type(data["allow_large"]) is bool))
                             and data["file_path"] in (str(source), relative, "./" + relative))
                    calls[token] = ("Read", relative)
                else:
                    _require(part["type"] in ("text", "thinking", "redacted_thinking"))
        elif kind == "rate_limit_event":
            _require(item["rate_limit_info"]["status"] in ("allowed", "allowed_warning"))
        elif kind == "system" and (formal or item.get("subtype") == "thinking_tokens"):
            continue
        else:
            _require(kind == "result" and item["subtype"] == "success" and item["is_error"] is False
                     and isinstance(item["permission_denials"], list) and calls and calls.keys() == read)
            # Claude Code 的结构化答复单独返回。不能把说明文字或残缺字段当研究结果。
            payload = (item["structured_output"] if formal and "structured_output" in item
                       else json.loads(item["result"], object_pairs_hook=_unique))
            reply = _answer(payload, formal)
    _require(reply is not None)
    return reply


def research_worker(ctx, state, root, env, cfg, run):
    from ops.host import checked_path, env_for, login
    (event,) = ctx.events
    _writer(ctx, state, event)
    approval = cfg.get("junshi_research")
    _require(select(ctx._db, ctx.events, run["account"], approval) == (event,))
    formal = event.key.startswith("junshi.v2.")
    resume = event.key if formal else None
    previous = _last(ctx._db, event)
    if previous is not None and previous["result"] is not None:
        saved = json.loads(previous["result"], object_pairs_hook=_unique)
        _require(saved["key"] == event.key and saved["mode"] == "research")
        _answer(saved["reply"], formal)
        return Outcome("原登记已有独立研究回执，按原材料保留，未重复调用。", resume=resume)
    try:
        gap = cfg["observed_round_seconds"]
        _require(type(gap) in (int, float) and math.isfinite(gap) and gap > 0
                 and cfg["local_continuation"] is True and cfg["auto_topup_off"] is True
                 and run["uid"] == os.getuid() and env == env_for(state))
        candidate = Registry(state).current("claude")
        if formal:
            files = approval["tasks"][event.key]["files"]
            source = _materials(ctx, state, root, event.key, files)
            proof = approval.get("proof", {})
            _require(approval.get("overage_off", proof.get("overage_off")) is True
                     and proof.get("overage_off", True) is True)
            identity = approval.get("identity_sha256") or proof.get("identity_sha256")
            _require(isinstance(identity, str) and re.fullmatch("[a-f0-9]{64}", identity))
        else:
            relative = approval["path"]
            source = _source(ctx, root, relative, event.key)
            proof = Proof(**approval["proof"])
            _require(type(approval["valid_until"]) is int and approval["valid_until"] > time.time()
                     and proof.passed(candidate))
            identity = proof.identity_sha256
        _require(login(state, "claude", env, identity=identity) == "subscription")
        tool = checked_path(state, "claude")
        _require(tool == state / candidate.path and Registry(state).current("claude") == candidate)
        if formal:
            cmd = [str(tool), "-p", "--model", "opus", "--effort", "high",
                   "--no-session-persistence", "--append-system-prompt-file", "AGENTS.md",
                   "--strict-mcp-config", "--output-format", "stream-json", "--verbose",
                   "--json-schema", json.dumps({
                       "type": "object", "additionalProperties": False, "required": _FIELDS,
                       "properties": {k: {"type": "string", "minLength": 1} for k in _FIELDS},
                   })]
            for folder in sorted({state / Path(p).parts[0] / Path(p).parts[1] for p in files
                                  if p.startswith("research/")}):
                cmd.extend(["--add-dir", str(folder)])
            prompt = ("按本次受信登记开展独立研究与反证。按需检索、反复核实材料、计算和验证。"
                      "只使用本轮核准材料、两份共同指令与自己的计算产物，不读取外人内容、登录丞相、访问凭据、交易、发布或代审。"
                      "只用已获准的操作。某项被拒时停止该项，在结论中注明限制，不重试或改道。不要输出凭据、账户资料。报告实际计算、反例和未证实之处。本轮材料为 "
                      + json.dumps([str(p) for p in source], ensure_ascii=False) + "。")
            usage = dict(reads=[], tools=[], files=files)
        else:
            cmd = [str(tool), *_FLAGS, f"Read(./{relative})"]
            prompt = f"仅用 Read 一次完整读取 {source}。只做独立研究，不调用其他工具。"
            usage = dict(reads=[relative], tools=["Read"])
        prompt += ("针对证据提出可证伪的新假设和反例，说明基线、可推翻的条件、会改变的决定与"
                   "新独立样本需求。不得复用已参与筛选的数据作验证。仅返回 JSON，字段为 "
                   + "、".join(_FIELDS) + "，每项为非空中文单行。" + ("" if formal else "最多四百字。"))
        with tempfile.TemporaryFile(dir=state) as request, tempfile.TemporaryFile(dir=state) as stream:
            request.write(prompt.encode())
            request.seek(0)
            _writer(ctx, state, event)
            if formal:
                _materials(ctx, state, root, event.key, files)
            else:
                _require(approval["valid_until"] > time.time())
            # 预检未过仍可续做。启动前须先提交意图，跨过此处后中断也不得自动重发。
            with ctx._db:
                ctx._db.execute("INSERT INTO junshi_results(round_id,event_id) VALUES(?,?)",
                                (ctx.round_id, event.id))
            run["model"] = True
            code = ctx.run_ai(cmd, stdin=request, stdout=stream, stderr=subprocess.DEVNULL,
                              cwd=root, env=env, observe=observe_state, measured_gap=gap, poll=gap/8)
            _check_quota(stream)
            _require(code == 0)
            reply = _result(stream, root, source, usage if formal else None)
        _writer(ctx, state, event)
        if formal:
            _materials(ctx, state, root, event.key, files)
        else:
            _source(ctx, root, relative, event.key)
        result = json.dumps(dict(key=event.key, mode="research", version=candidate.sha256,
                                 order=ctx.snapshot["order"], agents=ctx.snapshot["agents"],
                                 reply=reply, **usage),
                            ensure_ascii=False, sort_keys=True)
        with ctx._db:
            _require(ctx._db.execute("UPDATE junshi_results SET result=? WHERE round_id=? "
                                     "AND result IS NULL", (result, ctx.round_id)).rowcount == 1)
        if usage.get("restricted"):
            return Outcome("军师仅交回部分研究，工具授权受阻。大将军核对缺项，受拒部分未验收。", resume=resume)
        return Outcome("军师独立研究已保存，待大将军核对假设、反例和新增样本要求。", resume=resume)
    except (KeyError, TypeError, ValueError, AttributeError, OSError, subprocess.SubprocessError):
        raise ResearchDeferred() from None
