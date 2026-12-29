"""原生缺口：全账户单位净值永久锁及撤平读回。发单没回音留下的仓和止损，交易库不认，由守护只减仓收尾。导出线程只读交易记录，不发委托。"""
import argparse, fcntl, json, os, re, time
from email.utils import parsedate_to_datetime
from math import ceil
from urllib.parse import urlsplit
from threading import Thread
from decimal import Decimal
from fractions import Fraction as F
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from .nav import sample, snapshot, replace_file as put, encode, holdings

def venue(ex, client):
    # 交易所和交易库一起读，有一样读不全就不算。数量留交易所的原文，平仓照抄，不经浮点。
    orders = ex.fapiPrivateGetOpenOrders()
    stops = ex.fapiPrivateGetOpenAlgoOrders()
    positions = ex.fapiPrivateV3GetPositionRisk()
    trades = client.status() if client is not None else []
    if not all(isinstance(v, list) for v in (orders, stops, positions, trades)):
        raise ValueError
    held, conflicts = holdings(positions)
    return orders, stops, held, trades, conflicts

def protects(order, symbol, amount):
    try:
        return (order.get("symbol") == symbol and order.get("algoStatus") == "NEW"
                and order.get("orderType") == "STOP_MARKET" and order.get("workingType") == "MARK_PRICE"
                and order.get("side") == ("SELL" if amount > 0 else "BUY")
                and type(order["triggerPrice"]) is not bool and F(order["triggerPrice"]) > 0
                and (order.get("closePosition") is True
                or order.get("reduceOnly") is True and type(order["quantity"]) is not bool and F(order["quantity"]) >= abs(amount)))
    except (KeyError, TypeError, ValueError, ArithmeticError): return False

def moving(orders, s, amount):
    # 这个仓已经发出去、还在撮合的市价减仓一共还剩多少，最多算到 amount。有一张余量读不清就当全在路上，只等这一仓，不挡其他仓退出。
    left = F(0)
    for o in orders:
        if (o.get("symbol") == s and o.get("type") == "MARKET" and o.get("reduceOnly") is True
                and o.get("status") in ("NEW", "PARTIALLY_FILLED") and o.get("side") == ("SELL" if amount > 0 else "BUY")):
            try: left += max(F(0), F(o["origQty"]) - F(o["executedQty"]))
            except (KeyError, TypeError, ValueError, ArithmeticError): return abs(amount)
    return min(left, abs(amount))

def plain(q):
    return f"{Decimal(q.numerator) / q.denominator:f}"

def exit_each(client, trades):
    for trade in trades:
        try:
            client.forceexit(str(trade["trade_id"]), ordertype="market")
        except Exception:
            continue  # 原生 forceexit all 遇一笔异常会中断后面的合约

def symbol(trade):
    return trade["pair"].split(":")[0].replace("/", "")

def cause(step, since):
    # 只写步骤名和秒数，报错原文、合约和金额都不写。单调时钟只用来计时，判断照旧看 time.time()。
    return f"{step} {time.monotonic() - since:.1f}秒"

def entry(nav, seq, digest):
    row = dict(state=dict(sequence=seq + 1, nav=nav), ts=int(time.time()), prev=digest)
    row["digest"] = sha256(encode(row)).hexdigest()
    return row

def same_book(a, b):
    return all(a.get(k) == b.get(k) for k in ("shares", "held", "wallet", "ledger"))

def keep_quote(nav, prior):
    # 已经按新份额算过的判线账仍须留着第一次换份额前的报价，让主账从原游标补算。
    seen = prior.get("before", prior)
    if not seen.get("sure") or "wallet" not in seen or same_book(nav, seen): return
    priced = seen.get("priced", seen["ms"])
    value = seen["value"]
    # 只有资金费已核平、持仓和份额未变，才能在原份额上续用扣费后的净值。
    if (nav.get("sure") and prior.get("sure") and all(nav[k] == seen[k] for k in ("shares", "held", "ledger"))
            and any(k.startswith("FUNDING_FEE") and k not in prior.get("paid", ()) for k in nav.get("paid", ()))):
        value, priced = nav["value"], nav["ms"]
    nav["before"] = dict(shares=seen["shares"], held=seen["held"], wallet=seen["wallet"], ledger=seen["ledger"],
                         value=value, ms=seen["ms"], priced=priced, sure=True)

def carry(old, seq, digest, extra, *, quotes=False):
    # 恢复主账时只接同一代的峰值和锁，份额、流水仍从主账算。
    if not extra or not digest or extra[1:] != (seq, digest): return old
    # 只在同一份已核平的账上续用最近一次同仓同钱包的价格。流水仍从原游标补查。
    seen = extra[0]
    if quotes and not same_book(old, seen): seen = seen.get("before", seen)
    priced = seen.get("priced", seen.get("ms", 0))
    if quotes and seen.get("sure") and priced > old.get("priced", old.get("ms", 0)) and same_book(old, seen):
        old = dict(old, priced=priced, value=seen["value"])
    return dict(old, peak=str(max(F(old["peak"]), F(extra[0]["peak"]))),
                locked=old["locked"] or extra[0]["locked"])

class Guard:
    # 正式的 6 秒看一次。一拍权重按币安文档约 122，ccxt 自己算是 114，隔 6 秒再来，每分钟约 1000，币安上限 2400。
    # 演练和验收写 30，一个每分钟约 230：几个守护共用一个出口，合起来超过上限会封 IP，封了连平仓都发不出去。
    interval = int(os.getenv("GUARD_SECONDS", "6"))

    def __init__(self, directory, exchange, client):
        self.root, self.ex, self.ft = Path(directory), exchange, client
        self.journal, self.tip = self.root / "journal.ndjson", self.root / ".tip"
        self.halted, self.reported, self.last = False, set(), None
        self.watched, self.retry_line = None, False
        # 持有写锁期间，记住这把全停锁的原文。通知送达不能代替落锁。
        self.halt_record, self.halt_notified = None, False
        # astray 记每样对不上的从什么时候起，looked 是上次两边都读全的时候，real 是最近一次读到的 dry_run 是不是明写的 false。
        self.astray, self.looked, self.real = {}, 0, None
        self.paused = self.silent = None
        self.closed, self.naked = {}, {}
        self.read_after = 0
        self.audit_at, self.unread, self.bad_key = 0, None, ""

    def __enter__(self):
        self.root.mkdir(parents=True, exist_ok=True)
        self.writer = (self.root / ".writer").open("a+b")
        try:
            fcntl.flock(self.writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.writer.truncate(0)
            try: (self.root / "events").mkdir(exist_ok=True)
            except OSError: pass  # 通知目录可以补建，不能因此耽误撤平。
            # 换版退回只锁本地账，不连接交易所。
            self.session = None if self.ex is None else vars(self.ex).get("session")
            if self.session is not None:
                self.retry = self.root / ".read-after"
                try: self.read_after = float(self.retry.read_text())
                except (OSError, ValueError): self.read_after = 0
                self.request, self.session.request = self.session.request, self.request_with_backoff
            return self
        except BaseException:
            self.writer.close()
            raise

    def __exit__(self, *args):
        self.writer.close()
        if self.session is not None: self.session.request = self.request

    def request_with_backoff(self, method, url, **kwargs):
        # 在这个守护自己的 ccxt 会话上处理当次回执。只停普通读，防重复限频拖累退出。
        # 主循环不睡长觉，照常撤许可、认全停锁、经本机 Freqtrade 撤平。到期后重新向交易所核实。
        if method == "GET" and time.time() < self.read_after: raise TimeoutError
        reply = self.request(method, url, **kwargs)
        if reply.status_code in (429, 418):
            now = time.time()
            value = reply.headers.get("Retry-After", "").strip()
            try: until = now + int(value) if value.isdecimal() else parsedate_to_datetime(value).timestamp()
            except (TypeError, ValueError, OverflowError, OSError): until = 0
            if ban := re.search(r"banned until ([0-9]{13})", reply.text):
                until = max(until, int(ban[1]) / 1000)
            # 没给有效期限时，按一分钟权重窗口或首次封停的两分钟退避。
            if until <= now: until = now + (120 if reply.status_code == 418 else 60)
            # 权限接口遵守自己的回执期限，合约净值、保护和退出仍按合约回执处理。
            if urlsplit(url).path.startswith("/sapi/"):
                self.audit_at = max(self.audit_at, ceil(until))
                return reply
            self.read_after = max(self.read_after, until)
            try: put(self.retry, str(self.read_after))
            except OSError: pass
        return reply

    def notify(self, uid, data):
        events = self.root / "events"
        events.mkdir(exist_ok=True)
        put(events / (uid + ".json"), data)

    def keep_lock(self, new=None):
        marker = self.root / "halt"
        if self.halt_record is None:
            self.halt_record = new
            if marker.exists(): self.halt_record = marker.read_bytes()
            if self.halt_record is None: return  # 只有旧账记着锁，仍按断档等明山确认。
        if not marker.exists():
            try: put(marker, self.halt_record)
            except OSError:
                os.link(self.tip, marker)  # 盘满写不进新文件，给现成的指纹文件加个名字当锁
        if self.halt_notified: return
        try:
            item = json.loads(self.halt_record)
            if item["kind"] != "halt" or not re.fullmatch("[0-9a-f]{32}", uid := item["id"]): return
            if not (self.root / "events" / (uid + ".json")).exists():
                self.notify(uid, self.halt_record)
        except (OSError, ValueError, KeyError, TypeError): return  # 指纹也算锁，不拿它造通知。
        self.halt_notified = True

    def event(self, kind, reason):
        if (kind, reason) in self.reported: return
        uid = uuid4().hex
        data = encode(dict(id=uid, ts=int(time.time()), kind=kind, reason=reason,
                           side="", quantity="", symbol=""))
        if kind == "halt": return self.keep_lock(data)
        if kind == "continuity":
            marker = self.root / kind
            if marker.exists():
                self.reported.add((kind, reason))
                return
            put(marker, data)
        try: self.notify(uid, data)
        except OSError:
            if kind == "unlock": raise
            return  # 守护下一拍再写
        self.reported.add((kind, reason))

    def lock(self):
        self.event("halt", "单位净值回撤达到触发线，全停")

    def attachment(self):
        if self.watched and not self.retry_line: return self.watched
        self.retry_line = False
        try:
            _, state, _, parent = snapshot(self.root / ".line")
            extra = state["nav"], state["sequence"] - 1, parent
        except FileNotFoundError: return self.watched
        except OSError:
            self.retry_line = True  # 不覆盖暂时读不出的附档，下一拍再接峰值。
            raise
        except Exception: return self.watched
        if not self.watched: return extra
        # 暂缺附档时若已从旧价算过划转，从刚读回的同代原价重算，保住两边的峰值和锁。
        before = self.watched[0].get("before")
        prior = extra[0].get("before", extra[0])
        if (before and parent and self.watched[1:] == extra[1:] and prior.get("sure") and same_book(before, prior)
                and prior.get("priced", prior["ms"]) > before["priced"]):
            return carry(*extra, self.watched, quotes=True), *extra[1:]
        return carry(*self.watched, extra, quotes=True), *self.watched[1:]

    def restore(self):
        book = None, 0, ""
        try:
            _, state, digest, prev = snapshot(self.journal)
            self.halted |= state["nav"]["locked"]
            # 账换上了、收尾才出错的，手里还是上一份指纹。这份账正好接着它，也算连续。
            if self.halted or self.tip.read_text() not in (digest, prev or None) or self.last not in (None, digest, prev or None):
                raise ValueError
            book = state["nav"], state["sequence"], digest
            if time.time() - state["nav"]["at"] > 88 * 86400: raise ValueError
            if not (self.root / "continuity").exists():
                extra = self.attachment()
                return carry(*book, extra, quotes=True), book[1], digest, False, extra
        except Exception as exc:
            # 磁盘暂时读不出不落断档。两种情况都只判线，不续主账。
            if not isinstance(exc, OSError) or isinstance(exc, FileNotFoundError):
                try: self.event("continuity", "净值记录无法证明连续，请明山处理")
                except OSError: pass
        return (*book, True, None)

    def read(self, old, observed=None, gap=False):
        # 附档暂时读不出时，不能让过期主账另起的份额顶掉下一拍读回的附档。
        watch = bool(gap and not self.retry_line and old and time.time() - old["ms"] / 1000 > 88 * 86400)
        nav = sample(self.ex, old, observed=observed, watch=watch, line=True)
        first = nav.get("checking", nav)
        if not (nav["locked"] or first.get("crossed")): return nav
        # 漏回一仓可能导致权益假跌。用同一旧账立即复读，每个请求最多一秒，首读已证实到线的读不全照锁。
        try:
            wait, self.ex.timeout = self.ex.timeout, 1000
            try: again = sample(self.ex, old, observed=observed, watch=watch, line="checking" in nav)
            finally: self.ex.timeout = wait
        except Exception: return nav
        # 首读缺流水，复读拿全时按复读判，许可等下一拍。同仓同钱包真触线，反弹不能抹掉。
        if "checking" in nav and "checking" not in again:
            if not again["sure"] or first["same"] and not again["locked"]: return nav
            if first["credit"] and again["locked"] and F(again["shares"]) > F(old["shares"]): return nav
            return dict(again, retried=True)
        missed = ((old or {}).get("held", {}).keys() & again.get("checking", again)["held"].keys()) - first["held"].keys()
        return again if again["locked"] or missed else nav

    def update(self, init):
        line = self.root / ".line"
        if init:
            if self.journal.exists() or self.tip.exists() or any((self.root / "events").iterdir()) or (self.root / "continuity").exists():
                raise ValueError
            old, seq, digest, gap, extra = None, 0, "", False, None
        else:
            old, seq, digest, gap, extra = self.restore()
            if self.halted: return False  # 主账里已有锁，照常撤平，不补标记。
        observed = None
        if gap:
            # 账核不过时也要保住上一拍的峰值和划转游标。附档只判线，不给主账续写。
            try: extra = self.attachment()
            except OSError: extra = self.watched
            if extra and (not digest or extra[1:] == (seq, digest)): old, seq, digest = extra
        # 磁盘恢复时也按原指纹核临时高点，不把临时账当主账续写。
        if digest and extra and extra[1:] == (0, "") and extra[0].get("origin") == digest:
            observed = extra[0]
        elif extra and extra[1:] == (seq, digest):
            observed = extra[0].get("observed")
        if old and old["locked"]:  # 同代附档已触线，不能等交易所读通才撤平。
            self.halted = True
            self.lock()
            return False
        nav = self.read(old, observed, gap)
        gap |= nav.pop("checking", None) is not None
        retried = nav.pop("retried", False)
        self.halted |= nav["locked"]
        if self.halted: self.lock()
        self.isolated_held = {s: F(q) for s, q in nav["held"].items()} if nav.pop("isolated") else None
        # 重启第一拍读不到主账时，临时份额按当时权益起算。只留同一指纹、同仓同钱包的连续观测。
        if gap and not digest and nav["sure"]:
            if old is None:
                try: nav["origin"] = self.tip.read_text()
                except (OSError, ValueError): pass
            elif old.get("origin") and all(nav[k] == old[k] for k in ("held", "wallet", "ledger")):
                nav["origin"] = old["origin"]
        if gap and digest and old:
            keep_quote(nav, old)
            if observed: nav["observed"] = observed
        row = entry(nav, seq, digest)
        self.watched = nav, seq, digest  # 主账写成前，本拍仍接着旧指纹。
        if gap:
            if not self.retry_line: put(line, encode(row) + b"\n")
            return False
        # 新高那拍首次写入失败，重启会丢峰值。只补失败的原件一次，仍停发这一拍，已全停先撤平。
        for path, raw in ((self.journal, encode(row) + b"\n"), (self.tip, row["digest"].encode())):
            try: put(path, raw)
            except OSError:
                if init or self.halted: raise
                retried = True
                try: put(path, raw)
                except OSError:
                    if path == self.journal: put(line, raw)
                    return False
            if path == self.journal:
                self.last = row["digest"]
                self.watched = nav, seq + 1, self.last
        line.unlink(missing_ok=True)
        if retried: return False
        self.until = nav["at"] + self.interval * 2
        if not (self.halted or nav["sure"]): self.why = "钱在途"  # 净值算出来了，划转或交收还没对平
        return nav["at"] <= time.time() <= self.until and nav["sure"]

    def close_only(self, s, q):
        return dict(symbol=s, side="SELL" if F(q) > 0 else "BUY", type="MARKET", quantity=q.lstrip("-"), reduceOnly="true")

    def config(self):
        # 演练的交易库是空的，守护读的却是正式账户。dry_run 不是明写的 false，一张单也不发。
        config = self.ft.show_config()
        self.real = config.get("dry_run") is False
        self.isolated = config.get("margin_mode") == "isolated"
        return config

    def clear(self):
        try: self.ft.stopbuy()
        except Exception: pass
        try:
            trades = self.ft.status()
            if not isinstance(trades, list): raise ValueError
            exit_each(self.ft, trades)
            state, *left, consistent = self.mend()
            if left[2] or not consistent: raise ValueError  # 还有仓或未确认归零
        except Exception:
            self.take_over()
            raise
        self.silent = None
        return left[:4] == [[], [], {}, []] and state == "paused"

    def take_over(self):
        # 全停后 Freqtrade 连续 3 分钟没应答，撤平没人执行，守护直接只减仓平掉，隔 60 秒再发。
        # 没全停，Freqtrade 不应答或循环卡住满 3 分钟，只平没有合格止损的仓。它还在应答时，裸仓由 mend 逐仓计时。
        # 是不是正式的看 LIVE_GUARD，只有 compose.yaml 写 1，演练盖成 0。读到过 dry_run 不是 false 就不接管；重启后一次都没读到的照样接管，不然它起不来就没人平仓。
        now = time.monotonic()
        if self.silent is None: self.silent = now
        due = now - self.silent >= 180
        if self.halted or due:
            try: self.config()
            except Exception: pass
        if not due or self.real is False or os.getenv("LIVE_GUARD") != "1": return
        orders, stops, held, _, _ = venue(self.ex, None)
        self.silent = now - 120
        for s, q in held.items():
            if not self.halted and any(protects(o, s, F(q)) for o in stops): continue
            left = abs(F(q)) - moving(orders, s, F(q))
            if not left or time.time() - self.closed.get((s, F(q)), -60) < 60: continue
            if not self.halted: self.event("unresolved", "Freqtrade 停了三分钟以上，守护接管没有止损的仓 " + s)
            self.closed[s, F(q)] = self.astray[("平仓", s, F(q))] = time.time()
            try: self.ex.fapiPrivatePostOrder(self.close_only(s, plain(left if F(q) > 0 else -left)))
            except Exception: continue

    def mend(self, alive=False):
        # 读两边，收拾发单没回音留下的三种：库外的仓只减仓平掉，库外的止损撤掉，交易所比库里少的仓叫 Freqtrade 对账。
        # 成交回执迟到，实仓比库里多时只平多出的部分。此时让 Freqtrade 重算旧单会把部分成交的退出当作已平光（2026.11 实测）。
        # 同一样连着 60 秒都在才动手，没成隔 60 秒再试。仓的数量变了重新数。正常开仓从成交到入库只要几秒，不会误平。
        # 有一样读不到就不动手。两次读全隔了 60 秒以上，中间没人看着，也重新数。
        state = self.config()["state"]
        orders, stops, held, trades, conflicts = venue(self.ex, self.ft)
        now = time.time()
        if not 0 <= now - self.looked < 60: self.astray, self.naked = {}, {}
        self.looked = now
        amounts = {s: F(q) for s, q in held.items()}
        local = {symbol(t): F(str(t["amount"])) * (-1 if t["is_short"] else 1) for t in trades}
        active = {(symbol(t), o["order_id"]) for t in trades for o in t["orders"] if o["is_open"]}
        # 同一单号的回执冲突时，不能拿它证明有保护，也不撤它。其他单照常处理。
        by_id = {}
        for o in stops:
            if not isinstance(o, dict) or type(o.get("algoId")) not in (int, str) or not o["algoId"]:
                by_id[None] = None
                continue
            key = str(o["algoId"])
            old = by_id.setdefault(key, o)
            if old is o or old is None: continue
            # 单号可能是整数或字符串。其余字段严格区分布尔值和数字。
            try:
                if encode(old) == encode(dict(o, algoId=old["algoId"])): continue
            except (TypeError, ValueError): pass
            by_id[key] = None
        known = [o for o in by_id.values() if o and isinstance(o.get("symbol"), str) and o["symbol"]]
        kept = {s for s, q in amounts.items() if any((s, str(o["algoId"])) in active and protects(o, s, q) for o in known)}
        extra = {s: amounts[s] - local.get(s, 0) for s in held if s not in local or (amounts[s] - local[s]) * local[s] > 0}
        # 主程序仍在应答，给它三分钟补止损或平仓。整仓接管时沿用在途扣减和上次发单时间。
        ids = {symbol(t): t.get("trade_id") for t in trades}
        self.naked = {(s, q, ids[s]): self.naked.get((s, q, ids[s]), now) for s, q in amounts.items()
                      if alive and self.real and os.getenv("LIVE_GUARD") == "1" and s in ids
                      and not any(protects(o, s, q) for o in known)}
        for (s, q, _), since in self.naked.items():
            if now - since >= 180:
                extra[s] = q
                self.astray[("平仓", s, q)] = self.closed.get((s, q), since)
        # 整仓都是库外的，数量照抄交易所，只减仓的单平不过头。只多一截的，先扣掉还在撮合的再补发，不然会平到库里那份。
        rest = {s: more - moving(orders, s, more) * (1 if more > 0 else -1) for s, more in extra.items()}
        jobs = {("平仓", s, more): rest[s] != 0 and (self.ex.fapiPrivatePostOrder, self.close_only(s, plain(rest[s]) if s in local else held[s]))
                for s, more in extra.items()}
        # 库外的止损可能是这个仓唯一的保护。库里那张已经护住全仓，或两边都没有这个仓了，才撤；不然只记着。
        candidates = [o for o in known if (o["symbol"], str(o["algoId"])) not in active and o["symbol"] not in conflicts]
        verify = {str(o["algoId"]) for o in candidates if o.get("reduceOnly") is not False or o.get("closePosition") is not False}
        jobs |= {("撤止损", str(o["algoId"])): (o["symbol"] in kept or o["symbol"] not in {**amounts, **local}) and (
                     self.ex.fapiPrivateDeleteAlgoOrder, dict(symbol=o["symbol"], algoId=o["algoId"]))
                 for o in candidates if None not in conflicts or str(o["algoId"]) not in verify}
        jobs |= {("对账", t["trade_id"]): (self.ft._post, f"trades/{t['trade_id']}/reload")
                 for t in trades if abs(amounts.get(symbol(t), 0)) < abs(local[symbol(t)])}
        self.astray = {k: self.astray.get(k, now) for k in jobs}
        if due := {k: job for k, job in jobs.items() if job and now - self.astray[k] >= 60}:
            # 平仓先走。锁后不采净值，只在确有待撤保护单时取一次新账户快照。
            rows, checked, sent = None, False, []
            for k, (call, what) in due.items() if self.real else ():
                if k[0] == "撤止损" and k[1] in verify:
                    try:
                        if not checked:
                            checked = True
                            rows = self.ex.fapiPrivateV2GetAccount()["positions"]
                        s = what["symbol"]
                        if not isinstance(rows, list) or not all(isinstance(p.get("symbol"), str) and p["symbol"] for p in rows): continue
                        account, bad = holdings([p for p in rows if p["symbol"] == s])
                        if bad or F(account.get(s, 0)) != amounts.get(s, 0): continue
                    except Exception: continue
                self.astray[k] = time.time()
                if k[0] == "平仓": self.closed[k[1:]] = self.astray[k]
                sent.append(k)
                try: call(what)
                except Exception: continue  # 一样没成不挡别的
            if sent or not self.real: self.event("unresolved", ("守护收尾 " if self.real else "演练只记 ") + "、".join(f"{k[0]} {k[1]}" for k in sent or due))
        return state, orders, stops, amounts, trades, local, active, len(known) == len(by_id), not conflicts

    def covered(self):
        # 交易循环卡住也会显示 running。先核心跳，避免交易库同时失联时跳过接管。
        try:
            beat = self.ft.health().get("last_process_ts")
            alive = bool(beat) and abs(time.time() - beat) < 120
        except Exception: alive = False
        if alive: self.silent = None
        else:
            try: self.take_over()
            except Exception: pass  # 接管失败也继续撤平无人认领的订单
        state, orders, stops, amounts, trades, local, active, clear_ids, consistent = self.mend(alive)
        if state == "stopped": self.ft.start()  # 开仓照样要许可
        if not clear_ids:
            self.event("unresolved", "保护委托回执冲突，请核实")
            remote = set()
        else:
            remote = {(o["symbol"], str(o["orderId"])) for o in orders} | {(o["symbol"], str(o["algoId"])) for o in stops}
        if amounts.keys() - local.keys() or remote - active:
            self.event("unresolved", "交易所持仓或委托未能由交易库接管，请核实")
            return False
        if not clear_ids: return False
        missing = {s for s, q in amounts.items() if not any(protects(o, s, q) for o in stops)}
        # 同一仓多挂了一张也合格的，两张都只减仓，不挡开仓。不合格的一张都不许有。
        fit = all(o["symbol"] in amounts and protects(o, o["symbol"], amounts[o["symbol"]]) for o in stops)
        self.isolated = self.isolated and consistent and self.isolated_held == amounts
        return (alive and not orders and not missing and fit and len(amounts) == len(trades)
                and active == remote
                and local == amounts and state == "running")

    def receipt(self, result, previous):
        if result == "margin": return f"margin {self.last}"  # 只认持仓、止损核完的这一拍账。
        if result != previous: return result

    def key_allowed(self):
        # 已读到的异常跨重启保留，只在两项都正常时恢复。接口超时本身不挡许可，退出已经先处理。
        if os.getenv("LIVE_GUARD") != "1": return True
        def midnight(stamp): return ((stamp + 32400) // 86400 + 1) * 86400 - 32400
        now = int(time.time())
        missed, restricted = self.root / ".key-unread", self.root / ".restricted"
        if not self.audit_at:
            # 换版不能重置未读到的时长，也不能让重启变成每拍重试。只记时刻，-1 表示已提醒。
            try:
                since, last, *due = map(int, missed.read_text().split())
                if -1 <= since <= last <= now:
                    self.unread, self.audit_at = since, max(min(last + 3600, midnight(last)), due[0] if due else 0)
            except (OSError, ValueError): pass
        if now >= max(self.read_after, self.audit_at):
            self.audit_at = min(now + 3600, midnight(now))
            try:
                wait, self.ex.timeout = self.ex.timeout, 1000
                try: r = self.ex.sapiGetAccountApiRestrictions()
                finally: self.ex.timeout = wait
                fields = (("enableWithdrawals", True), ("ipRestrict", False))
                bad = "、".join(k for k, unsafe in fields if r.get(k) is unsafe)
                if not bad and any(type(r.get(k)) is not bool for k, _ in fields): raise ValueError
            except Exception:
                if self.unread is None: self.unread = now
                if self.unread >= 0 and now - self.unread >= 86400:
                    self.event(*(notice := ("unresolved", "连续 24 小时未读到权限")))
                    if notice in self.reported: self.unread = -1
                try: put(missed, f"{self.unread} {now} {self.audit_at}")
                except OSError: pass
            else:
                self.unread, self.bad_key = None, bad
                try: missed.unlink(missing_ok=True)
                except OSError: pass
                self.audit_at = midnight(now)
                if not bad: restricted.unlink(missing_ok=True)
        if self.bad_key:
            self.event("unresolved", self.bad_key)
            if not restricted.exists():
                try: put(restricted, self.bad_key)
                except OSError: restricted.touch()  # 写不下内容也先留下停发标记，防重启漏掉已知异常。
            return False
        return not restricted.exists()

    def step(self, init=False):
        # why 记这一拍最先没过的那一步，只进日志，不参与判断。到线全停、净值断档算取净值没过，撤旧许可出错算写许可。
        self.until = 0
        self.why, begin = "写许可", time.monotonic()
        try:
            self.halted |= (self.root / "halt").exists()
            gate = os.open(self.root, os.O_RDONLY)
            try:
                if not self.halted: fcntl.flock(gate, fcntl.LOCK_EX)
                self.writer.truncate(0)
            finally: os.close(gate)
            self.why, begin = "取净值", time.monotonic()
            valid = not self.halted and self.update(init)
        except Exception:
            valid = False
        self.why = cause(self.why, begin)
        if init:
            if not valid: raise ValueError("未建立新账")
            return "initialized"
        if self.halted:
            try: self.keep_lock()
            except Exception: pass
            try:
                if self.clear():
                    self.paused = None
                    return "flat"
            except Exception: pass
            self.event("unresolved", "全停撤平未确认，继续重试")
        else:
            check, held, margin = time.monotonic(), False, False
            try:
                timely = (held := self.covered()) and time.time() <= self.until
                margin = timely and not self.isolated
                allowed = self.key_allowed()
                if valid and timely and not margin and allowed and self.read_after <= time.time() <= self.until:
                    self.writer.write(str(self.until).encode())
                    self.writer.flush()
                    self.reported.clear()
                    self.paused = None
                    return "ready"
            except Exception: pass
            # 许可只管取净值后的两拍，所以写许可从取净值算起。11 秒以上是整拍太慢、净值过期，短的是写不进去。
            if margin: self.why = "逐仓未核平"
            elif valid: self.why = cause("写许可", begin) if held else cause("对持仓", check)
        self.paused = self.paused or time.time()
        if time.time() - self.paused >= 600: self.event("stuck", "开仓许可停发满 10 分钟，守护没能自己恢复，请核实")
        return "halt" if self.halted else "margin" if margin else "hold"

def export(root, client):
    # 原生交易记录每分钟落一份，由 Mac mini 备份取走。净额、手续费、资金费和标签都在里面。
    while True:
        try: put(root / "trades.json", encode(client.trades(limit=99999, order_by_id=False)["trades"] + client.status()))
        except Exception: pass
        time.sleep(60)

def main():
    import ccxt
    from freqtrade_client.ft_rest_client import FtRestClient
    parser = argparse.ArgumentParser()
    parser.add_argument("--init", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    cfg = json.loads(Path(os.getenv("FT_PRIVATE_CONFIG", "/run/secrets/ft.json")).read_bytes())
    ex, api = cfg["exchange"], cfg["api_server"]
    # ccxt 默认每点权重等 50 毫秒，一拍光排队就要 6 秒，许可断断续续。本机拿真 ccxt 配 20 毫秒的假接口实测：50 是 6.1 秒，10 是 1.7 秒。
    venue_api = ccxt.binanceusdm(dict(apiKey=ex["key"], secret=ex["secret"], rateLimit=10))
    endpoint = os.getenv("FT_URL", "http://127.0.0.1:8080"), api["username"], api["password"]
    with Guard(os.getenv("RISK_DIR", "/freqtrade/user_data/risk"), venue_api, FtRestClient(*endpoint)) as guard:
        if args.init:
            print(guard.step(init=True))
            return
        Thread(target=export, args=(guard.root, FtRestClient(*endpoint)), daemon=True).start()
        last = None
        while True:
            result = guard.step()
            if line := guard.receipt(result, last):
                # 停发时先写原因再写状态，最后一行始终是状态。重启前可能正发着，所以第一拍就停的也写。
                if result != "ready" and last in (None, "ready"): print(guard.why)
                print(line, flush=True)
                last = result
            time.sleep(guard.interval)

if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("全停服务异常，请检查本机配置、状态和运行权限") from None
