"""原生缺口：Freqtrade 的 start 只改机器人自己的状态，不认跨重启的全停锁和净值账。解锁在丞相上的一半：验口令、接账、删锁、叫 Freqtrade 开工。
正式的锁，只由 Mac mini 的网页（ops/launchd/unlock.sh）在明山本人确认后叫起它来解，那时守护已停。AI 只许在演练和假件里跑。
标准输入第一行是一次性口令，后面是 Mac mini 留的净值副本，没有副本就空着，最后一个空行表示传完了。口令是对着眼下这把锁的签名，钥匙只有 Mac mini 的管理员读得到，这里只有公钥。锁一解就作废，下一把锁编号不同，要重签。"""
import json, os, sys, time, ccxt
from base64 import b64decode
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID
from cryptography.hazmat.primitives.asymmetric.ec import ECDSA
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import load_der_public_key
from freqtrade_client.ft_rest_client import FtRestClient

from .halt import F, Guard, encode, put, sample, sha256, snapshot
from .nav import Stale, at_limit

PUB = Path(__file__).with_name("unlock.pub")

def signed(marks, token):
    try:
        lock = sha256(b"".join(mark.read_bytes() for mark in marks)).hexdigest()  # 和 unlock.sh 在丞相上算的一样
        load_der_public_key(b64decode(PUB.read_text())).verify(b64decode(token), lock.encode(), ECDSA(SHA256()))
        return True
    except Exception: return False  # 没装公钥、口令是空的或签的是别的锁，都不解

def read(ex, old):
    # 可能正好撞上划转，所以再取一次。还读不清就抛出去，不改账、不删锁。
    try: return sample(ex, old)
    except Stale: raise
    except ValueError: return sample(ex, old)

def release(guard, token, copy):
    # 写锁在手，守护停着，这期间进不了新仓。锁最后删：断在哪一步都还锁着，再点一次从头来。
    marks = [mark for name in ("halt", "continuity") if (mark := guard.root / name).exists()]
    halted = guard.root / "halt" in marks
    if why := ("丞相上没有锁，不用解除" if not marks else
               "口令对不上这把锁，没解除。锁可能刚变过，再点一次；还不行，大将军查公钥" if not signed(marks, token) else
               "Mac mini 的副本没传完，没解除，锁还在。再点一次，一直这样等大将军处理" if not ("\n" + copy.read_text()).endswith("\n\n") else
               "仓和委托还没清完，守护接着清，清完再点" if halted and not guard.clear() else ""):
        return why
    # 只确认了断档时，换版记下的峰值可能还没写进任何一本账。
    floor = None
    if not halted and "peak_floor" in (note := json.loads(marks[0].read_bytes())):
        if (note.get("kind") != "continuity" or UUID(note["id"]).hex != note["id"]
                or not isinstance(note["peak_floor"], str) or (floor := F(note["peak_floor"])) <= 0):
            raise ValueError
    books = []
    # 断了档先信 Mac mini 的副本，没断档先信丞相原账。没有的、内容坏了的不用。文件在却读不出来，直接抛出去，峰值可能就在里面。
    for source in (guard.journal, copy)[::-1 if guard.root / "continuity" in marks else 1]:
        try: books.append(snapshot(source)[1:3])
        except FileNotFoundError: continue
        except OSError: raise
        except Exception: continue
        if floor and source is guard.journal:
            # 只核丞相退峰时那一拍，不能拿后来的峰值追判更早的副本。
            last = books[-1][0]["nav"]
            if at_limit(F(last["value"]), max(floor, F(last["peak"]))): last["locked"] = True
    locked = any(b["nav"]["locked"] for b, _ in books)
    # 从旧账接着取净值，峰值取几份里最高的，锁有一份算一份。
    peak = max([floor or 0, *(F(b["nav"]["peak"]) for b, _ in books)])
    # 只有太旧才算接不上，才换下一份。断网、回的数读不清，都抛出去，什么都没改，不许换一份账，也不许重算峰值。
    for old, tip in books:
        try: nav = read(guard.ex, dict(old["nav"], peak=str(peak)))
        except Stale:
            if time.time() - old["nav"]["at"] < 88 * 86400: raise  # 交易所至少留三个月。本机的钟说没那么久，就是它报错了时间
            continue
        if halted and F(nav["value"]) <= 0: continue  # 亏穿过零，旧份额没法再算，补了钱只能重新起算
        break
    else:
        if floor:
            # 重新起算的 1 与旧峰不在同一份额口径，直接比会误清仓。
            if locked: guard.event("halt", "断档未解除，原账已触全停")
            return "没解除，旧账和副本都接不上，不能沿用原峰。等大将军核对原账。"
        nav, tip = read(guard.ex, None), ""
    # 他确认的是全停，才从当时净值重算峰值。他只看到断档，账里却记着锁，就转为全停，接不上重新起算时也一样。
    nav.update(dict(locked=False, peak=nav["value"]) if halted else dict(locked=nav["locked"] or locked))
    row = dict(state=dict(sequence=max((b["sequence"] for b, _ in books), default=0) + 1, nav=nav), ts=int(time.time()), prev=tip)
    row["digest"] = sha256(encode(row)).hexdigest()
    put(guard.journal, encode(row) + b"\n")
    put(guard.tip, row["digest"])
    if nav["locked"]: guard.event("halt", "断档处理完，账里记着全停或净值已到全停线")
    else: guard.ft.start()["status"]  # 连不上时原生客户端返回空，这里就抛错，锁还在
    guard.event("unlock", said := f"{'全停' if halted else '断档'}已解除，{'接着原账算' if tip else '旧账接不上，重新起算'}。单位净值 "
                f"{float(F(nav['value'])):.4f}，峰值 {float(F(nav['peak'])):.4f}" + "。净值到过全停线，转为全停，平完仓再点一次" * nav["locked"])
    for mark in marks: mark.unlink()
    return said

def main():
    try:
        key, api = map(json.loads(Path(os.getenv("FT_PRIVATE_CONFIG", "/run/secrets/ft.json")).read_bytes()).get, ("exchange", "api_server"))
        token, _, copy = sys.stdin.read().partition("\n")
        with Guard(os.getenv("RISK_DIR", "/freqtrade/user_data/risk"), ccxt.binanceusdm(dict(apiKey=key["key"], secret=key["secret"])),
                   FtRestClient(os.getenv("FT_URL", "http://127.0.0.1:8080"), api["username"], api["password"])) as guard:
            print(release(guard, token, SimpleNamespace(read_text=lambda: copy)))
    except Exception as error:  # 报错原文可能带出口地址，只留类别
        print("没解除，锁还在：" + type(error).__name__ + "。过几分钟再点，一直这样等大将军处理")

if __name__ == "__main__":
    main()
