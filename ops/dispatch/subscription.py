"""只通过 CLI 公开的账户协议读回身份与额度。无请求正文或认证值落盘。"""
import hashlib
import re
import json
import subprocess

from . import Unavailable


def eligible(account, limits, expected):
    if (not isinstance(account,dict) or account.get("type")!="chatgpt"
            or not isinstance(account.get("email"),str)
            or account.get("planType")!=expected.get("plan")
            or hashlib.sha256(account["email"].encode()).hexdigest()!=expected.get("identity")):
        raise Unavailable("auth","codex")
    if not isinstance(limits,dict) or not isinstance(limits.get("credits"),dict):
        raise Unavailable("permission","verification")
    credits=limits["credits"]
    if (expected.get("auto_topup_off") is not True or credits.get("hasCredits") is not False
            or credits.get("unlimited") is not False or not re.fullmatch(
                r"-?0(?:[.]0+)?(?:[eE][+-]?[0-9]+)?", str(credits.get("balance")))):
        raise Unavailable("permission","verification")
    windows=[w.get("usedPercent") if isinstance(w,dict) else None
             for w in (limits.get("primary"),limits.get("secondary"))]
    if limits.get("secondary") is None:
        windows.pop()
    if (limits.get("rateLimitReachedType") or any(type(p) not in (float,int)
            or not 0<=p<100 for p in windows)):
        raise Unavailable("quota","quota")
    return max(windows)


def quota_signal(state, status, cfg, env, run, resolve):
    """只在额度停调时读取订阅状态。只有独立确认额度恢复才给调度器解除信号。"""
    if not status or "quota" not in status["held"]:
        return {}
    last=status.get("quota_origin") or status["latest"]
    if not last or last["state"]!="blocked" or run["account"].get("codex")!="subscription":
        return {}
    from ops.board import replace_file
    import math
    path=state/"quota-review.json"
    now=run["at"]
    interval=cfg["recheck"]
    if type(interval) not in (int,float) or not math.isfinite(interval) or interval<=0:
        return {}
    record={}
    if path.is_file() and not path.is_symlink():
        try:
            record=json.loads(path.read_text())
        except (OSError, ValueError):
            record={}
    if not isinstance(record,dict) or record.get("round")!=last["id"]:
        record={"round":last["id"]}
    due=record.get("due")
    if type(due) in (float,int) and math.isfinite(due) and now<due:
        run["quota_review"]=due
        return {}
    # 即使进程中断，也不能在每次唤醒时重发查询或凭默认值解除。
    record["due"]=now+interval
    replace_file(path,json.dumps(record))
    try:
        account,limits=readback(resolve(state,"codex"),env)
        try:
            percent=eligible(account,limits,cfg)
        except Unavailable as exc:
            if exc.reason=="quota":
                resets=[]
                for name in ("primary","secondary"):
                    w=limits.get(name)
                    if not isinstance(w,dict):
                        continue
                    used,reset=w.get("usedPercent"),w.get("resetsAt")
                    if (type(used) in (int,float) and used>=100
                            and type(reset) is int and now<reset):
                        resets.append(reset)
                if resets:
                    record["due"]=max(resets)
                record["exhausted"]=True
            raise
        run["used_percent"]=percent
        # 调用刚报额度不足而账户读回暂未同步时，不立即再次运行同一个任务。
        if not record.get("exhausted") and now<last["finished"]+interval:
            record["due"]=last["finished"]+interval
            return {}
        record["confirmed"]=now
        return {"quota":["subscription-restored",last["id"]]}
    except (Unavailable,ValueError,KeyError,OSError,subprocess.SubprocessError):
        return {}
    finally:
        run["quota_review"]=record["due"]
        replace_file(path,json.dumps(record))


def readback(tool, env):
    messages = [
        {"method":"initialize","id":1,"params":{"clientInfo":{"name":"mingshan","title":"mingshan","version":"1"}}},
        {"method":"initialized"},
        {"method":"account/read","id":2,"params":{"refreshToken":False}},
        {"method":"account/rateLimits/read","id":3,"params":{}}
    ]
    # 等到指定接口回执后关闭会话，绝不把服务端未知输出转发给模型。
    import queue
    import threading
    stream=queue.Queue()
    def receive(proc):
        for line in proc.stdout:
            stream.put(line)
        stream.put(None)
    def response(i):
        while True:
            raw=stream.get(timeout=35)
            if not raw:
                raise ValueError
            msg=json.loads(raw)
            if msg.get("id")==i:
                return msg["result"]
    with subprocess.Popen([tool,"app-server"],env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL,text=True) as proc:
        reader=threading.Thread(target=receive,args=(proc,),daemon=True)
        reader.start()
        try:
            results={}
            for m in messages:
                proc.stdin.write(json.dumps(m)+"\n")
                proc.stdin.flush()
                if "id" in m:
                    results[m['id']]=response(m['id'])
            return results[2]["account"],results[3]["rateLimits"]
        except (OSError,KeyError,ValueError,queue.Empty,TypeError):
            raise Unavailable("permission","verification") from None
        finally:
            proc.stdin.close()
            if proc.poll() is None:
                proc.terminate()
            proc.wait()
            reader.join()
