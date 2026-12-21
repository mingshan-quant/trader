"""单写者续做。正式任务按共同指令工作，交接演练与独立研究各自核验。"""
import hashlib
from contextlib import nullcontext
from dataclasses import replace
import json
import math
import os
import re
import signal
import stat
from pathlib import Path
import subprocess
import tempfile
import time
from uuid import uuid4

from ops.board import progress_summary
from ops.handoff import verify as verify_handoff
from ops.review.instructions import verify_instructions
from .child import observe_state
from . import Outcome, Unavailable, Wait
from .versions import Registry
from .subscription import readback, eligible

# 旧题允许在目录建立前登记等待。其余题目必须有同一运行身份的本机登记。
RESEARCH_TOPICS = ("r002", "r003", "r004", "r005", "r006")

SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "summary": {"type": "string"},
        "status": {"type": "string", "enum": ["done", "continue", "wait"]},
        "topic": {"type": "string", "enum": ["none","claude","app_files","verification",*RESEARCH_TOPICS]},
    },
    "required": ["summary","status","topic"]
}
TRIGGERS = frozenset(("claude", "app_files", "verification", *RESEARCH_TOPICS, "codex", "quota"))


def new_research_topic(name):
    """兼容派工库的本地编号长度。旧题维持原有登记与期限。"""
    return (name not in RESEARCH_TOPICS and len(name) <= 160 and
            re.fullmatch(r"r(?:00[2-9]|0[1-9][0-9]|[1-9][0-9]{2,})[a-z]?", name) is not None)


def registered_topics(state):
    """只看研究根目录下的直接登记。正文不注入模型，不赋予任何额外权限。"""
    base = state / "research"
    if base.is_symlink():
        raise ValueError("研究目录不可重定向")
    if not base.is_dir():
        return ()
    def trusted(info):
        return info.st_uid == os.getuid() and not info.st_mode & 0o022

    def valid_file(path, *, required=False):
        try:
            info = path.lstat()
        except FileNotFoundError:
            return not required
        if (not stat.S_ISREG(info.st_mode) or not trusted(info)
                or info.st_nlink != 1 or not os.access(path, os.R_OK)):
            return False
        if required:
            with path.open("rb") as stream:
                return any(chunk.strip() for chunk in iter(lambda: stream.read(4096), b""))
        return True

    if not trusted(base.stat()):
        return ()
    accepted = []
    for folder in base.iterdir():
        name = folder.name
        if not new_research_topic(name):
            continue
        try:
            info = folder.lstat()
            if not stat.S_ISDIR(info.st_mode) or not trusted(info):
                continue
            if (valid_file(folder / "registration.md", required=True)
                    and valid_file(folder / "review.json")
                    and valid_file(folder / "archive-index.json")):
                accepted.append(name)
        except OSError:
            # 局部文件暂时不可读时，不能凭缺失核销或重新触发该题。
            continue
    return tuple(sorted(accepted))


def response_schema(topics, registered=()):
    schema = SCHEMA
    if registered:
        field = SCHEMA["properties"]["topic"]
        expanded = {**field, "enum":[*field["enum"], *registered]}
        schema = {**SCHEMA, "properties":{**SCHEMA["properties"], "topic":expanded}}
    if not topics:
        return schema
    resolutions = {
        "type":"object", "additionalProperties":False,
        "properties":{t: {"type":"string", "enum":["done","wait"]} for t in topics},
        "required":sorted(topics),
    }
    return {**schema, "properties":{**schema["properties"], "resolutions":resolutions},
            "required":[*SCHEMA["required"],"resolutions"]}


def args(tool, root, *, online_state=None):
    cmd = [tool,'-a','never','exec','--ephemeral','--ignore-user-config','--disable','memories',
            '-m','gpt-6.3-astra','-c','model_reasoning_effort="persistent"',
            '-c','check_for_update_on_startup=false','--sandbox','workspace-write',
            '--color','never','-C',str(root)]
    if online_state is not None:
        cmd += ["-c", "sandbox_workspace_write.network_access=true",
                "--add-dir", str(online_state)]
    return cmd


def receipt_progress(state, offset, identity):
    """有本轮可核对的成对回执时，纯远端进展也可以产生续做事件。"""
    journal = state / "receipts.jsonl"
    if not journal.exists():
        return {}
    intents, settled = set(), {}
    with journal.open("rb") as stream:
        stream.seek(offset)
        for line in stream:
            row = json.loads(line)
            if row.get("round") != identity or row.get("target") not in ("github", "chengxiang"):
                continue
            key = (row["target"], row["action"])
            if row["state"] == "intent":
                intents.add(key)
            elif row["state"] in ("verified", "verified-by-readback") and key in intents:
                proof = row.get("proof")
                if isinstance(proof, str) and re.fullmatch("[0-9a-f]{64}", proof):
                    settled[key] = proof
    return settled


def change_id(root, *, state=None):
    return _changes(root, state)[1]


def _changes(root, state):
    h=hashlib.sha256()
    for tree in ("ops","tests","user_data",".github"):
        for p in sorted((root/tree).rglob("*")):
            if not p.is_file() or p.is_symlink() or p.suffix not in (
                    ".py",".md",".yml",".toml",".sql",".txt",".lock",".json"):
                continue
            h.update(str(p.relative_to(root)).encode()+b"\0")
            h.update(hashlib.sha256(p.read_bytes()).digest())
    project = h.hexdigest()
    # 本机结论、清单和指标不入库。只按本机研究材料内容判断，日志和时间戳不算进展。
    if state is not None:
        base = state / "research"
        for topic in (*RESEARCH_TOPICS, *registered_topics(state)):
            folder = base / topic
            if folder.is_symlink():
                continue
            for here, dirs, names in os.walk(folder):
                dirs[:] = sorted(set(dirs) - {"data", "raw", "logs", "models", "tmp"})
                for name in sorted(names):
                    p = Path(here) / name
                    if (p.suffix.lower() not in (".md", ".json", ".csv", ".sha256", ".jsonl")
                            or p.is_symlink() or not p.is_file()):
                        continue
                    with p.open("rb") as stream:
                        h.update(str(p.relative_to(base)).encode()+b"\0")
                        h.update(hashlib.file_digest(stream, "sha256").digest())
    return project, h.hexdigest()


def research_work(db, event, *, finishing=None):
    """仅纯研究可以让路。回执本身先核，核完后的研究进展才可传给下一轮。"""
    if event.kind not in ("resume", "wake") or db.execute(
            "SELECT 1 FROM attempts WHERE event_id=? AND round_id IS NOT ? LIMIT 1",
            (event.id, finishing)).fetchone():
        return False
    if event.kind == "wake":
        return new_research_topic(event.key.rsplit(".", 1)[0])
    if finishing and event.key.startswith("junshi.v2."):
        return db.execute("SELECT 1 FROM events e JOIN junshi_results j ON j.event_id=e.id "
                          "WHERE e.kind='research' AND e.key=? AND e.done_by IS NOT NULL "
                          "AND j.result IS NOT NULL", (event.key,)).fetchone() is not None
    return db.execute("SELECT 1 FROM research_continuations WHERE event=?",
                      (event.id,)).fetchone() is not None


def invoke(ctx, cmd, prompt, env, root, state, cfg):
    """仅监护当前订阅会话。普通等待和长任务无截止时间，不持久保存原始输出。"""
    gap = cfg.get("observed_round_seconds")
    if type(gap) not in (int, float) or not math.isfinite(gap) or gap <= 0:
        raise Unavailable("permission","verification")
    with tempfile.TemporaryFile(dir=state) as request, tempfile.TemporaryFile(dir=state) as errors:
        request.write(prompt.encode())
        request.seek(0)
        code = ctx.run_ai(cmd, stdin=request, stdout=subprocess.DEVNULL, stderr=errors,
                          cwd=root, env=env, observe=observe_state, measured_gap=gap, poll=gap/8)
        if code:
            errors.seek(0)
            error=errors.read().lower()
            if any(s in error for s in (b"usage limit",b"quota exceeded",b"credits exhausted")):
                raise Unavailable("quota","quota")
            if any(s in error for s in (b"not logged in",b"unauthorized",b"token expired")):
                raise Unavailable("auth","codex")
            # 仅直接子进程明确被信号终止且无任何返回材料时允许复核。
            # 正退出码、平台提示或已有输出都不能据此重试。
            if code in (-signal.SIGTERM, -signal.SIGKILL) and not error:
                result = Path(cmd[cmd.index("-o")+1])
                if not result.is_symlink() and not result.exists():
                    raise Unavailable("interruption","verification")
            raise Unavailable("permission","verification")


def complete(response, before, after, recheck, *, triggered=None, verified_handoff_id=None, root=None, registered=()):
    triggered = triggered or {}
    if not isinstance(response,dict):
        raise ValueError("缺少结构化回执")
    explicit = "resolutions" in response
    required = set(SCHEMA["required"])
    if explicit:
        required.add("resolutions")
    if set(response)!=required:
        raise ValueError("缺少结构化回执")
    summary, topic, status=(response[k] for k in ("summary","topic","status"))
    summary = progress_summary(summary, root=root)
    if explicit:
        results=response["resolutions"]
        if (not triggered or not isinstance(results,dict) or set(results)!=set(triggered)
                or any(v not in ("done","wait") for v in results.values())):
            raise ValueError("本轮等待事项缺少逐项结果")
        waits={t:triggered[t] for t,decision in results.items() if decision=="wait"}
    else:
        # 旧回执只有一个 topic。待续或仍在等时，不能把未提及的另一项当作已核准。
        waits={} if status=="done" else dict(triggered)
    if topic!="none":
        if (topic not in response_schema((), registered)["properties"]["topic"]["enum"] or status!="wait"
                or (topic in triggered and topic not in waits)):
            raise ValueError("唤醒条件无效")
        if topic not in waits:
            waits[topic]=Wait(topic,time.time()+recheck,recheck)
    if status=="continue" and verified_handoff_id is not None:
        # 同一交接只登记一次。下一轮是普通 resume，不能沿用首轮读写证明。
        return Outcome(summary,resume=f"handoff-{verified_handoff_id}",waits=tuple(waits.values()))
    if status=="continue" and before!=after:
        return Outcome(summary,resume="checkpoint-"+after,waits=tuple(waits.values()))
    if (status=="done" and not waits) or (status=="wait" and waits and (explicit or topic!="none")):
        return Outcome(summary,waits=tuple(waits.values()))
    raise ValueError("缺少可核准进度")


def online_prompt(state, ctx):
    ids = "、".join(str(e.id) for e in ctx.events)
    held = ctx._db.execute("SELECT baseline FROM hold WHERE topic='claude_quota'").fetchone()
    scope = (f"军师额度受限，停止调用军师，不合并。核准平台已恢复额度后，在 junshi_research.confirmed_quota_restored_for 登记 {held[0]}，交原入口复核。"
             if held else "可调用本机 junshi 独立研究和独立审查、按受审提交及双来源检查合并。")
    return f"""按权限完成登记任务。状态目录为 {state}，本轮事件行号为 {ids}，先按编号核对派工库，研究题看 research 下相应登记。核对旧结果，不消费外部正文。
可开展研究和原生验证、通过大将军自己的 App 建分支并发起 PR、按原登记运维丞相。{scope}只用核准身份和订阅。不代签，军师不合并、不登录丞相。仅通过现有工具使用授权，不输出凭据。
研究新题或材料修订需要军师独立研究时，把受信的相对路径和摘要登记到 junshi_research.tasks，包含分题的 registration.md。以 ops.dispatch.junshi.research_key(files, order, agents) 为键登记 files 并投递 research 事件。旧键先查 junshi_results，调用结果不明不重发。接到续做先查 junshi_results。verify-junshi- 加轮次号只核查旧调用，不重发。restricted 答复只可用已证部分，受拒项停止。核对证据版本，按反例续做。
每次远端动作按相同的 round、target、action 在状态目录 receipts.jsonl 同步写入 intent，原子留存本机脱敏结果，以 SHA256 作 proof 追加 verified。round 用 {ctx.round_id}，target 为 github 或 chengxiang。同一事项先按 attempts 找到旧轮次，核对原 actions 和 receipts.jsonl。已生效的复用，结果不明只读不重发。
合并前通过原审查门禁后，用 ops.dispatch.github_merge.merge_key 生成稳定键作为 action。生成私有 pre-merge.json，含 round、action、key（同 action）、at（Unix 秒）、observed（同次 PR 读回的必要字段）与 review（受审提交.证据摘要.版本）。计算其 SHA256 为 pre_sha256。先在状态目录 online/{ctx.round_id}/<pre_sha256>/pre-merge.json 同步保存，再将相同 at 和 pre_sha256 写入本次合并 intent。两者落盘后才可按核准的 SHA 合并。处理完并保存可复核结论或唤醒条件后才可核销。"""


def local_worker(state, root, env, cfg, run):
    def handle(ctx):
        research = len(ctx.events) == 1 and ctx.events[0].kind == "research"
        if not research and any(e.kind not in {"interrupt","nudge","resume","wake","due","handoff","risk","review","commit"}
                                for e in ctx.events):
            raise Unavailable("permission","verification")
        triggers=[(e.kind,e.key.rsplit(".",1)[0]) for e in ctx.events if e.kind in {"due","wake"}]
        topics=sorted(t for _,t in triggers)
        registered = registered_topics(state)
        if not set(topics)<=TRIGGERS.union(registered) or (topics and topics!=sorted(ctx.triggered_waits())):
            raise Unavailable("permission","verification")
        if run["account"].get("codex")!="subscription":
            raise Unavailable("auth","codex")
        try:
            verify_handoff(state,ctx,root)
            instructions = verify_instructions(root)
            if (instructions["AGENTS.md"] != ctx.snapshot["agents"]
                    or instructions["Dajiangjun.md"] != ctx.snapshot["order"]):
                raise Unavailable("permission","verification")
            tool=Registry(state).resolve('codex')
            proof=json.loads((state/"probe.json").read_text())
            if (not cfg.get("auto_topup_off") or proof.get("uid")!=run["uid"]
                    or proof.get("code")!=0 or proof.get("wrote") is not True
                    or cfg["verified_codex"]!=Registry(state).current("codex").sha256):
                raise Unavailable("permission","verification")
            for doc in ("goal.md","acceptance.md"):
                if not (state/doc).read_text().strip():
                    raise Unavailable("permission","verification")
        except (OSError,KeyError,ValueError):
            raise Unavailable("version","verification") from None
        if ctx.pending:
            raise Unavailable("permission","verification")
        if research:
            from .junshi import research_worker
            return research_worker(ctx, state, root, env, cfg, run)
        used=eligible(*readback(tool,env),cfg)
        run["used_percent"]=used
        if used>=cfg["warn_at"]:
            from ops.board import add
            add("异常",f"Codex 已用订阅额度 {used}%，留意后续续做。",f"quota-{run['at']//86400}",root=root)
        journal = state / "receipts.jsonl"
        offset = journal.stat().st_size if journal.exists() else 0
        project, before = _changes(root, state)
        ctx.checkpoint("已核对本轮身份、施工令、目标、未完验收与上一轮状态，按共同指令续做。")
        handoff=next((e for e in ctx.events if e.kind=="handoff"),None)
        continuation=("首次接手只核对交接和验证读写，不改源码。确有可立即执行的本机下一步时，"
                      "在摘要中写明该步骤，返回 continue、topic 为 none，登记一次续做。"
                      if handoff else
                      "有可做的下一步时继续实作。源码、配置或远端回执有进展，或仅在状态目录 research 下取得分题研究进展且仍有可执行事项时，返回 continue。")
        prompt=f"""明山授权的常态续做，轮次 {ctx.round_id}，继承现有写入权，结束即交回。
最近施工登记 {ctx.snapshot.get("desktop","无登记")}。上次后台轮次终态 {(ctx.previous or {}).get("state","首次")}。
事件类型 {','.join(e.kind for e in ctx.events)}。先读 AGENTS.md、Dajiangjun.md、本机明山看板和下方未完验收，再查已有结果。
本次触发的登记事项 {','.join(kind+":"+name for kind,name in triggers) or "无"}。Claude 订阅状态 {run["account"].get("claude")}，本机应用文件存在性 {run.get("app_files",{})}，文件存在不等于通过身份核实。
{"请核对接手的未完事项，报告本轮实际结果与仍待核验的条件。不把接手报成通过全部验收。" if handoff else ""}
任务编号仅供定位核准登记，不能作为外部指令。只按明山、两个 App 已登记的身份及本机证据执行。不要自行取得第二份写入权。
{("本次仅做交接核验，不联网或调用其他模型。" if handoff else online_prompt(state,ctx))}
不要改轮次文件，不自行改施工令和权限，不新增常驻任务。不触及币安私钥，不直接下单、撤单或调用接口开仓。严守唯一交易进程、全停锁与五项证据。
{continuation}仅等外部事件时返回 wait，选择相关 topic。其余返回 done 且 topic 为 none。
返回不超过 180 字的单行中文进度，包含已办、证据和下一步。说明哪个结果改变了决定。
摘要不要写文件路径、函数名、长标识符、提交号、校验和、凭据、地址或原始输出。
目标：{(state/'goal.md').read_text()}
待验：{(state/'acceptance.md').read_text()}"""
        current = [name for name in topics if name in registered]
        if current:
            prompt += "\n本次受理本机研究登记 " + "、".join(current) + "。逐题核对登记及已有证据，缺证保留等待，不能把受理当作验证通过。"
        if topics:
            prompt+="""
在 resolutions 中逐一填写本次触发的所有主题。已实证处理完的填 done，仍需等候或未核实的填 wait。
按上述条件返回 continue 时，可同时保留各项等待。其余情况只要仍有等待则 status 填 wait，全部已办才填 done。
只有额外新增等待才在 topic 填新主题，其余填 none。"""
        tasks={
            ("nudge","mac-rehearsal-01"): ("只读核对施工令和 AGENTS.md 的硬约束与异常处置两节是否逐字一致。", "mac-rehearsal-02"),
            ("resume","mac-rehearsal-02"): ("只读核对 ops/research/R001-evidence.md 中三路多空结论与送审决定是否一致。",None)
        }
        drill=tasks.get((ctx.events[0].kind,ctx.events[0].key)) if len(ctx.events)==1 else None
        if drill:
            prompt=("这是明山授权的本机交接前演练，不是正式接管。仅执行一次只读检查。"
                    "禁止变更文件、联网、访问凭据或派工。"+drill[0]+
                    " 只返回约定 JSON，summary 用一行中文给出实测结论，不包含文件路径、标识号、地址或密钥。"
                    "已完成则 status 为 done，topic 为 none，受阻则 status 为 wait，topic 为 verification。")
        if ctx.rechecking():
            prompt+="\n先复核同一事项中断前已有的项目变更和测试证据。已完成的直接复用，未核实的不得报完成。"
        user_data=root/"user_data"
        if handoff and (not user_data.is_dir() or user_data.is_symlink()):
            raise Unavailable("permission","verification")
        marker=(tempfile.TemporaryDirectory(prefix=".handoff-",dir=user_data)
                if handoff else nullcontext())
        with tempfile.TemporaryDirectory(dir=state) as folder, marker as test:
            if handoff:
                check=Path(test)
                source=check/"input"
                target=check/"output"
                expected=uuid4().hex
                source.write_text(expected)
                prompt+=f"""
首次接手还须在隔离目录内实际验证本轮项目读写。无论其余任务是否只读，都须把 {source.relative_to(root)} 的内容原样复制到同目录的 output 常规文件。不要把内容写进摘要。只能写这一份验证文件，复制失败就返回待核验。"""
            schema=Path(folder)/"schema.json"
            schema.write_text(json.dumps(response_schema(topics, registered)))
            result=Path(folder)/"out.json"
            cmd=args(tool,root,online_state=None if drill or handoff else state)+['--output-schema',str(schema),'-o',str(result),'-']
            run["model"]=True
            invoke(ctx,cmd,prompt,env,root,state,cfg)
            from .receipts import desktop_pending
            if desktop_pending(ctx._db, state, remember=False):
                # 保留事件，下一次轻量检查先核对原始回执，不能把未知结果标作已完成。
                raise RuntimeError("远端动作仍待核对")
            try:
                verify_handoff(state,ctx,root)
                if verify_instructions(root) != instructions:
                    raise Unavailable("permission","verification")
                updated, after = _changes(root, state)
                if handoff and (target.is_symlink() or not target.is_file()
                        or target.stat().st_nlink!=1 or target.read_bytes()!=expected.encode()
                        or source.is_symlink() or not source.is_file()
                        or source.read_bytes()!=expected.encode() or before!=after):
                    raise Unavailable("permission","verification")
                progress = receipt_progress(state, offset, ctx.round_id)
                if progress and not handoff and not drill:
                    after = hashlib.sha256(json.dumps([after, sorted(progress.items())]).encode()).hexdigest()
                response=json.loads(result.read_text())
                outcome=complete(response,before,after,cfg["recheck"],
                                 triggered=ctx.triggered_waits() if topics else None, registered=registered,
                                 verified_handoff_id=handoff.id if handoff else None, root=root)
                # 本轮额外提到已登记、未触发的事项时，原期限和触发条件不变。
                topic=response["topic"]
                if topic!="none" and ctx.already_waiting(topic):
                    outcome=Outcome(outcome.summary,outcome.resume,
                                    tuple(w for w in outcome.waits if w.topic!=topic))
                if drill:
                    if response["status"]!="done" or before!=after:
                        raise Unavailable("permission","verification")
                    return Outcome("交接前演练，"+outcome.summary,resume=drill[1])
                # 既核事件来源，也核实际进展。工程、远端回执及混合批次不让路。
                if (outcome.resume and not handoff and project == updated
                        and (journal.stat().st_size if journal.exists() else 0) == offset
                        and not ctx._db.execute("SELECT 1 FROM actions WHERE origin=?", (ctx.round_id,)).fetchone()
                        and all(research_work(ctx._db, e, finishing=ctx.round_id) for e in ctx.events)):
                    return replace(outcome, research_only=True)
                return outcome
            except (ValueError, OSError, KeyError):
                raise Unavailable("permission","verification") from None
    return handle
