"""同一 GuardedWorker 的两路只读采样。读取或核对一方失败，不代填也不丢弃另一方。"""
from time import time_ns

from .equity import collect_equity
from .ft_local import ft_positions
from .source import collect


def make_sample(*, max_window_ms, limit, equity_evidence, position_evidence, permit, fault,
                clock=time_ns):
    """两份 evidence(bot, frame) 只返回本批独立核准的参数，缺证返回 None。
    permit(bot, kind) 为每组预留权重并检查平台处置。fault(bot, kind, exc) 当场登记
    受限范围及退避，不输出原始异常，不自动重发。订单列表失败时仅在仍能按平台规则
    减险时返回 True，持仓仍须逐项核准。任何一次回调都须有界。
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

        nav = view = None
        for kind in ("equity", "positions"):
            try:
                if not bound() or permit(bot, kind) is not True or not bound():
                    continue
                if kind == "equity":
                    prior = bot._risk_guard.nav
                    frame = collect_equity(client, prior, max_window_ms=max_window_ms, limit=limit, clock=clock)
                    proof = equity_evidence(bot, frame)
                    if proof is not None and bound() and bot._risk_guard.nav == prior:
                        nav = frame.sample(**proof)
                else:
                    batch = collect(client, clock=clock, order_fault=lambda error: fault(bot, "positions", error))
                    if batch is None:
                        continue
                    proof = position_evidence(bot, batch)
                    if proof is not None and bound():
                        view = ft_positions(bot, batch, **proof)
            except Exception as exc:
                try:
                    fault(bot, kind, exc)
                except Exception:
                    break  # 处置未能登记，不再对外读取；保留已核准结果。
        return nav, view

    return sample
