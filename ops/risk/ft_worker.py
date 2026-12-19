"""FT 2026.11 的单实例接点。由受信任的本机入口提供已核准配置和只读采样。"""
from dataclasses import replace
from functools import partial
from threading import get_ident
from time import time

from freqtrade.enums import MarginMode, RunMode, State, TradingMode
from freqtrade.exchange.binance import Binance, Binanceusdm
from freqtrade.freqtradebot import FreqtradeBot
from freqtrade.worker import Worker

from ops.decision import protect_exit
from .ft_exit import GuardExits, ReservedOrders
from .guard import Guard
from .nav import Sample
from .orders import Readback


class _Exchange(ReservedOrders, Binance):
    pass


class _USDM(ReservedOrders, Binanceusdm):
    pass


class _Bot(GuardExits):
    def _allow_increase(self):
        return (self._risk_worker.entry_thread == get_ident() and super()._allow_increase())


class GuardedWorker(Worker):
    """保持原生 Worker、RPC、交易所与数据库的一致所有权。不自建外部服务。"""

    def __init__(self, args, config, *, guard, sample, normal_interval, prepare=None,
                 checkpoint=None, tif=None, clock=time, reload_config=None):
        if (not isinstance(guard, Guard) or not callable(sample) or not callable(clock)
                or type(normal_interval) is not int or normal_interval <= 0
                or reload_config is not None and not callable(reload_config)):
            raise ValueError("未核准的风控接点")
        guard._check()
        if getattr(guard, "_ft_owner", None) is not None:
            raise RuntimeError("同一账户已有 Worker")
        if (checkpoint is not None and not callable(checkpoint)
                or prepare is not None and (not callable(prepare) or checkpoint is None or tif not in ("GTC", "PO"))):
            raise ValueError("入场回调不完整")
        self.guard, self.sample, self.interval, self.clock = guard, sample, normal_interval, clock
        self.entries = (prepare, checkpoint, tif) if prepare is not None else None
        self.reload_config, self.checkpoint = reload_config, checkpoint
        self.entry_thread = self.last_result = self.last_error = None
        self._pending = None
        guard._ft_owner = self
        try:
            super().__init__(args, self._validated(config))
        except BaseException:
            guard._ft_owner = None
            raise

    def exit(self):
        self.entry_thread = None
        self._owner()
        super().exit()
        self.guard._ft_owner = None

    def _owner(self):
        self.guard._check()
        if self.guard._ft_owner is not self:
            raise RuntimeError("失去 Worker 绑定")

    def _validated(self, config):
        if (not config.get("strategy") or config.get("dry_run") is not False
                or config.get("runmode") != RunMode.LIVE
                or config.get("trading_mode") != TradingMode.FUTURES
                or config.get("margin_mode") != MarginMode.ISOLATED
                or config.get("stake_currency") != "USDT"
                or config["exchange"]["name"] not in ("binance", "binanceusdm")
                or config.get("force_entry_enable") or config.get("position_adjustment_enable")
                or config.get("initial_state", "stopped").lower() not in ("stopped", "running", "paused")):
            raise ValueError("配置未核准")
        return dict(config)

    def _init(self, reconfig):
        if reconfig:
            self._config, self._pending = self._pending, None
        requested = State[self._config.get("initial_state", "stopped").upper()]
        if requested == State.RUNNING and self.entries is None:
            requested = State.STOPPED
        self._config["initial_state"] = "stopped"
        self.entry_thread = None
        super()._init(False)
        bot, ex = self.freqtrade, self.freqtrade.exchange
        try:
            self._validated(bot.config)
            if (type(bot) is not FreqtradeBot or type(ex) not in (Binance, Binanceusdm)
                    or bot.state != State.STOPPED or bot.strategy.position_adjustment_enable
                    or bot.rpc._rpc._freqtrade is not bot or ex.margin_mode != MarginMode.ISOLATED):
                raise RuntimeError("原生实例或策略不符")
            # 原生构造器已经注入钱包、数据端和 RPC。只扩展本次对象，保留全部引用。
            ex.__class__ = _Exchange if type(ex) is Binance else _USDM
            bot.__class__ = _Bot
            bot.bind_guard(self, self.guard, self.clock)
            # 原生完整退出会询问策略，包括交易所保护失败后的紧急退出。
            bot.strategy.confirm_trade_exit = partial(protect_exit, bot.strategy.confirm_trade_exit)
            if self.entries:
                bot.bind_entries(*self.entries)
            self.approved_state = bot.state = requested
        except Exception:
            bot.state = State.STOPPED
            bot.cleanup()
            raise

    def _reconfigure(self):
        self._owner()
        self.entry_thread = None
        try:
            self._pending = self._validated(self.reload_config())
        except Exception:
            self.last_error = "config"
            self.approved_state = self.freqtrade.state = (
                State.STOPPED if self.approved_state == State.STOPPED else State.PAUSED)
            return
        super()._reconfigure()

    def _check(self):
        bot = self.freqtrade
        self.last_result = self.last_error = None
        try:
            frames = iter(self.sample(bot))
            nav = next(frames)
        except Exception:
            nav, frames = None, ()
            self.last_error = "sample"
        observed = False
        try:
            if isinstance(nav, Sample):
                self.guard.observe(nav, int(self.clock()))
                observed = True
            else:
                self.last_error = self.last_error or "equity"
        except Exception:
            self.last_error = "equity"
        def apply(view):
            if bot.state not in (State.PAUSED, State.RUNNING):
                view = replace(view, running=False)
            try:
                self.last_result = bot.guard_readback(view, self.interval)
            except Exception:
                self.last_error = "readback"

        received = False
        try:
            for view in frames:
                if isinstance(view, Readback):
                    received = True
                    apply(view)
        except Exception:
            self.last_error = self.last_error or "sample"
        if not received:
            self.last_error = self.last_error or "positions"
            apply(Readback((), 0, "", False, False, False))
        # 优先处理撤平，留存接点必须有界。未取得本轮凭据时只允许减险。
        try:
            if self.checkpoint is not None and self.checkpoint(self.guard.store) != self.guard.store.tip:
                self.last_error = self.last_error or "checkpoint"
        except Exception:
            self.last_error = self.last_error or "checkpoint"
        if (not self.last_error and observed and self.entries and bot.state == State.RUNNING
                and self.guard.status(int(self.clock())) == "ready"):
            self.entry_thread = get_ident()

    def _worker(self, old_state):
        self._owner()
        bot = self.freqtrade
        if bot.state in (State.RUNNING, State.PAUSED) and self.approved_state != State.RUNNING:
            bot.state = self.approved_state
        self.entry_thread = None
        try:
            self._check()
            return super()._worker(old_state)
        finally:
            self.entry_thread = None
