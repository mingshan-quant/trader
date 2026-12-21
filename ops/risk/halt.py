"""丞相本机全停。接收已核验的权益及划转，复用原账和同一 Freqtrade 的 REST。"""
from dataclasses import asdict
import fcntl
from fractions import Fraction
from hashlib import sha256
import json
import os
from pathlib import Path
from uuid import uuid4

from .nav import Nav, Policy, Unavailable, UnprovenTail, number


def _encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode()


def _sync(folder):
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _put(path, data):
    tmp = path.with_name(uuid4().hex)
    with tmp.open("xb") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)
    _sync(path.parent)


def _read(path):
    data = path.read_bytes()
    if not data.endswith(b"\n"):
        raise ValueError
    record = json.loads(data)
    tip, state = record.pop("digest"), record["state"]
    nav = state["nav"]
    if (sha256(_encode(record)).hexdigest() != tip or type(nav["locked"]) is not bool
            or Fraction(nav["peak"]) < 1 or Fraction(nav["shares"]) <= 0 or state["sequence"] < 1):
        raise ValueError
    return data, tip, state


def mirror(source, peer, expected=None):
    """只同步当前状态和划转账，不反复传历史采样。先留存锁。"""
    peer = Path(peer)
    if peer.resolve() == source.resolve():
        raise ValueError
    peer.mkdir(mode=0o700, parents=True, exist_ok=True)
    for flag in ("halt", "continuity"):
        if (source / flag).exists() and not (peer / flag).exists():
            _put(peer / flag, (source / flag).read_bytes())
    dst = peer / "journal.ndjson"
    data, tip, new = _read(source / dst.name)
    if expected is not None and tip != expected:
        raise ValueError
    if dst.exists():
        _, saved, old = _read(dst)
        if saved == tip:
            return tip
        a, b = old["nav"], new["nav"]
        if (new["sequence"] <= old["sequence"] or a["locked"] and not b["locked"]
                or Fraction(b["peak"]) < Fraction(a["peak"]) or b["at"] < a["at"]
                or a["ledger"] != b["ledger"][:len(a["ledger"])]):
            raise ValueError
    _put(dst, data)
    return tip


class Guard:
    def __init__(self, directory):
        self.root = Path(directory)
        self.path = self.root / "journal.ndjson"
        self.tip, self.nav, self.until = "", None, -1
        self.halted = self.unknown = False

    def __enter__(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.owner = (self.root / ".writer").open("a+b")
        try:
            fcntl.flock(self.owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._deny()
            (self.root / "events").mkdir(mode=0o700, exist_ok=True)
            self.halted |= (self.root / "halt").exists()
            self.unknown |= (self.root / "continuity").exists()
            return self
        except BaseException:
            self.owner.close()
            raise

    def __exit__(self, *args):
        self.owner.close()

    def _deny(self):
        self.until = -1
        self.owner.truncate(0)
        self.owner.flush()

    def _mark(self, kind, now):
        if kind == "halt":
            self.halted = True
            reason = "单位净值回撤达到触发线，已全停"
        else:
            self.unknown = True
            reason = "持久状态连续性未证实，停止新增风险"
        marker = self.root / kind
        if not marker.exists():
            uid = uuid4().hex
            data = _encode(dict(id=uid, ts=now, kind=kind, reason=reason, symbol="", side="", quantity=""))
            _put(marker, data)
            _put(self.root / "events" / (uid + ".json"), data)

    def _save(self, nav, now):
        if nav.locked:
            self._mark("halt", now)
        self.state["nav"] = asdict(nav)
        self.state["sequence"] = self.state.get("sequence", 0) + 1
        row = dict(prev=self.tip, state=self.state, ts=now)
        row["digest"] = sha256(_encode(row)).hexdigest()
        _put(self.path, _encode(row) + b"\n")
        self.tip, self.nav = row["digest"], nav
        self.written = self.path.stat()
        if not self.state.get("unbooked") and not self.unknown and not self.halted:
            self.until = nav.at + self.policy.max_age
            self.owner.write(str(self.until).encode())
            self.owner.flush()

    def provision(self, sample, policy, now):
        """只供已独立证明的首次起算。运行、断线、换版均不得调用。"""
        self._deny()
        if (self.tip or self.halted or self.unknown or self.path.exists()
                or any((self.root / "events").iterdir())):
            raise ValueError("已有历史")
        self.policy = policy
        self.state = {"policy": asdict(policy)}
        self._save(Nav.first(sample, now, policy), now)

    def replicate(self, peer):
        if self.unknown:
            raise ValueError
        return mirror(self.root, peer, self.tip)

    def recover(self, peer, trusted_tip, now):
        """trusted_tip 由调用方独立提供。恢复后必须先重采，不从旧快照放行。"""
        self._deny()
        if self.nav:
            raise ValueError
        copies = []
        for root in (self.root, Path(peer)):
            try:
                if (root / "halt").exists():
                    self._mark("halt", now)
                _, tip, state = _read(root / self.path.name)
                if state["nav"]["locked"]:
                    self._mark("halt", now)
                if (tip == trusted_tip and not state.get("unproven_tail")
                        and not (root / "continuity").exists()):
                    copies.append(state)
            except (OSError, KeyError, ValueError, TypeError, ArithmeticError):
                continue
        if len(copies) != 2 or self.root.resolve() == Path(peer).resolve() or self.unknown:
            self._mark("continuity", now)
            return
        self.state = copies[0]  # 原状态的其他字段原样留存。
        self.nav = Nav(**self.state["nav"])
        self.policy = Policy(**self.state["policy"])
        self.tip, self.written = trusted_tip, self.path.stat()

    def status(self, now):
        if self.nav:
            try:
                current = self.path.stat()
                if (current.st_ino, current.st_size, current.st_ctime_ns) != (
                        self.written.st_ino, self.written.st_size, self.written.st_ctime_ns):
                    raise ValueError
            except (OSError, ValueError):
                self._mark("continuity", now)
        if self.halted:
            return "halt"
        if self.unknown:
            return "continuity"
        return "ready" if self.nav and self.nav.at <= now <= self.until else "hold"

    def no_sample(self, now):
        self._deny()
        return self.status(now)

    def observe(self, sample, now):
        self._deny()
        self.status(now)
        if self.nav and not self.unknown:
            pending = self.state.get("unbooked", ())
            try:
                nav = self.nav.update(sample, now, self.policy, pending=pending)
            except Unavailable:
                pass
            except (ValueError, ArithmeticError) as exc:
                self._mark("continuity", now)
                if isinstance(exc, UnprovenTail):
                    self._save(exc.nav, now)
            else:
                self.state["unbooked"] = [f.identity() for f in sample.transfers[len(nav.ledger):]]
                self.state["unbooked"].extend(r for r in pending if r["at"] > sample.through)
                self._save(nav, now)
        return self.status(now)


def check(guard, sample, now, client, exchange):
    result = _check(guard, sample, now, client, exchange)
    if result == ("halt", False):
        # 只记首次未确认，写看板失败也不能中断后续撤平。
        try:
            marker = guard.root / "halt"
            origin = json.loads(marker.read_bytes())["id"]
            uid = sha256(("unresolved-" + origin).encode()).hexdigest()[:32]
            path = guard.root / "events" / (uid + ".json")
            if not path.exists():
                _put(path, _encode(dict(id=uid, ts=now, kind="unresolved", symbol="", side="",
                                       quantity="", reason="全停撤平未确认，继续处理，须再查交易所")))
        except (OSError, ValueError, TypeError, KeyError):
            pass
    return result


def _check(guard, sample, now, client, exchange):
    """一次本机核验。client 是官方 FtRestClient，exchange 仅用 CCXT 的三个账户只读接口。
    未平、异常或未确认均由下一次核验续做。不会自动 start、stop 或解除持久锁。
    """
    try:
        state = guard.observe(sample, now) if sample is not None else guard.no_sample(now)
    except Exception:
        state = "halt" if guard.halted else "hold"
    if state != "halt":  # 非锁定的采样缺失只撤销入场许可，不改变原生运行状态。
        return state, False
    try:
        client._post("stopentry")  # 2026.11 pause 同路由。不能在尚未归零时调用 stop。
    except Exception:
        pass  # 暂停回执丢失不能挡住下面逐笔减险。
    try:
        trades = client.status()
    except Exception:
        return state, False
    if not isinstance(trades, list):
        return state, False
    for trade in trades:
        try:
            # 原生 forceexit 逐笔先撤普通挂单，再退出有成交的持仓。all 会因单对异常中断。
            client.forceexit(trade["trade_id"], ordertype="market")
        except Exception:
            continue
    try:
        # 先查挂单再查仓位。只读全账户原文，不能用 FT 成功消息或本地空库认定全平。
        ordinary = exchange.fapiPrivateGetOpenOrders()
        conditional = exchange.fapiPrivateGetOpenAlgoOrders()
        positions = exchange.fapiPrivateV3GetPositionRisk()
        flat = (ordinary == conditional == [] and type(positions) is list
                and all(number(p["positionAmt"]) == 0 for p in positions)
                and client.show_config()["state"] == "paused" and client.status() == [])
    except Exception:
        flat = False
    return state, flat


def read_sample(exchange, prior, proofs=()):
    """已建账单资产 USDT-M。划转证明按原 Nav 核算，绝不把新余额当作划转前权益。"""
    from calendar import monthrange
    from datetime import UTC, datetime
    from .nav import Sample, Transfer

    start = prior.at * 1000
    begin = exchange.fapiPublicGetTime()["serverTime"]
    balance = exchange.fapiPrivateV2GetAccount()
    end = exchange.fapiPublicGetTime()["serverTime"]
    # 币安 income 只保留最近三个月。不能把已超出保留期的空查询当作没有划转。
    current = datetime.fromtimestamp(end / 1000, UTC)
    y, m = current.year - (current.month <= 3), (current.month - 4) % 12 + 1
    earliest = current.replace(year=y, month=m, day=min(current.day, monthrange(y, m)[1]))
    if not (earliest.timestamp() <= prior.at and start <= begin <= end):
        raise Unavailable("超出一次可核对的收入区间")
    rows = exchange.fapiPrivateGetIncome({"startTime": start, "endTime": end, "limit": 1000})
    if not isinstance(rows, list) or len(rows) >= 1000:
        raise Unavailable("流水可能不完整")
    moves = {}
    for row in rows:
        kind = row["incomeType"]
        if kind in ("REALIZED_PNL", "FUNDING_FEE", "COMMISSION", "INSURANCE_CLEAR"):
            continue
        ms = row["time"]
        if (kind != "TRANSFER" or row["asset"] != "USDT" or not start <= ms < begin
                or ms // 1000 >= begin // 1000 or ms in moves):
            raise Unavailable("流水未核准或与采样顺序不明")
        moves[ms] = (str(row["tranId"]), number(row["income"]))
    if ([(ms // 1000, uid, amount) for ms, (uid, amount) in sorted(moves.items())]
            != [(t.at, t.txid, number(t.amount)) for t in proofs]):
        raise Unavailable("划转待核")
    booked = tuple(Transfer(**r["flow"]) for r in prior.ledger)
    return Sample.from_balance(balance, at=begin // 1000, through=end // 1000,
                               transfers=booked + tuple(proofs), confirmed=True,
                               evidence=f"account-v2-{begin}-{end}")


def poll(guard, client, exchange, *, proofs=()):
    """由同机调用，传入已恢复的守护、FtRestClient 及同账户只读 CCXT。"""
    from time import time

    sample = None
    if guard.nav and not guard.halted and not guard.unknown:
        try:
            sample = read_sample(exchange, guard.nav, proofs(guard.nav) if callable(proofs) else proofs)
        except Exception:
            pass
    now = int(time())
    result = check(guard, sample, now, client, exchange)
    if result[0] == "hold" and not getattr(guard, "reported", False):
        uid = sha256(("hold-" + guard.tip).encode()).hexdigest()[:32]
        try:
            _put(guard.root / "events" / (uid + ".json"), _encode(dict(id=uid, ts=now,
                 kind="hold", reason="净值采样未核准，暂停新增风险，核对权益和划转证明", symbol="", side="", quantity="")))
            guard.reported = True
        except OSError:
            pass
    elif result[0] != "hold":
        guard.reported = False
    return result

def serve(guard, client, exchange, *, interval, stop, proofs=(), peer=None, trusted_tip=None):
    """由本机服务传入已恢复的守护和停止事件。退出信号只停止轮询，不解锁。"""
    if not guard.nav and peer is not None and not guard.halted:
        from time import time
        guard.recover(peer, trusted_tip, int(time()))
    while True:
        poll(guard, client, exchange, proofs=proofs)
        if stop.wait(interval):
            return
