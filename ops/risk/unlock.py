"""原生缺口：Freqtrade 的 start 只改机器人自己的状态，不认跨重启的全停锁和净值账。解锁在丞相上的一半：验口令、接账、删锁、叫 Freqtrade 开工。
正式的锁，只由 Mac mini 的网页（ops/launchd/unlock.sh）在明山本人确认后叫起它来解，那时守护已停。AI 只许在演练和假件里跑。
标准输入第一行是一次性口令，后面是 Mac mini 留的净值副本，没有副本就空着，最后一个空行表示传完了。口令是对着眼下这把锁的签名，钥匙只有 Mac mini 的管理员读得到，这里只有公钥。锁一解就作废，下一把锁编号不同，要重签。"""
import json, os, sys, time, ccxt
from base64 import b64decode
from calendar import monthrange
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from cryptography.hazmat.primitives.asymmetric.ec import ECDSA
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import load_der_public_key
from freqtrade_client.ft_rest_client import FtRestClient

from .halt import F, Guard, carry, encode, entry, put, same_book, sample, sha256, snapshot
from .nav import Stale, price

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

def reconnect(base, nav, prior, seen, adjacent):
    # 副本比回退后的主账新，判线记录又在副本之后。只在同一起算、原份额和流水上接。
    if not (prior["ms"] < base["ms"] < seen["ms"]
            and prior.get("born") == base.get("born") == seen.get("born") and "born" in prior
            and same_book(prior, base) and all(b.get("sure") for b in (prior, base, seen))):
        return
    if seen["ms"] >= nav["ms"]: raise ValueError
    peak = max(F(nav["peak"]), F(seen["peak"]))
    if base["ledger"] != seen["ledger"] or base["shares"] != seen["shares"]:
        # 新转出按首次见到时的权益重算份额。流水和现值只取副本续算的结果，不拿附档替换主账。
        ledger = seen["ledger"]
        if not (adjacent and ledger and ledger[:-1] == base["ledger"] and base["ms"] < ledger[-1]["ms"] < seen["ms"]
                and (amount := F(ledger[-1]["amount"])) < 0
                and F(base["wallet"]) + amount == F(seen["wallet"]) == F(nav["wallet"])
                and base["held"] == seen["held"] and nav["sure"] and ledger == nav["ledger"]):
            raise ValueError
        shares, value = F(seen["shares"]), F(seen["value"])
        if price(F(base["shares"]), F(base["value"]), shares*value, 0, amount) != (shares, value):
            raise ValueError
        if F(nav["value"]) > 0:
            nav["value"] = str(F(nav["value"]) * F(nav["shares"]) / shares)
            nav["shares"] = str(shares)
        peak = max(F(base["peak"]), F(seen["peak"]), F(nav["value"]))
    nav.update(peak=str(peak), locked=nav["locked"] or seen["locked"] or 5*F(nav["value"]) <= 4*peak)


def release(guard, token, copy):
    # 写锁在手，守护停着，这期间进不了新仓。锁最后删：断在哪一步都还锁着，再点一次从头来。
    marks = [mark for name in ("halt", "continuity") if (mark := guard.root / name).exists()]
    halted = guard.root / "halt" in marks
    if why := ("丞相上没有锁，不用解除" if not marks else
               "口令对不上这把锁，没解除。锁可能刚变过，再点一次；还不行，大将军查公钥" if not signed(marks, token) else
               "Mac mini 的副本没传完，没解除，锁还在。再点一次，一直这样等大将军处理" if not ("\n" + copy.read_text()).endswith("\n\n") else
               "仓和委托还没清完，守护接着清，清完再点" if halted and not guard.clear() else ""):
        return why
    books = []
    # 断了档先信 Mac mini 的副本，没断档先信丞相原账。没有的、内容坏了的不用。文件在却读不出来，直接抛出去，峰值可能就在里面。
    for source in (guard.journal, copy)[::-1 if guard.root / "continuity" in marks else 1]:
        try: books.append(snapshot(source)[1:])
        except FileNotFoundError: continue
        except OSError: raise
        except Exception: continue
    locked = any(b["nav"]["locked"] for b, _, _ in books)
    extra = None if halted else guard.attachment()
    # 从旧账接着取净值，峰值取几份里最高的，锁有一份算一份。
    # 只有太旧才算接不上，才换下一份。断网、回的数读不清，都抛出去，什么都没改，不许换一份账，也不许重算峰值。
    for old, tip, previous in books:
        base = dict(old["nav"], peak=str(max(F(b["nav"]["peak"]) for b, _, _ in books)))
        # 副本慢一拍时，主账的前指纹也能证明它们相连。
        for book, digest, prev in books:
            if tip in (digest, prev): base = carry(base, book["sequence"], digest, extra)
        locked |= base["locked"]
        try: nav = read(guard.ex, base)
        except Stale:
            # 和 sample 一样按 UTC 三个自然月核流水游标。本机还没过期就保留原账和锁。
            now = datetime.fromtimestamp(time.time(), UTC)
            year, month = now.year - (now.month <= 3), (now.month - 4) % 12 + 1
            earliest = now.replace(year=year, month=month, day=min(now.day, monthrange(year, month)[1]))
            if old["nav"]["ms"] + 1 >= round(earliest.timestamp() * 1000): raise
            continue
        for book, digest, _ in books:
            if extra and extra[1:] == (book["sequence"], digest) and book["sequence"] < old["sequence"]:
                reconnect(base, nav, book["nav"], extra[0], previous == digest)
        if halted and F(nav["value"]) <= 0: continue  # 亏穿过零，旧份额没法再算，补了钱只能重新起算
        break
    else: nav, tip = read(guard.ex, None), ""
    # 他确认的是全停，才从当时净值重算峰值。他只看到断档，账里却记着锁，就转为全停，接不上重新起算时也一样。
    nav.update(dict(locked=False, peak=nav["value"]) if halted else dict(locked=nav["locked"] or locked))
    row = entry(nav, max((b["sequence"] for b, _, _ in books), default=0), tip)
    try:
        put(guard.journal, encode(row) + b"\n")
        put(guard.tip, row["digest"])
    finally:
        if nav["locked"]: guard.event("halt", "账里记着全停或净值已到全停线")
    if not nav["locked"]: guard.ft.start()["status"]  # 连不上时原生客户端返回空，这里就抛错，锁还在
    # 只解断档时先把判线附档换到新主账，免得首拍暂时读不出又丢峰值。
    line = guard.root / ".line"
    if halted or nav["locked"]: line.unlink(missing_ok=True)
    else: put(line, encode(entry(nav, row["state"]["sequence"], row["digest"])) + b"\n")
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
