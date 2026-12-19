"""同一 GuardedWorker 的两路只读采样。读取或核对一方失败，不代填也不丢弃另一方。"""
from time import time_ns

from ccxt import RequestTimeout
from freqtrade.persistence import Order, Trade

from ops.risk.nav import Unproven
from ops.risk.orders import symbol_ok
from .equity import collect_equity
from .ft_local import ft_positions
from .source import collect


def _targets(bot):
    """只补已知在途或有仓合约。重启后也可能只有入场登记或未完成订单。"""
    pairs = {t.pair for t in Trade.get_open_trades()} | {o.ft_pair for o in Order.get_open_orders()}
    keys = {p[:-10] + "USDT" for p in pairs if isinstance(p, str) and p.endswith("/USDT:USDT")}
    try:
        keys.update(e.rules.symbol for e in bot._risk_guard.active_entries(int(bot._risk_clock()), settling=True))
    except Unproven:
        pass
    return sorted(key for key in keys if symbol_ok(key))


def make_sample(*, max_window_ms, limit, equity_evidence, position_evidence, permit, fault,
                clock=time_ns):
    """两份 evidence(bot, frame) 只返回本批独立核准的参数，缺证返回 None。
    permit(bot, kind) 为每组预留权重并检查平台处置。fault(bot, kind, exc) 当场登记
    受限范围及退避，不输出原始异常。只有允许继续减险时才返回 True。
    逐步产出权益、整户仓单或逐约减险凭据。每组含跟查的权重与耗时都须有界。
    """
    if not all(callable(f) for f in (equity_evidence, position_evidence, permit, fault, clock)):
        raise ValueError("采样接点不全")

    def sample(bot):
        bot._risk_worker._owner()
        ex = bot.exchange
        client = ex._api

        def bound():
            return (bot._risk_worker.freqtrade is bot and bot.rpc._rpc._freqtrade is bot
                    and bot.exchange is ex and bot.wallets._exchange is ex
                    and bot.dataprovider._exchange is ex and ex._api is client)

        def allowed(kind):
            return bound() and permit(bot, kind) is True and bound()

        def report(kind, error):
            try:
                return fault(bot, kind, error) is True
            except Exception:
                return None

        nav = None
        try:
            if allowed("equity"):
                prior = bot._risk_guard.nav
                frame = collect_equity(client, prior, max_window_ms=max_window_ms, limit=limit, clock=clock)
                proof = equity_evidence(bot, frame)
                if proof is not None and bound() and bot._risk_guard.nav == prior:
                    nav = frame.sample(**proof)
        except Exception as exc:
            if report("equity", exc) is None:
                return
        # Worker 收到权益立即登记，再开始较慢的仓单读取。
        yield nav

        def project(batch):
            if batch is not None and bound():
                proof = position_evidence(bot, batch)
                if proof is not None and bound():
                    return ft_positions(bot, batch, **proof)

        try:
            if not allowed("positions"):
                return
            try:
                batch = collect(client, clock=clock, order_fault=lambda error: report("positions", error))
            except RequestTimeout as exc:
                # 整户仓位超时才允许转单约。委托端点的失败由 order_fault 直接处理。
                if report("positions", exc) is not True:
                    return
            else:
                yield project(batch)
                return
        except Exception as exc:
            report("positions", exc)
            return

        for key in _targets(bot):
            try:
                if not allowed("positions"):
                    return
                batch = collect(client, clock=clock, symbol=key)
                if batch.invalid or not batch.raw_positions:
                    continue
                view = project(batch)
                if view is not None and view.exposures:
                    yield view  # 逐约原时刻交付，既不等后一约，也不合并成整户。
            except Exception as exc:
                if report("positions", exc) is not True or not isinstance(exc, RequestTimeout):
                    return

    return sample
