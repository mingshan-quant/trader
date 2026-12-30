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
from .nav import Stale, TRANSFERS

PUB = Path(__file__).with_name("unlock.pub")

def signed(marks, token):
    try:
        lock = sha256(b"".join(mark.read_bytes() for mark in marks)).hexdigest()  # 和 unlock.sh 在丞相上算的一样
        load_der_public_key(b64decode(PUB.read_text())).verify(b64decode(token), lock.encode(), ECDSA(SHA256()))
        return True
    except Exception: return False  # 没装公钥、口令是空的或签的是别的锁，都不解

def read(ex, old, receipts):
    def collect(query):
        page = ex.fapiPrivateGetIncome(query)
        if isinstance(page, list): receipts.extend(page)
        return page
    source = SimpleNamespace(fapiPublicGetTime=ex.fapiPublicGetTime, fapiPrivateV2GetAccount=ex.fapiPrivateV2GetAccount,
                             fapiPrivateGetIncome=collect)
    # 可能正好撞上划转，所以再取一次。还读不清就抛出去，不改账、不删锁。
    try: return sample(source, old)
    except Stale: raise
    except ValueError:
        receipts.clear()
        return sample(source, old)


def offset(base, seen, nav, receipts, flows):
    # 净额为零时副本补算不会登记交收。只接同仓、同段、原号全齐且确实抵平的资金费。
    paid = base.get("paid", [])
    expected = set(seen["paid"]) - set(paid)
    # 追加后只保留最近 200 条。新增编号只能在尾部，旧号只能从头部按次序挤出。
    added = seen["paid"][-len(expected):]
    if not (expected and not any(F(f["amount"]) for f in flows)
            and seen["shares"] == base["shares"] == nav["shares"]
            and base["held"] == seen["held"] and paid == nav["paid"]
            and set(added) == expected and seen["paid"] == (paid + added)[-200:]):
        return False
    fees = {}
    try:
        for row in receipts:
            if row["incomeType"] in TRANSFERS or int(row["time"]) <= base["ms"]: continue
            key = row["incomeType"] + str(row["tranId"])
            if (row["incomeType"] != "FUNDING_FEE" or key in fees or row["asset"] != "USDT"
                    or row["symbol"] not in base["held"] or int(row["time"]) >= seen["ms"]):
                return False
            fees[key] = F(row["income"])
    except (KeyError, TypeError, ValueError, ArithmeticError): return False
    if fees.keys() != expected or not all(fees.values()) or sum(fees.values()): return False
    nav["paid"] = seen["paid"]
    return True


def reconnect(base, nav, prior, seen, receipts):
    # 副本比回退后的主账新，判线记录又在副本之后。只在同一起算、原份额和流水上接。
    if not (prior["ms"] < base["ms"] < seen["ms"]
            and prior.get("born") == base.get("born") == seen.get("born") and "born" in prior
            and same_book(prior, base) and all(b.get("sure") for b in (prior, base, seen))):
        return
    if seen["ms"] >= nav["ms"]: raise ValueError
    if base["ledger"] != seen["ledger"] or base["shares"] != seen["shares"]:
        # 副本补查和判线记录须各自核平。交收也会改变钱包和持仓，按已对平的交收编号核，不当成划转。
        before, ledger = seen.get("before"), seen["ledger"]
        flows = ledger[len(base["ledger"]):]
        # 交收只留最近 200 条。副本补记晚到项会挤出旧号，只核副本以后新增的编号。
        prior_paid = set(base.get("paid", ()))
        paid = set(nav.get("paid", ()))
        missing = set(seen.get("paid", ())) - prior_paid - paid
        if missing and len(paid) == 200:
            # 复用本次取数的原页，只认能逐项还原两边截断顺序、合计与时段的交收。
            bills = {}
            for row in receipts:
                if row["incomeType"] in TRANSFERS or row["asset"] != "USDT" or int(row["time"]) <= base["ms"]: continue
                key = row["incomeType"] + str(row["tranId"])
                if key in prior_paid or row != bills.setdefault(key, row) or int(row["time"]) >= seen["ms"]: raise ValueError
            window = base.get("paid", []) + list(bills)
            saved = seen["paid"]
            # 交收记账后，下一拍仍回看十分钟内的资金费。先复原截断前的原号，
            # 再按原顺序回放已挤出窗口的资金费；不允许把没出现过的编号补进来。
            pos = {k: i for i, k in enumerate(window)}
            if not set(saved) <= pos.keys(): raise ValueError
            first = window[:max(pos[k] for k in saved)+1]
            repeat = [k for k in first[:-200] if k in bills and k.startswith("FUNDING_FEE")]
            if (window[-200:] == nav["paid"] and saved in (first[-200:], (first + repeat)[-200:])
                    and F(base["wallet"]) + sum(F(f["amount"]) for f in flows)
                    + sum(F(row["income"]) for row in bills.values()) == F(seen["wallet"])):
                missing.clear()
        # 非普通划转首次补查还需下一拍复核。只接两边都已对平的账，保留 sure=False，不提前发许可。
        confirming = (not nav["sure"] and nav["away"] == ("0", "0") and not F(nav["owed"])
                      and any(f["id"].partition(":")[0] in TRANSFERS - {"TRANSFER"} and F(f["amount"]) for f in flows))
        # 回执可以乱序到。原账前缀不变，新增流水按编号逐项比原文，不合并重号。
        def by_id(row): return row["id"]
        if not (before and before.get("sure") and same_book(before, base)
                and flows and ledger == base["ledger"] + flows
                and len({row["id"] for row in ledger}) == len(ledger)
                and sorted(ledger, key=by_id) == sorted(nav["ledger"], key=by_id)
                and all(f["ms"] < seen["ms"] for f in flows)
                and (nav["sure"] or confirming) and seen["held"] == nav["held"] and F(seen["wallet"]) == F(nav["wallet"])
                and (paid - prior_paid or
                     F(base["wallet"]) + sum(F(f["amount"]) for f in flows) == F(seen["wallet"]))
                and (not missing or offset(base, seen, nav, receipts, flows))):
            raise ValueError
        shares = F(seen["shares"])
        change = shares - F(before["shares"])
        amounts = [F(f["amount"]) for f in flows if F(f["amount"])]
        if any(f["ms"] <= base["ms"] and F(f["amount"]) for f in flows):
            # 取数起点未存，不能推断划入时价。仅两边都查到原号、且两份钱包都证明
            # 尚未计入的单笔划入可由副本原口径续算。已在原报价之前的错时仍拒接。
            if not (len(amounts) == 1 and amounts[0] > 0 and change > 0 and nav["sure"]
                    and all(before["ms"] < f["ms"] for f in flows if F(f["amount"]))
                    and paid == prior_paid == set(seen.get("paid", ())) and base["held"] == seen["held"]):
                raise ValueError
        if not amounts and change: raise ValueError
        if len(amounts) == 1 and amounts[0] * change <= 0: raise ValueError
        # 单次划入 D，已见入金前单位高点 H、原份额 S，无论真实入金价 p 怎样，
        # 入金后峰值权益至少是 max(H,p) × (S+D/p) ≥ H×S+D。
        # 只接最后一拍实见的峰，或同一份额上与这个下界相等的峰；两者都须覆盖副本的线。
        high = F(seen["peak"])
        if (len(amounts) == 1 and amounts[0] > 0 and nav["sure"] and base["held"] == seen["held"]
                and paid == prior_paid == set(seen.get("paid", ())) and before["ms"] >= base["ms"]
                and all(before["ms"] < f["ms"] for f in flows if F(f["amount"]))
                and (high == F(seen["value"]) or (high == F(before["value"]) and high * change == amounts[0]
                     and before.get("priced", before["ms"]) == before["ms"]))
                and high >= F(base["peak"]) and high * shares >= F(nav["peak"]) * F(nav["shares"])):
            nav.update(value=str(F(nav["value"]) * F(nav["shares"]) / shares), shares=str(shares),
                       peak=str(max(F(seen["peak"]), F(nav["value"]) * F(nav["shares"]) / shares)))
    # 份额不同，不能把判线记录的峰值乘到副本另算的份额上。已锁事实无条件保留。
    peak = F(nav["peak"])
    if F(nav["shares"]) == F(seen["shares"]): peak = max(peak, F(seen["peak"]))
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
    for old, tip, _ in books:
        base = dict(old["nav"], peak=str(max(F(b["nav"]["peak"]) for b, _, _ in books)))
        # 副本慢一拍时，主账的前指纹也能证明它们相连。
        for book, digest, prev in books:
            if tip in (digest, prev): base = carry(base, book["sequence"], digest, extra)
        locked |= base["locked"]
        receipts = []
        try: nav = read(guard.ex, base, receipts)
        except Stale:
            # 和 sample 一样按 UTC 三个自然月核流水游标。本机还没过期就保留原账和锁。
            now = datetime.fromtimestamp(time.time(), UTC)
            year, month = now.year - (now.month <= 3), (now.month - 4) % 12 + 1
            earliest = now.replace(year=year, month=month, day=min(now.day, monthrange(year, month)[1]))
            if old["nav"]["ms"] + 1 >= round(earliest.timestamp() * 1000): raise
            continue
        for book, digest, _ in books:
            if extra and extra[1:] == (book["sequence"], digest) and book["sequence"] < old["sequence"]:
                try: reconnect(base, nav, book["nav"], extra[0], receipts)
                except ValueError:
                    if locked or nav["locked"] or extra[0]["locked"]: guard.lock()
                    return "没解除，锁还在。大将军先按交易所原始流水核对副本、划转和交收编号、金额、持仓。核平后由明山在本页重新确认。"
        if halted and F(nav["value"]) <= 0: continue  # 亏穿过零，旧份额没法再算，补了钱只能重新起算
        break
    else: nav, tip = read(guard.ex, None, []), ""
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
