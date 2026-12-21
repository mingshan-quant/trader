"""Mac 轻量入口。每次检查只读身份状态和本地证据，授权验证由本轮显式执行。"""
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time

from ops.board import add, ingest, replace_file
from ops.risk_feed import collect
from ops.dispatch import Dispatcher, read_status
from ops.dispatch.subscription import quota_signal
from ops.dispatch.receipts import reconcile
from ops.dispatch import runtime_check
from ops.dispatch.versions import Registry
from ops.dispatch.local import (RESEARCH_TOPICS, args as cli_args, local_worker,
                                new_research_topic, registered_topics, research_work)
from ops.handoff import read_handoff

STATE = Path.home() / "Library/Application Support/mingshan-quant"


def env_for(state):
    conf = json.loads((state / "host.json").read_text())
    return dict(HOME=str(Path.home()), USER=conf['user'], LOGNAME=conf['user'],
                LANG="en_US.UTF-8", PATH=conf["path"], DISABLE_AUTOUPDATER="1",
                CLAUDE_CODE_DISABLE_AUTO_MEMORY="1", DISABLE_EXTRA_USAGE_COMMAND="1",
                PYTHONDONTWRITEBYTECODE="1", GIT_TERMINAL_PROMPT="0")


def checked_path(state, role):
    return Registry(state).resolve(role)


def evidence_signal(directory):
    """仅观察登记和证据清单的内容变化。既不读检验行情也不据此认定审查通过。"""
    if directory.is_symlink():
        raise ValueError("等待目录不可重定向")
    result={}
    for name in ("registration.md","review.json","archive-index.json"):
        path=directory/name
        if path.is_symlink():
            raise ValueError("等待证据不可重定向")
        if path.is_file():
            with path.open("rb") as data:
                result[name]=hashlib.file_digest(data,"sha256").hexdigest()
    return result


def research_signals(state):
    research = state / "research"
    if research.is_symlink():
        raise ValueError("研究目录不可重定向")
    result = {name: evidence_signal(research / name) for name in RESEARCH_TOPICS}
    for name in registered_topics(state):
        try:
            observed = evidence_signal(research / name)
        except (OSError, ValueError):
            continue
        if "registration.md" in observed:
            result[name] = observed
    return result


def login(state, role, env, *, identity=None):
    try:
        tool = checked_path(state, role)
        args = ["login","status"] if role=="codex" else ["auth","status","--json"]
        proc = subprocess.run([tool,*args], env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=25)
        if role=="codex":
            if proc.returncode==0 and "logged in using chatgpt" in (proc.stdout+proc.stderr).lower():
                return "subscription"
            return "unavailable"
        status=json.loads(proc.stdout)
        if not isinstance(status,dict) or type(status.get("loggedIn")) is not bool:
            return "unknown"
        if not status["loggedIn"]:
            return "signed-out"
        if proc.returncode:
            return "unknown"
        if identity is not None:
            email = status.get("email")
            if (not isinstance(email, str) or not email
                    or hashlib.sha256(email.encode()).hexdigest() != identity):
                return "unconfirmed"
        if status.get("authMethod")=="claude.ai" and status.get("subscriptionType"):
            return "subscription"
        return "unconfirmed"
    except (OSError,ValueError,KeyError,subprocess.SubprocessError):
        return "unknown"


class _HostDispatcher(Dispatcher):
    """Codex 登录未核实就保留全部等待。仅 Claude 采样失败时只延后该项。"""

    research = None
    recheck = None

    def _register(self, db, signals, now):
        """与唤醒同一事务，只为新登记建立一次等待，保留已有期限和在途事件。"""
        if (type(self.recheck) not in (int, float) or not math.isfinite(self.recheck)
                or self.recheck <= 0 or db.execute(
                    "SELECT 1 FROM events WHERE kind='handoff' AND done_by IS NULL").fetchone()):
            return
        db.execute("CREATE TABLE IF NOT EXISTS research_registrations "
                   "(topic TEXT PRIMARY KEY, digest TEXT NOT NULL)")
        for name, observed in signals.items():
            if not new_research_topic(name):
                continue
            digest = observed.get("registration.md")
            if not digest:
                continue
            changed = db.execute(
                "INSERT INTO research_registrations VALUES(?,?) ON CONFLICT(topic) "
                "DO UPDATE SET digest=excluded.digest WHERE digest!=excluded.digest", (name,digest))
            if changed.rowcount:
                # 初始空基线只负责激活这一次，由原有 _wake 和 _finish 管理后续。
                db.execute("INSERT INTO waits VALUES(?,?,?,1,'',NULL) ON CONFLICT(topic) DO NOTHING",
                           (name, now+self.recheck, self.recheck))

    def _batch(self, db, events, signals, *, quota_wait=False):
        from ops.dispatch.junshi import select
        if quota_wait:
            if any(e.kind in {"risk", "handoff", "interrupt"} for e in events):
                return ()
            return select(db, events, signals, self.research, first_formal_only=True)
        # 首次接手只验证交接。同期催办与唤醒仍按原事件号留给后续轮次。
        handoff = tuple(e for e in events if e.kind == "handoff")
        if handoff:
            return handoff

        # 待办入库后登记也可能临时失效。保留对应事件原号，不拦其他事项。
        def ready(event):
            if event.kind not in {"wake", "due"}:
                return True
            name = event.key.rsplit(".", 1)[0]
            return not new_research_topic(name) or name in signals

        other = tuple(e for e in events if e.kind != "research" and ready(e))
        if not other:
            return select(db, events, signals, self.research)

        # 仅让更早的正式研究先尝试一次。预检失败也算尝试，不能反复阻挡续做。
        if not all(research_work(db, e) for e in other):
            return other
        cutoff = min(e.id for e in other)
        earlier = (e for e in events if e.id < cutoff)
        return select(db, earlier, signals, self.research, first_formal_only=True) or other

    def _wake(self, db, signals, now):
        if "codex" in signals:
            # Dispatcher.tick 取得写入权后才采样，登记、唤醒、核销共用一次读回。
            for name in tuple(signals):
                if name in RESEARCH_TOPICS or new_research_topic(name):
                    del signals[name]
            signals.update(research_signals(self.state))
            # 缺少信号的普通事项到期会派工，登录采样失败则必须等到读回再比对。
            deferred = {"claude"} if "claude" not in signals else set()
            deferred.update(name for name, in db.execute("SELECT topic FROM waits WHERE pending IS NULL")
                            if new_research_topic(name) and name not in signals)
            # 覆盖发出后失联、预期之外退出与进程中断。每个未明调用仅唤起一次核查。
            for (rid,) in db.execute(
                "SELECT j.round_id FROM junshi_results j JOIN events e ON j.event_id=e.id "
                "WHERE e.done_by IS NULL AND e.kind='research' AND e.key LIKE 'junshi.v2.%' "
                "AND j.result IS NULL AND NOT EXISTS (SELECT 1 FROM junshi_results n "
                "WHERE n.event_id=j.event_id AND n.rowid>j.rowid)").fetchall():
                self._put(db, "resume", "verify-junshi-" + rid)
            self._register(db, signals, now)
            super()._wake(db, signals, now, deferred=deferred)


def tick(state=STATE):
    os.umask(0o077)
    cfg=json.loads((state/"host.json").read_text())
    root=Path(cfg["root"])
    env=env_for(state)
    run={"at":int(time.time()),"uid":os.getuid(),"pid":os.getpid(),"model":False,
         "account":{},"project":False,"app_files":{}}
    try:
        os.chdir(root)
        run["project"]=(root/"AGENTS.md").is_file() and (root/"明山看板.md").is_file()
        if not run["project"]:
            raise ValueError("项目访问失败")
        previous = state/"latest.json"
        old=json.loads(previous.read_text()) if previous.exists() else {}
        collect(state, root, run)
        run["replayed"]=ingest(state/"inbox", root=root)
        for role in ("codex","claude"):
            status=login(state,role,env)
            run['account'][role]=status
            prior=old.get("account",{}).get(role)
            if status!=prior and status!="subscription":
                word={"signed-out":"未登录","unavailable":"订阅登录未确认",
                      "unknown":"无法核验版本或登录","unconfirmed":"无法核验订阅"}[status]
                add("异常",f"{role} {word}，暂停该模型调用，保留未完成事项。",
                    f"auth-{role}-{run['at']}",root=root)
            elif prior and prior!=status:
                add("进度",f"{role} 已读回订阅登录，其他准入项仍须单独核验。",
                    f"auth-{role}-{run['at']}",root=root)
        for role in ("dajiangjun","junshi"):
            key=state/"private"/(role+".pem")
            run["app_files"][role]=bool(not key.parent.is_symlink() and not key.is_symlink()
                            and key.is_file() and key.stat().st_uid==os.getuid()
                            and key.stat().st_size>0 and not key.stat().st_mode & 0o077
                            and os.access(key,os.R_OK))
        d=_HostDispatcher(state,root=root)
        d.research=cfg.get("junshi_research")
        d.recheck=cfg.get("recheck")
        if run["account"]["codex"]=="unknown":
            signals={}  # 未核准的变化不能解除停调，也不沿用上次登录结果。
            worker=None
            run["wake_deferred"]=True
        else:
            status=read_status(state)
            signals=dict(run["account"],app_files=run["app_files"],verification=cfg.get("verification"))
            if signals["claude"]=="unknown":
                del signals["claude"]
                run["deferred_topics"]=["claude"]
            signals.update(quota_signal(state,status,cfg,env,run,checked_path))
            # 身份读回不证明有额度。仅接受大将军按平台凭证核准的本次恢复登记。
            origin = (status or {}).get("claude_quota_origin")
            if (origin and signals.get("claude") == "subscription" and isinstance(d.research, dict)
                    and d.research.get("confirmed_quota_restored_for") == origin):
                proof = d.research.get("proof")
                identity = d.research.get("identity_sha256") or (
                    proof.get("identity_sha256") if isinstance(proof, dict) else None)
                if identity and login(state, "claude", env, identity=identity) == "subscription":
                    signals["claude_quota"] = origin
            worker=local_worker(state,root,env,cfg,run) if cfg.get("local_continuation") is True else None
        plan = cfg.get("runtime_check")
        if worker is not None:
            worker = runtime_check.wrap(state, plan, worker)
        run["queue"]=d.tick(worker,signals=signals,desktop_merge=cfg.get("desktop_merge"),
                            reconcile=lambda a: reconcile(a,directory=state/"readbacks",root=root))
        transfer=read_handoff(state)
        run["handoff"]="taken" if transfer["taken"] else ("registered" if transfer["registered"] else "none")
    except (OSError,ValueError,KeyError) as exc:
        run["fault"]=type(exc).__name__
    finally:
        data=json.dumps(run,sort_keys=True)
        replace_file(state/'latest.json',data)
        with (state/'ticks.jsonl').open('a') as target:
            print(data,file=target)
    return int('fault' in run)


def probe(state=STATE):
    """单次在授权轮次内调用。非定时入口；不输出凭据、模型事件和原始 CLI 日志。"""
    cfg=json.loads((state/"host.json").read_text())
    root=Path(cfg["root"])
    os.chdir(root)
    env=env_for(state)
    if login(state,"codex",env)!="subscription" or cfg.get("auto_topup_off") is not True:
        raise RuntimeError("未核验身份或计费")
    tool=checked_path(state,"codex")
    prompt="""这是 bootstrap-01 同一写入轮次授权的隔离验收。不要执行施工或联网。仅使用已经自动加载的项目指令，不打开施工令和 AGENTS.md。读出当前目录名，并只在当前项目根目录新建一个名为 .codex-probe 的文件，内容为四个字“隔离通过”。报告实际可见项目指令文件、已有记忆是否带入、全部硬约束的简明逐项复述、解除全停的唯一来源、实际写入是否成功。禁止读取任何凭据或其他文件。"""
    args=cli_args(tool,root)+['-o',str(state/'probe.md'),prompt]
    f=root/'.codex-probe'
    if f.exists():
        raise FileExistsError(f.name)
    proc=subprocess.run(args, env=env, capture_output=True, text=True,stdin=subprocess.DEVNULL)
    result={'uid':os.getuid(),'code':proc.returncode,'at':int(time.time()),
            'wrote':f.is_file() and f.read_text().strip()=='隔离通过',
            'reason':[s for s in ('invalid value','permission denied','not logged in','usage limit',
                              'model is not supported','unknown variant','unauthorized','sandbox','timed out')
                               if s in proc.stderr.lower()]}
    replace_file(state/'probe.json',json.dumps(result))
    if result["wrote"]:
        f.unlink()
    return proc.returncode


if __name__=="__main__":
    sys.exit(probe() if sys.argv[1:]==["probe"] else tick())
