"""同一账户只有 FT 开仓。守护也要记实际发出的撤平，不能拿空仓当没发过。"""
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
from threading import Lock
from time import sleep
from urllib.parse import parse_qs, unquote_plus, urlsplit
from uuid import uuid4


def read(fd):
    raw=os.pread(fd,512,0)
    body=raw[32:].rstrip()
    if len(raw)!=512 or sha256(body).digest()!=raw[:32]: raise ValueError
    return json.loads(body)


def writers(root):
    result={}
    for name,folder in (("freqtrade","deepbid-sent"),("guard","risk")):
        p=Path(root).parent/folder/(".sent-"+name)
        with p.open("rb") as f:
            row=read(f.fileno())
            try: fcntl.flock(f,fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                if read(f.fileno())!=row: raise ValueError
                if not os.path.samestat(os.fstat(f.fileno()),Path(str(p)+".valid").stat()): raise ValueError
                result[name]=row
            else: raise ValueError("没有在运行的发送记录")
    return result


def units(url,body):
    # 单笔写操作连撤单也算一次。批量按请求中的订单数。内容及签名绝不留存。
    if not url.path.endswith("/batchOrders"): return 1
    if isinstance(body,bytes): body=body.decode()
    vals=[json.loads(unquote_plus(v)) for s in (url.query,body or "") for f in s.split("&")
          for k,sep,v in [f.partition("=")] if sep and k in ("batchOrders","orderIdList","origClientOrderIdList")]
    if len(vals)!=1 or not isinstance(vals[0],list) or not vals[0]: raise ValueError
    return len(vals[0])


def isolated_unchanged(request,reply,stream):
    # CCXT 逐仓设置已生效时每次都收到 400/-4046。只结这一笔，不改回执或交易所已用数。
    if (stream is not False or reply.status_code!=400 or request.method!="POST"
            or request.url!="https://fapi.binance.com/fapi/v1/marginType"
            or getattr(reply,"request",None) is not request or getattr(reply,"url",None)!=request.url
            or "Retry-After" in reply.headers):
        return False
    try:
        body=request.body.decode() if isinstance(request.body,bytes) else request.body
        fields=parse_qs(body,keep_blank_values=True)
        if (fields.get("marginType")!=["ISOLATED"] or len(fields.get("symbol",()))!=1
                or not fields["symbol"][0]): return False
        # 非流式 Session 本就读取并缓存 content。保留原始字节给 CCXT，拒绝重复字段。
        pairs=json.loads(reply.content,object_pairs_hook=tuple,parse_float=str)
        return (isinstance(pairs,tuple) and len(pairs)==2 and ("code",-4046) in pairs
                and ("msg","No need to change margin type.") in pairs)
    except (AttributeError,TypeError,ValueError,RecursionError):
        return False


class Writer:
    def __init__(self,folder,owner):
        self.lock=Lock()
        path=folder/(".sent-"+owner)
        self.seal=Path(str(path)+".valid")
        try:
            folder.mkdir(mode=0o700,parents=True,exist_ok=True)
            fresh=not path.exists() and not self.seal.exists()
            # 先建标记。若另一写者已撤掉它，首写完成也不能把它补回。
            fd=os.open(self.seal if fresh else path,os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT | os.O_EXCL if fresh else 0),0o600)
            self.file=os.fdopen(fd,"r+b",buffering=0)
            if fresh: os.link(self.seal,path)
            try: fcntl.flock(fd,fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                # 活写者持独占锁，立即断证。只有读端探活的共享锁才等一次。
                fcntl.flock(fd,fcntl.LOCK_SH | fcntl.LOCK_NB)
                sleep(.002)
                fcntl.flock(fd,fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not os.path.samestat(os.fstat(fd),self.seal.stat()): raise ValueError
            self.row=dict(seq=0,issued=0,confirmed=0) if fresh else read(fd)
            self.row["epoch"]=uuid4().hex
            self.record("issued",0)
        except Exception:
            # 启动失败仍会发送撤平。即使没能打开记录，重启也不得当作首次启动。
            try: path.touch(mode=0o600,exist_ok=False)
            except OSError: pass
            self.disable()
            raise

    def disable(self):
        # 覆盖已断，不能在重启后拿旧数重新放行。保留原记录供核实。
        try: self.seal.unlink(missing_ok=True)
        except OSError:
            try: os.ftruncate(self.file.fileno(),0)
            except Exception: pass
        try: self.file.close()
        except Exception: pass

    def record(self,key,n):
        if not self.lock.acquire(False): raise BlockingIOError
        try:
            self.row[key]+=n
            self.row["seq"]+=1
            body=json.dumps(self.row).encode()
            if len(body)>480 or os.pwrite(self.file.fileno(),sha256(body).digest()+body.ljust(480),0)!=512:
                raise OSError
        finally: self.lock.release()

    def attempt(self,send,adapter,request,*a,**kw):
        qty=0
        if request.method not in ("GET","HEAD","OPTIONS") and not self.file.closed:
            try:
                target=urlsplit(request.url)
                if target.hostname=="fapi.binance.com":
                    qty=units(target,request.body)
                    repeats=adapter.max_retries.total
                    if type(repeats) is not int or repeats<0: raise ValueError
                    self.record("issued",qty*(1+repeats))
            except Exception:
                self.disable()  # 释放存活锁，读端立即失去覆盖证明，不挡实际撤平。
        reply=send(adapter,request,*a,**kw)
        if qty and not self.file.closed and (reply.status_code==200 or
                isolated_unchanged(request,reply,a[0] if a else kw.get("stream",False))):
            try: self.record("confirmed",qty)
            except Exception: self.disable()
        return reply


def install(folder,owner):
    from requests.adapters import HTTPAdapter
    original=HTTPAdapter.send
    if getattr(original,"recorded",False): return
    log=Writer(folder,owner)
    def counted(adapter,request,*args,**kwargs):
        return log.attempt(original,adapter,request,*args,**kwargs)
    counted.recorded=True
    HTTPAdapter.send=counted
