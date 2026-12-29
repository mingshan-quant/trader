"""原生缺口：全账户单位净值永久锁及撤平读回。发单没回音留下的仓和止损，交易库不认，由守护只减仓收尾。导出线程只读交易记录，不发委托。"""
import argparse, fcntl, json, os, re, time
from email.utils import parsedate_to_datetime
from threading import Thread
from decimal import Decimal
from fractions import Fraction as F
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from .nav import sample, snapshot, replace_file as put, encode, holdings, whole, price, highest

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

class Guard:
    # 正式的 6 秒看一次。一拍权重按币安文档约 122，ccxt 自己算是 114，隔 6 秒再来，每分钟约 1000，币安上限 2400。
    # 演练和验收写 30，一个每分钟约 230：几个守护共用一个出口，合起来超过上限会封 IP，封了连平仓都发不出去。
    interval = int(os.getenv("GUARD_SECONDS", "6"))

    def __init__(self, directory, exchange, client):
        self.root, self.ex, self.ft = Path(directory), exchange, client
        self.journal, self.tip = self.root / "journal.ndjson", self.root / ".tip"
        self.halted, self.reported, self.last = False, set(), None
        self.line, self.parent, self.reserve = None, None, self.root / ".line"  # 只供断档时比线，绝不拿来当主账发许可
        self.owed = False  # 到线了，锁还没写成。旧账里记着锁、标记却没有的不算，那是断档，等明山看
        # astray 记每样对不上的从什么时候起，looked 是上次两边都读全的时候，real 是最近一次读到的 dry_run 是不是明写的 false。
        self.astray, self.looked, self.real = {}, 0, None
        self.paused = self.silent = None
        self.closed, self.naked, self.asked = {}, {}, set()
        self.read_after = 0

    def __enter__(self):
        self.root.mkdir(parents=True, exist_ok=True)
        self.writer = (self.root / ".writer").open("a+b")
        try:
            fcntl.flock(self.writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.writer.truncate(0)
            try: (self.root / "events").mkdir(exist_ok=True)
            except OSError: pass  # 提醒目录坏了也要先撤平
            self.notice = True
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
            self.read_after = max(self.read_after, until)
            try: put(self.retry, str(self.read_after))
            except OSError: pass
        return reply

    def event(self, kind, reason):
        if (kind, reason) in self.reported: return
        uid = uuid4().hex
        data = encode(dict(id=uid, ts=int(time.time()), kind=kind, reason=reason,
                           side="", quantity="", symbol=""))
        if kind in ("halt", "continuity"):
            marker = self.root / kind
            if marker.exists() and not self.owed:
                self.reported.add((kind, reason))
                return
            try: marker.exists() or put(marker, data)
            except OSError:
                if kind != "halt": raise
                os.link(self.tip, marker)  # 盘满写不进新文件，给现成的指纹文件加个名字当锁
        try:
            (self.root / "events").mkdir(exist_ok=True)
            put(self.root / "events" / (uid + ".json"), data)
        except OSError:
            if kind == "unlock": raise
            return  # 守护下一拍再写
        self.reported.add((kind, reason))

    def lock(self):
        self.owed = True
        self.event(*(told := ("halt", "单位净值回撤达到触发线，全停")))
        self.owed = told not in self.reported

    def restore(self):
        nav, self.lag = None, False
        try:
            _, state, digest, prev = snapshot(self.journal)
            self.halted |= state["nav"]["locked"]
            # 账换上了、收尾才出错的，手里还是上一份指纹。这份账正好接着它，也算连续。
            if self.halted or (tip := self.tip.read_text()) not in (digest, prev or None) or self.last not in (None, digest, prev or None):
                raise ValueError
            nav = state["nav"]
            if time.time() - nav["at"] > 88 * 86400: raise ValueError
            if tip != digest and not (self.root / "continuity").exists():
                # 指纹若连续落后两次，重启时就没法证明这本账的来源。先追平，失败则只保存判线副本。
                try: put(self.tip, digest)
                except OSError: self.lag = True
            return nav, state["sequence"], digest
        except Exception as exc:
            # 文件没了才是断档。磁盘一时读不出，只停发这一拍，下一拍再读。都不给指纹。指纹对不上的账可能是另一本，不拿来比线。
            if not isinstance(exc, OSError) or isinstance(exc, FileNotFoundError):
                try: self.event("continuity", "净值记录无法证明连续，请明山处理")
                except OSError: pass  # 下一拍再写，不挡比线
            return nav, 0, None

    def update(self, init):
        if init:
            if self.journal.exists() or self.tip.exists() or any((self.root / "events").iterdir()):
                raise ValueError
            old, seq, digest = None, 0, ""
        else:
            old, seq, digest = self.restore()
            if self.halted: return False
        # 断档和流水查不到，都只停发许可，20% 线照比：在内存里一拍接一拍，没有信得过的旧账就从当时的权益起算。旧账一个字不动，留给明山对。
        gap = digest is None or (self.root / "continuity").exists() or (not init and self.lag)
        # 只续同一本账。断档不碰旧账、指纹或标记。峰值、份额和流水游标一起续，避免恢复后错算期间的划转。
        if self.line and digest and self.parent != digest:
            self.line = None
        if not init and self.line is None:
            try:
                if self.reserve.exists():
                    _, saved, _, parent = snapshot(self.reserve)
                    if parent == digest: self.line = saved["nav"]
            except FileNotFoundError: pass
            except Exception:
                gap = True
                try: self.event("continuity", "上一次判线记录无法确认，请明山处理")
                except OSError: pass
        base = self.line or old
        if base and base["locked"]:
            self.halted = True
            self.lock()
            return False
        line = () if init else (base,)
        nav = sample(self.ex, base, *line)
        if nav["locked"]:
            # 漏报仓位会假跌，立即复读核实。仓位没有减少时，真实触线后反弹仍须锁，复读失败也锁。
            wait, self.ex.timeout = self.ex.timeout, 1000
            try:
                proof = dict(at=nav["ms"], waiting=(base or {}).get("held", {}))
                again = sample(self.ex, base, *(line if "blind" in nav else ()), proof=proof)
                corrected = False
                if not nav["sure"] and nav["wallet"] == again["wallet"]:
                    # 复读才查到划转时，按已对清的份额重判第一次。
                    corrected = (again["sure"] and nav["ledger"] != again["ledger"]
                                 and 5 * F(nav["value"]) * F(nav["shares"]) > 4 * F(again["shares"]) * F(nav["peak"]))
                    # 减仓下一拍单独到账。若复读才分清交收与入金，要按初读权益换份额，不用反弹后的价格。
                    pending = nav.get("pending_nav", {}).get("points", [])
                    if (base and base.get("sure") and base.get("reduced") and len(pending) == 1
                            and len(base.get("late_cut", {}).get("points", [])) == 1
                            and base["held"] == nav["held"] == again["held"] and base["ledger"] == nav["ledger"]
                            and F(pending[0][2]) > 0):
                        fresh = again["ledger"][len(base["ledger"]):]
                        paid = set(again["paid"]) - set(base["paid"])
                        hour = nav["ms"] // 3600000 * 3600000
                        possible = hour >= max(base["born"], base["base"] - 600000)
                        waiting = sorted(set(base["held"]) - set(proof.get("funded", []))) if len(base["held"]) > 1 else []
                        # 盈利扣佣金正好等于钱包增量时，已见的一组划转和资金费可能相抵。
                        # 余额相符也不能漏掉其他仓的交收。保留首读，等当时的流水齐了再复核。
                        split = possible and proof.get("net") == F(pending[0][2]) and (waiting or not again["sure"])
                        if split or (again["sure"] and not fresh and any(k.startswith("REALIZED_PNL") for k in paid)):
                            corrected = 5 * F(pending[0][1]) > 4 * F(base["shares"]) * highest(base)
                            if corrected and possible:
                                again["credit_low"] = dict(after=base["ms"], at=nav["ms"], low=pending[0][1],
                                    units=base["shares"], mark=base["value"], top=str(highest(base)),
                                    offset=len(base["ledger"]), waiting=waiting, wallet=again["wallet"], fees=proof.get("fees", {}),
                                    settled=[k for k in base["paid"] if k.startswith("FUNDING_FEE")])
                                again["sure"] = False
                        elif again["sure"] and fresh and all(base["ms"] < r["ms"] <= nav["ms"] for r in fresh):
                            cash = [F(r["amount"]) for r in fresh]
                            units, first = price(F(base["shares"]), F(base["value"]), F(pending[0][1]),
                                             sum(max(0, x) for x in cash), sum(min(0, x) for x in cash))
                            corrected = 5 * first > 4 * highest(base)
                            if corrected:
                                # 后续仍按首读换出的份额判线，复读只更新当前的含浮盈亏权益。
                                mark = F(again["value"]) * F(again["shares"]) / units
                                again.update(shares=str(units), value=str(mark), peak=str(max(F(again["peak"]), mark)))
                                again["locked"] |= 5 * mark <= 4 * highest(again)
                if again["locked"] or corrected or (not whole(base or {}, nav["held"]) and whole(base or {}, again["held"])):
                    nav = again
            except Exception: pass
            finally: self.ex.timeout = wait
        gap |= nav.pop("blind", False)
        self.halted |= nav["locked"]
        self.line, self.parent = nav, digest or self.parent
        if self.halted:
            try: self.lock()
            except OSError: pass
        self.isolated_held = {s: F(q) for s, q in nav["held"].items()} if nav.pop("isolated") else None
        row = dict(state=dict(sequence=seq + 1, nav=nav), ts=int(time.time()), prev=self.parent or digest)
        row["digest"] = sha256(encode(row)).hexdigest()
        raw = encode(row) + b"\n"
        if not gap:
            # 同一个快照最多补写一次，写过未确认也不发许可。已到线则先撤平。
            for attempt in range(2):
                try:
                    put(self.journal, raw)
                    self.last = row["digest"]
                    put(self.tip, self.last.encode())
                    self.parent = self.last
                    if attempt: return False
                    break
                except OSError:
                    if self.halted or attempt:
                        gap = True
                        break
        if gap:
            try: put(self.reserve, raw)
            except OSError:
                try: self.event("continuity", "净值记录未能保存，停发许可")
                except OSError:
                    try: os.link(self.tip, self.root / "continuity")
                    except OSError: pass
            return False
        self.reserve.unlink(missing_ok=True)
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
        # 是不是正式的看 LIVE_GUARD，只有 compose.yaml 写 1，演练盖成 0。读到过 dry_run 不是 false 就不接管；重启后一次都没读到的照样接管，不然它起不来就没人平仓。
        now = time.monotonic()
        if self.silent is None: self.silent = now
        try: self.config()
        except Exception: pass
        if self.real is False or os.getenv("LIVE_GUARD") != "1": return
        if now - self.silent < 180:
            if self.naked:
                orders, stops, held, _, _ = venue(self.ex, None)
                self.protect(orders, stops, held, [])
            return
        orders, _, held, _, _ = venue(self.ex, None)
        self.silent = now - 120
        for s, q in held.items(): self.reduce(orders, s, F(q))

    def reduce(self, orders, s, q):
        # 半成的只补未覆盖的余量。没回音也先记下这一笔，下一拍不重发。
        left = abs(q) - moving(orders, s, q)
        if not left or time.time() - self.closed.get((s, q), -60) < 60: return
        self.closed[s, q] = self.astray[("平仓", s, q)] = time.time()
        try: self.ex.fapiPrivatePostOrder(self.close_only(s, plain(left if q > 0 else -left)))
        except Exception: pass
        return True

    def protect(self, orders, stops, held, trades):
        # 和全停后三分钟接管分别计时。只有足额止损恢复、仓消失或反向，才重新数裸仓的 30 秒。
        now = time.monotonic()
        missing = {(s, F(q) > 0) for s, q in held.items() if not any(protects(o, s, F(q)) for o in stops)}
        self.naked = {k: self.naked.get(k, now) for k in missing}
        self.asked.intersection_update(missing)
        for k, since in self.naked.items():
            if now - since < 30: continue
            s = k[0]
            q = F(held[s])
            if time.time() - self.closed.get((s, q), -60) < 60: continue
            t = next((t for t in trades if symbol(t) == s and bool(t["is_short"]) == (q < 0)), None)
            # 交易库里的仓仍有足额止损，库外的加仓交给守护只减掉多出的一截。
            if t and 0 < (local := F(str(t["amount"]))) < abs(q):
                booked = local if q > 0 else -local
                if any(protects(o, s, booked) for o in stops):
                    if self.reduce(orders, s, q - booked): self.event("unresolved", "守护收尾 " + s)
                    continue
            if t and self.alive and k not in self.asked and not moving(orders, s, q):
                self.asked.add(k)
                exit_each(self.ft, [t])
                continue  # 下一拍复核交易所余仓、在途单和补挂的止损再决定接管
            self.reduce(orders, s, q)
            self.event("unresolved", "守护接管没有止损的仓 " + s)

    def mend(self):
        # 读两边，收拾发单没回音留下的三种：库外的仓只减仓平掉，库外的止损撤掉，交易所比库里少的仓叫 Freqtrade 对账。
        # 加仓没回音，多出来的那一截也是库外的，没有止损护着，只平这一截。不能叫 Freqtrade 对账去补：它会把以前减仓的旧单重算一遍，减掉一半的那种当成平光（2026.11 实测）。
        # 同一样连着 60 秒都在才动手，没成隔 60 秒再试。仓的数量变了重新数。正常开仓从成交到入库只要几秒，不会误平。
        # 有一样读不到就不动手。两次读全隔了 60 秒以上，中间没人看着，也重新数。
        if not self.halted and os.getenv("LIVE_GUARD") == "1":
            # 交易库或本机接口失联，仍单独向交易所核止损。复用这组读数，不再多查一轮。
            state = trades = None
            try:
                state = self.config()["state"]
                trades = self.ft.status()
            except Exception: pass
            orders, stops, held, _, conflicts = venue(self.ex, None)
            if self.real is not False:
                self.protect(orders, stops, held, trades if isinstance(trades, list) else [])
            if not isinstance(trades, list) or state is None: raise ValueError
        else:
            state = self.config()["state"]
            orders, stops, held, trades, conflicts = venue(self.ex, self.ft)
        now = time.time()
        if not 0 <= now - self.looked < 60: self.astray = {}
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
                if k[0] == "平仓" and not self.halted:
                    symbol_key = k[1], amounts[k[1]]
                    if (k[1], symbol_key[1] > 0) in self.asked or now - self.closed.get(symbol_key, -60) < 60: continue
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

    def awake(self):
        # 交易循环卡住时状态照样写 running，到点平仓、移动止损和补止损却都不做。钟往回拨过，心跳落在未来，也不算新鲜。
        try: self.alive = abs(time.time() - (self.ft.health().get("last_process_ts") or 0)) < 120
        except Exception: self.alive = False
        if self.alive: self.silent = None
        elif self.silent is None: self.silent = time.monotonic()

    def covered(self):
        state, orders, stops, amounts, trades, local, active, clear_ids, consistent = self.mend()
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
        return (self.alive and not orders and not missing and fit and len(amounts) == len(trades)
                and active == remote
                and local == amounts and state == "running")

    def receipt(self, result, previous):
        if result == "margin": return f"margin {self.last}"  # 只认持仓、止损核完的这一拍账。
        if result != previous: return result

    def step(self, init=False):
        # why 记这一拍最先没过的那一步，只进日志，不参与判断。到线全停、净值断档算取净值没过，撤旧许可出错算写许可。
        self.until = 0
        self.why, begin = "写许可", time.monotonic()
        try:
            self.halted |= (self.root / "halt").exists()
            gate = os.open(self.root, os.O_RDONLY)
            try:
                # 等在途的开仓请求回来，最多 3 秒。还没回来，照样往下比 20% 线，这一拍不发许可。
                busy = not self.halted
                while busy:
                    try: busy = fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        left = begin + 3 - time.monotonic()
                        if left <= 0: break
                        time.sleep(min(.1, left))
                self.writer.truncate(0)
            finally: os.close(gate)
            self.why, begin = "取净值", time.monotonic()
            valid = not self.halted and self.update(init) and not busy
            if busy: self.why = "开仓请求没回来，取净值"
        except Exception:
            valid = False
        self.why = cause(self.why, begin)
        if init:
            if not valid: raise ValueError("未建立新账")
            return "initialized"
        if self.halted:
            try:
                marker = self.root / "halt"
                if self.line and self.line["locked"] and not marker.exists():
                    self.reported.clear()
                    self.lock()
                if self.notice and marker.exists():
                    data = marker.read_bytes()
                    uid = json.loads(data)["id"]
                    if not re.fullmatch("[a-f0-9]{32}", uid): raise ValueError
                    events = self.root / "events"
                    events.mkdir(exist_ok=True)
                    receipt = events / (uid + ".json")
                    if not receipt.exists(): put(receipt, data)
                    self.notice = False
            except Exception: pass
            try: self.owed and self.lock()  # 到线那一拍没写成的，每拍补写到成。锁不能只在内存里
            except Exception: pass
            try:
                if self.clear():
                    self.paused = None
                    return "flat"
            except Exception: pass
            self.event("unresolved", "全停撤平未确认，继续重试")
        else:
            check, held, margin = time.monotonic(), False, False
            try: self.awake()
            except Exception: pass
            try:
                timely = (held := self.covered()) and time.time() <= self.until
                margin = timely and not self.isolated
                if valid and timely and not margin and time.time() >= self.read_after:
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
