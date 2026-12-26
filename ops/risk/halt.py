"""原生缺口：全账户单位净值永久锁及撤平读回。发单没回音留下的仓和止损，交易库不认，由守护只减仓收尾。导出线程只读交易记录，不发委托。"""
import argparse, fcntl, json, os, time
from threading import Thread
from decimal import Decimal
from fractions import Fraction as F
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

from .nav import at_limit, sample, snapshot, replace_file as put, encode

HALT = ("halt", "单位净值回撤达到触发线，全停")
GAP = ("continuity", "净值记录无法证明连续，请明山处理")

def venue(ex, client):
    # 交易所和交易库一起读，有一样读不全就不算。数量留交易所的原文，平仓照抄，不经浮点。
    orders = ex.fapiPrivateGetOpenOrders()
    stops = ex.fapiPrivateGetOpenAlgoOrders()
    positions = ex.fapiPrivateV3GetPositionRisk()
    trades = client.status() if client is not None else []
    if not all(isinstance(v, list) for v in (orders, stops, positions, trades)):
        raise ValueError
    return orders, stops, {p["symbol"]: p["positionAmt"] for p in positions if F(p["positionAmt"])}, trades

def protects(order, symbol, amount):
    return (order.get("symbol") == symbol and order.get("algoStatus") == "NEW"
            and order.get("orderType") == "STOP_MARKET" and order.get("workingType") == "MARK_PRICE"
            and order.get("side") == ("SELL" if amount > 0 else "BUY")
            and F(order["triggerPrice"]) > 0 and (order.get("closePosition") is True
            or order.get("reduceOnly") is True and F(order["quantity"]) >= abs(amount)))

def moving(orders, s, amount):
    # 这个仓已经发出去、还在撮合的市价减仓一共还剩多少，最多算到 amount。有一张余量读不清就当全在路上，只等这一仓，不挡其他仓退出。
    left = F(0)
    for o in orders:
        if (o.get("symbol") == s and o.get("type") == "MARKET" and o.get("reduceOnly") is True
                and o.get("status") in ("NEW", "PARTIALLY_FILLED") and o.get("side") == ("SELL" if amount > 0 else "BUY")):
            try:
                total, done = F(o["origQty"]), F(o["executedQty"])
                if not 0 <= done < total: return abs(amount)
                left += total - done
            except (KeyError, TypeError, ValueError, ArithmeticError): return abs(amount)
    return min(left, abs(amount))

def plain(q):
    return f"{Decimal(q.numerator) / q.denominator:f}"

def symbol(trade):
    return trade["pair"].split(":")[0].replace("/", "")

def amount_of(trade):
    return F(str(trade["amount"])) * (-1 if trade["is_short"] else 1)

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
        self.owed = None  # 先落锁，提醒没写成就补。只在旧账里见到的锁按断档处理。
        # real 为 None 表示本进程还没连上过，明示演练或配置缺项为 False。
        self.astray, self.looked, self.real = {}, 0, None
        self.closing, self.native_until = {}, {}
        self.paused = self.takeover_at = None

    def __enter__(self):
        self.root.mkdir(parents=True, exist_ok=True)
        self.writer = (self.root / ".writer").open("a+b")
        try:
            fcntl.flock(self.writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.writer.truncate(0)
            (self.root / "events").mkdir(exist_ok=True)
            return self
        except BaseException:
            self.writer.close()
            raise

    def __exit__(self, *args):
        self.writer.close()

    def event(self, kind, reason, *, peak_floor=None):
        if (kind, reason) in self.reported: return
        note = dict(id=uuid4().hex, ts=int(time.time()), kind=kind, reason=reason, side="", quantity="", symbol="")
        if kind == "continuity" and isinstance(peak_floor, str):
            note["peak_floor"] = peak_floor
        if kind in ("halt", "continuity"):
            self.owed = kind, reason
            marker = self.root / kind
            if not marker.exists():
                if kind == "continuity":
                    # 换版和守护可能同时落锁，不能用退峰覆盖真断档，也不能丢了先记下的峰值。
                    put(marker, encode(note), overwrite=False)
                else:
                    try: put(marker, encode(note))
                    except OSError:
                        if not marker.exists(): os.link(self.tip, marker)  # 盘满时沿用已有的指纹文件
            # 重启时凭标记补回同一条提醒。硬链接里只有指纹，也用固定编号，不改锁的内容。
            raw = marker.read_bytes()
            try:
                saved = json.loads(raw)
                if saved["kind"] != kind or UUID(saved["id"]).hex != saved["id"]: raise ValueError
                note = saved
            except (ValueError, KeyError, TypeError, AttributeError):
                note["id"] = sha256(raw).hexdigest()[:32]
        path = self.root / "events" / (note["id"] + ".json")
        try:
            if not path.exists(): put(path, encode(note))
        except OSError:
            if kind == "unlock": raise  # 异机收到解锁事件才归档旧锁，写不成不能删锁
            return
        self.reported.add((kind, reason))
        if self.owed == (kind, reason): self.owed = None

    def restore(self):
        try:
            _, state, digest, prev = snapshot(self.journal)
            self.halted |= state["nav"]["locked"]
            # 账换上了、收尾才出错的，手里还是上一份指纹。这份账正好接着它，也算连续。
            if (self.halted or time.time() - state["nav"]["at"] > 88 * 86400
                    or self.tip.read_text() not in (digest, prev or None) or self.last not in (None, digest, prev or None)):
                raise ValueError
            return state["nav"], state["sequence"], digest
        except Exception as exc:
            # 文件没了才是断档。磁盘一时读不出，只停这一拍，下一拍再读。
            if isinstance(exc, OSError) and not isinstance(exc, FileNotFoundError): raise
            self.event(*GAP)
            raise

    def update(self, init):
        if init:
            if self.journal.exists() or self.tip.exists() or any((self.root / "events").iterdir()):
                raise ValueError
            old, seq, digest = None, 0, ""
        else:
            old, seq, digest = self.restore()
        gap = self.root / "continuity"
        blocked = gap.exists()
        if blocked:
            self.event(*GAP)
            # 只有换版核实了退峰、其余账通过 restore，才接着盯全停线。断档锁仍只归明山。
            note = json.loads(gap.read_bytes())
            if (old is None or note.get("kind") != "continuity" or not isinstance(note.get("peak_floor"), str)
                    or UUID(note["id"]).hex != note["id"] or (floor := F(note["peak_floor"])) <= 0):
                return False
            peak = max(floor, F(old["peak"]))
            old["peak"] = str(peak)
            # 换版读回前的那拍就已触线，不能等下一次取数或被反弹抹掉。
            if at_limit(F(old["value"]), peak): old["locked"] = True
        nav = old if old and old["locked"] else sample(self.ex, old)
        self.halted |= nav["locked"]
        if self.halted:
            try: self.event(*HALT)
            except OSError: pass  # 标记和硬链接都写不成，仍试着把锁写进账
        row = dict(state=dict(sequence=seq + 1, nav=nav), ts=int(time.time()), prev=digest)
        row["digest"] = sha256(encode(row)).hexdigest()
        put(self.journal, encode(row) + b"\n")
        self.last = row["digest"]  # 写成了才记。先记，写盘失败一次就对不上，成了永久断档
        put(self.tip, self.last.encode())
        self.until = nav["at"] + self.interval * 2
        if not (self.halted or nav["sure"]): self.why = "钱在途"  # 净值算出来了，划转或交收还没对平
        return not blocked and nav["at"] <= time.time() <= self.until and nav["sure"]

    def close_only(self, s, q, orders):
        amount = F(q)
        pending = moving(orders, s, amount)
        if pending == abs(amount): return None
        size = q.lstrip("-") if isinstance(q, str) and not pending else plain(abs(amount) - pending)
        return dict(symbol=s, side="SELL" if amount > 0 else "BUY", type="MARKET", quantity=size, reduceOnly="true")

    def pending(self, s):
        # 原生退出、库外收尾和接管可能同拍到期。同币发单未决，共同等满 60 秒再读回。
        return time.monotonic() < self.native_until.get(s, 0) or s in self.closing and 0 <= time.time() - self.closing[s] < 60

    def close(self, order):
        s = order["symbol"]
        if self.pending(s): return
        self.closing[s] = time.time()
        try: self.ex.fapiPrivatePostOrder(order)
        except Exception as exc:
            from ccxt import InvalidOrder, BadRequest, InsufficientFunds
            if isinstance(exc, (InvalidOrder, BadRequest, InsufficientFunds)): del self.closing[s]
            raise

    def exit_each(self, trades, orders):
        for trade in trades:
            try:
                key = str(trade["trade_id"])
                s = symbol(trade) if trade.get("pair") else None
                if self.pending(s) or orders and moving(orders, s, amount_of(trade)): continue
                try: reply = self.ft.forceexit(key, ordertype="market")
                except Exception: reply = None
                # 连接中断也可能返回 None。明确拒绝则没有在途操作，不挡下一拍。
                if s and not (isinstance(reply, dict) and ("error" in reply or "detail" in reply)):
                    self.native_until[s] = time.monotonic() + 60
            except Exception: continue  # 一仓异常不能挡住别的合约

    def config(self):
        # 演练的交易库是空的，守护读的却是正式账户。任一边说是演练都不发单。
        config = self.ft.show_config()
        # HTTP 错误也可能返回 JSON，和超时一样沿用上次已知状态，不能当成演练。
        if "dry_run" not in config and ("detail" in config or "error" in config): raise ValueError
        self.real = config.get("dry_run") is False and os.getenv("LIVE_GUARD", "1") == "1"
        return config

    def clear(self):
        if self.takeover_at is None: self.takeover_at = time.monotonic() + 180
        try: self.ft.stopbuy()
        except Exception: pass
        try: state = self.config()["state"]
        except Exception: state = None
        # 三分钟到点，先让接管重读交易所。接管读不到或没发出去的仓仍可由原生撤平。
        try: self.take_over()
        except Exception: pass
        trades = self.ft.status()
        if not isinstance(trades, list): raise ValueError
        if trades and self.real is not False and os.getenv("LIVE_GUARD") != "0":
            try: orders = [o for o in self.ex.fapiPrivateGetOpenOrders() if isinstance(o, dict)]
            except Exception: orders = ()
            self.exit_each(trades, orders)
        if state is None: raise ValueError
        state, *left = self.mend(state)
        if left[2]: raise ValueError  # 机器人能答话，仓也可能一直平不掉
        self.takeover_at = None
        return left[:4] == [[], [], {}, []] and state == "paused"

    def takeover_due(self):
        return (self.takeover_at is not None and time.monotonic() >= self.takeover_at
                and self.real is not False and os.getenv("LIVE_GUARD") == "1")

    def take_over(self):
        # 全停满 3 分钟仍未清仓，正式守护重读交易所再只减仓。重启后从未连上也接管，明示演练除外。
        if not self.takeover_due(): return
        orders, _, held, _ = venue(self.ex, None)
        self.takeover_at = time.monotonic() + 60
        for s, q in held.items():
            # 原生刚超时的仓，等满一分钟就由接管先读，避免原生反复抢在下一次接管前重发。
            if self.native_until.get(s, 0) > time.monotonic():
                self.takeover_at = min(self.takeover_at, self.native_until[s])
                continue
            try:
                if order := self.close_only(s, q, orders): self.close(order)
            except Exception: continue

    def mend(self, state=None):
        # 读两边，收拾发单没回音留下的三种：库外的仓只减仓平掉，库外的止损撤掉，交易所比库里少的仓叫 Freqtrade 对账。
        # 加仓没回音，多出来的那一截也是库外的，没有止损护着，只平这一截。不能叫 Freqtrade 对账去补：它会把以前减仓的旧单重算一遍，减掉一半的那种当成平光（2026.11 实测）。
        # 同一样连着 60 秒都在才动手，没成隔 60 秒再试。仓的数量变了重新数。正常开仓从成交到入库只要几秒，不会误平。
        # 有一样读不到就不动手。两次读全隔了 60 秒以上，中间没人看着，也重新数。
        if state is None: state = self.config()["state"]
        orders, stops, held, trades = venue(self.ex, self.ft)
        now = time.time()
        if not 0 <= now - self.looked < 60: self.astray = {}
        self.looked = now
        amounts = {s: F(q) for s, q in held.items()}
        local = {symbol(t): amount_of(t) for t in trades}
        active = {(symbol(t), o["order_id"]) for t in trades for o in t["orders"] if o["is_open"]}
        kept = {s for s, q in amounts.items() if any(protects(o, s, q) and (s, str(o["algoId"])) in active for o in stops)}
        extra = {s: amounts[s] - local.get(s, 0) for s in held if s not in local or (amounts[s] - local[s]) * local[s] > 0}
        jobs = {}
        # 接管到点就按整仓补差，避免只平库外一截，挤掉整仓退出。
        for s, more in extra.items() if not self.takeover_due() else ():
            order = self.close_only(s, more if s in local else held[s], orders)
            jobs["平仓", s, more] = order and (self.close, order)
        # 库外的止损可能是这个仓唯一的保护。库里那张已经护住全仓，或两边都没有这个仓了，才撤；不然只记着。
        jobs |= {("撤止损", o["algoId"]): (o["symbol"] in kept or o["symbol"] not in {**amounts, **local}) and (
                     self.ex.fapiPrivateDeleteAlgoOrder, dict(symbol=o["symbol"], algoId=o["algoId"]))
                 for o in stops if (o["symbol"], str(o["algoId"])) not in active}
        jobs |= {("对账", t["trade_id"]): (self.ft._post, f"trades/{t['trade_id']}/reload")
                 for t in trades if abs(amounts.get(symbol(t), 0)) < abs(local[symbol(t)])}
        self.astray = {k: self.astray.get(k, now) for k in jobs}
        if due := {k: job for k, job in jobs.items() if job and now - self.astray[k] >= 60}:
            for k, (call, what) in due.items() if self.real else ():
                self.astray[k] = now
                try: call(what)
                except Exception: continue  # 一样没成不挡别的
            self.event("unresolved", ("守护收尾 " if self.real else "演练只记 ") + "、".join(f"{k[0]} {k[1]}" for k in due))
        return state, orders, stops, amounts, trades, local, active

    def covered(self):
        state, orders, stops, amounts, trades, local, active = self.mend()
        if state == "stopped": self.ft.start()  # 这一拍仍停发许可，下一拍重新核对
        missing = {s for s, q in amounts.items() if not any(protects(o, s, q) for o in stops)}
        remote = {(o["symbol"], str(o["orderId"])) for o in orders} | {(o["symbol"], str(o["algoId"])) for o in stops}
        if amounts.keys() - local.keys() or remote - active:
            self.event("unresolved", "交易所持仓或委托未能由交易库接管，请核实")
            return False
        # 交易循环卡住时状态照样写 running，到点平仓和移动止损却都不做，这时不许再开。放在收尾和提醒后面，读不到也不挡它们。
        alive = time.time() - (self.ft.health().get("last_process_ts") or 0) < 120
        # 同一仓多挂了一张也合格的，两张都只减仓，不挡开仓。不合格的一张都不许有。
        fit = all(o["symbol"] in amounts and protects(o, o["symbol"], amounts[o["symbol"]]) for o in stops)
        return (alive and not orders and not missing and fit and len(amounts) == len(trades)
                and active == remote
                and local == amounts and state == "running")

    def step(self, init=False):
        # why 记这一拍最先没过的那一步，只进日志，不参与判断。到线全停、净值断档算取净值没过，撤旧许可出错算写许可。
        self.why, begin = "写许可", time.monotonic()
        try:
            if not self.halted and (self.root / "halt").exists():
                self.halted, self.owed = True, HALT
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
            try: self.owed and self.event(*self.owed)
            except Exception: pass
            try:
                if self.clear():
                    self.paused = None
                    return "flat"
            except Exception: pass
            self.event("unresolved", "全停撤平未确认，继续重试")
        else:
            check, held = time.monotonic(), False
            try:
                if (held := self.covered()) and valid and time.time() <= self.until and not (self.root / "continuity").exists():
                    self.writer.write(str(self.until).encode())
                    self.writer.flush()
                    self.reported.clear()
                    self.paused = None
                    return "ready"
            except Exception: pass
            # 许可只管取净值后的两拍，所以写许可从取净值算起。11 秒以上是整拍太慢、净值过期，短的是写不进去。
            if valid: self.why = cause("写许可", begin) if held else cause("对持仓", check)
        self.paused = self.paused or time.time()
        if time.time() - self.paused >= 600: self.event("stuck", "开仓许可停发满 10 分钟，守护没能自己恢复，请核实")
        return "halt" if self.halted else "hold"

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
            if result != last:
                # 停发时先写原因再写状态，最后一行始终是状态。重启前可能正发着，所以第一拍就停的也写。
                if result != "ready" and last in (None, "ready"): print(guard.why)
                print(result, flush=True)
                last = result
            time.sleep(guard.interval)

if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("全停服务异常，请检查本机配置、状态和运行权限") from None
