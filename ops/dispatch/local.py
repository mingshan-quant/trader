"""施工期本机续做。没有 GitHub、SSH、交易权限，也不代替 junshi。"""
import hashlib
from contextlib import nullcontext
import json
import math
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


def response_schema(topics):
    if not topics:
        return SCHEMA
    resolutions = {
        "type":"object", "additionalProperties":False,
        "properties":{t: {"type":"string", "enum":["done","wait"]} for t in topics},
        "required":sorted(topics),
    }
    return {**SCHEMA, "properties":{**SCHEMA["properties"], "resolutions":resolutions},
            "required":[*SCHEMA["required"],"resolutions"]}


def args(tool, root):
    return [tool,'-a','never','exec','--ephemeral','--ignore-user-config','--disable','memories',
            '-m','gpt-6.3-astra','-c','model_reasoning_effort="persistent"',
            '-c','check_for_update_on_startup=false','--sandbox','workspace-write',
            '--color','never','-C',str(root)]


def change_id(root):
    h=hashlib.sha256()
    for tree in ("ops","tests","user_data",".github"):
        for p in sorted((root/tree).rglob("*")):
            if not p.is_file() or p.is_symlink() or p.suffix not in (
                    ".py",".md",".yml",".toml",".sql",".txt",".lock"):
                continue
            h.update(str(p.relative_to(root)).encode()+b"\0")
            h.update(hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()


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
            raise Unavailable("permission","verification")


def complete(response, before, after, recheck, *, triggered=None, verified_handoff_id=None, root=None):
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
        if (topic not in SCHEMA["properties"]["topic"]["enum"] or status!="wait"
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


def local_worker(state, root, env, cfg, run):
    def handle(ctx):
        research = len(ctx.events) == 1 and ctx.events[0].kind == "research"
        if not research and any(e.kind not in {"interrupt","nudge","resume","wake","due","handoff"}
                                for e in ctx.events):
            raise Unavailable("permission","verification")
        triggers=[(e.kind,e.key.rsplit(".",1)[0]) for e in ctx.events if e.kind in {"due","wake"}]
        topics=sorted(t for _,t in triggers)
        if not set(topics)<=TRIGGERS or (topics and topics!=sorted(ctx.triggered_waits())):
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
        used=eligible(*readback(tool,env),cfg)
        run["used_percent"]=used
        if used>=cfg["warn_at"]:
            from ops.board import add
            add("异常",f"Codex 已用订阅额度 {used}%，留意后续续做。",f"quota-{run['at']//86400}",root=root)
        if research:
            from .junshi import research_worker
            return research_worker(ctx, state, root, env, cfg, run)
        before=change_id(root)
        ctx.checkpoint("已核对本轮身份、施工令、目标、未完验收与上一轮状态，限本机续做。")
        handoff=next((e for e in ctx.events if e.kind=="handoff"),None)
        continuation=("首次接手只核对交接和验证读写，不改源码。确有可立即执行的本机下一步时，"
                      "在摘要中写明该步骤，返回 continue、topic 为 none，登记一次续做。"
                      if handoff else
                      "有立刻可做的本地工作时推进并复测。确有下一项且本轮源码已变，返回 continue。")
        prompt=f"""明山已授权的本机续做，轮次 {ctx.round_id}，继承现有写入权，结束即交回。
最近施工登记 {ctx.snapshot.get("desktop","无登记")}。上次后台轮次终态 {(ctx.previous or {}).get("state","首次")}。
事件类型 {','.join(e.kind for e in ctx.events)}。先读 AGENTS.md、Dajiangjun.md、本机明山看板和下方未完验收，再查已有结果。
本次触发的登记事项 {','.join(kind+":"+name for kind,name in triggers) or "无"}。Claude 订阅状态 {run["account"].get("claude")}，本机应用文件存在性 {run.get("app_files",{})}，文件存在不等于通过身份核实。
{"请核对接手的未完事项，报告本轮实际结果与仍待核验的条件。不把接手报成通过全部验收。" if handoff else ""}
本轮只允许项目内的离线工程与测试。禁止联网、读凭据、接触账户、下单、发布、提交和更改派工环境。不得代替独立审查。
不要修改看板、施工令或轮次文件。禁止触发其他模型、事件和常驻任务。只根据明山的施工令和已登记的本机证据执行。
{continuation}仅等外部事件时返回 wait，选择相关 topic。其余返回 done 且 topic 为 none。
返回不超过 180 字的单行中文进度，包含已办、证据和下一步。用复测项数与结果说明证据。
摘要不要写文件路径、函数名、长标识符、提交号、校验和、凭据、地址或原始输出。
目标：{(state/'goal.md').read_text()}
待验：{(state/'acceptance.md').read_text()}"""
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
            schema.write_text(json.dumps(response_schema(topics)))
            result=Path(folder)/"out.json"
            cmd=args(tool,root)+['--output-schema',str(schema),'-o',str(result),'-']
            run["model"]=True
            invoke(ctx,cmd,prompt,env,root,state,cfg)
            try:
                verify_handoff(state,ctx,root)
                if verify_instructions(root) != instructions:
                    raise Unavailable("permission","verification")
                after=change_id(root)
                if handoff and (target.is_symlink() or not target.is_file()
                        or target.stat().st_nlink!=1 or target.read_bytes()!=expected.encode()
                        or source.is_symlink() or not source.is_file()
                        or source.read_bytes()!=expected.encode() or before!=after):
                    raise Unavailable("permission","verification")
                response=json.loads(result.read_text())
                outcome=complete(response,before,after,cfg["recheck"],
                                 triggered=ctx.triggered_waits() if topics else None,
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
                return outcome
            except (ValueError, OSError, KeyError):
                raise Unavailable("permission","verification") from None
    return handle
