"""真实 Freqtrade 离线控制流。桩只读拟发参数，不能联网、保存委托或改变账户。"""
import tempfile
import unittest
from dataclasses import fields, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from freqtrade.enums import ExitCheckTuple, ExitType, TradingMode
from freqtrade.freqtradebot import FreqtradeBot
from freqtrade.wallets import Wallets
from ops.decision import EntryChecks, Intent, protect_exit, stake_for_quantity
from ops.risk.guard import Guard
from ops.risk.nav import Policy, Sample
from ops.risk.orders import Checks, Minimum
from ops.risk.precision_probe import Snapshot


PAIR = "AAA/USDT:USDT"
RULE = Minimum("AAAUSDT","market","0.01","0.01","10","5","0.03","240","240",10,"sim")
CHECKS = Checks(**{f.name: True for f in fields(Checks)})


class EndOfProbe(Exception):
    pass


class Offline(Snapshot):
    name = "offline"
    def __init__(self, engine):
        super().__init__(PAIR, "0.01", "0.01", "5")
        self.engine = engine
        self.accepted = []
        self.exits = []

    def get_max_leverage(self, pair, stake_amount):
        return 1

    def get_max_pair_stake_amount(self, *args):
        return 1000

    def get_funding_fees(self, **kwargs):
        return 0

    def create_order(self, **kw):
        if kw["reduceOnly"] is True:
            self.exits.append(kw)
        else:
            qty = self.engine.strategy.reserve(
                self.engine.guard, pair=kw["pair"], side="long" if kw["side"]=="buy" else "short",
                amount=kw["amount"], rate=kw["rate"], leverage=kw["leverage"],
                initial=kw["initial_order"], reduce_only=kw["reduceOnly"], order_type=kw["ordertype"],
                now=10, precision=self.amount_to_contract_precision)
            if qty:
                self.accepted.append(qty)
        raise EndOfProbe


class Wallet:
    validate_stake_amount = Wallets.validate_stake_amount
    def get_available_stake_amount(self):
        return 200

    def _local_log(self, *args, **kwargs):
        pass


class ControlFlow:
    # 无交易引擎实例，仅在假对象上使用上游控制流，终点固定为上面的内存桩。
    get_valid_enter_price_and_stake = FreqtradeBot.get_valid_enter_price_and_stake
    get_valid_price = FreqtradeBot.get_valid_price
    trading_mode = TradingMode.FUTURES
    config = {"dry_run": True, "margin_mode":"isolated"}
    wallets = Wallet()

    def __init__(self, guard, side="long"):
        self.guard = guard
        self.exchange = Offline(self)
        self.callbacks = Mock()
        self.callbacks.custom_entry_price.return_value = 240
        self.callbacks.leverage.return_value = 1
        self.callbacks.custom_stake_amount.return_value = 7.2
        self.callbacks.confirm_trade_entry.return_value = True
        self.strategy = EntryChecks(Intent("local", PAIR, side, RULE, CHECKS), self.callbacks)
        self.strategy.stoploss = -0.05
        self.strategy.order_types = {"entry":"market","exit":"market","stoploss":"market"}
        self.strategy.order_time_in_force = {"entry":"GTC","exit":"GTC"}
        self.strategy.confirm_trade_exit = lambda **kw: protect_exit(self.callbacks.confirm_trade_exit, **kw)

    entry_rate = 240

    def probe(self, **kwargs):
        try:
            FreqtradeBot.execute_entry(self, PAIR, 7.2, price=self.entry_rate, **kwargs)
        except EndOfProbe:
            pass
        return self.exchange.accepted

    def cancel_stoploss_on_exchange(self, trade, **kw):
        return trade

    def _safe_exit_amount(self, trade, pair, amount):
        return amount

    def handle_similar_open_order(self, *args):
        return False


class TestCallbacks(unittest.TestCase):
    def setUp(self):
        path = self.enterContext(tempfile.TemporaryDirectory())
        self.guard = self.enterContext(Guard(Path(path)/"state"))
        self.guard.provision(Sample("100",9,"initial",9,(),True), Policy(2,"0"),9)
        self.bot = ControlFlow(self.guard)

    def limit_bot(self, *, side="long", leverage=1, limit=10.0, minimum="0.25", notional="60",
                  target="6.25", step="0.25"):
        bot = ControlFlow(self.guard, side)
        bot.entry_rate = limit
        market = bot.exchange.markets[PAIR]
        market["precision"]["amount"] = float(step)
        market["limits"]["amount"]["min"] = float(minimum)
        market["limits"]["cost"]["min"] = float(notional)
        bot.exchange.get_max_leverage = lambda *a: leverage
        bot.strategy.stoploss = -0.02
        bot.strategy.order_types["entry"] = "limit"
        bot.strategy.intent = replace(bot.strategy.intent, rule=Minimum(
            "AAAUSDT", "limit", step, minimum, "40", notional, target, "", str(limit), 10, "sim"))
        bot.callbacks.custom_entry_price.return_value = limit
        bot.callbacks.leverage.return_value = leverage
        bot.callbacks.custom_stake_amount.return_value = bot.exchange.get_min_pair_stake_amount(
            PAIR, limit, bot.strategy.stoploss, leverage)
        return bot

    def test_limit_wallet_floor(self):
        for requested in (60, 65):
            bot = self.limit_bot()
            bot.callbacks.custom_stake_amount.return_value = requested
            self.assertEqual(bot.probe(), [])
        bot = self.limit_bot()
        self.assertEqual(bot.probe(), ["6.25"])
        low = bot.callbacks.custom_stake_amount.call_args.kwargs["min_stake"]
        self.assertEqual(bot.exchange.amount_to_contract_precision(PAIR, low / 10), 6.25)
        self.assertLess((6.25 - 0.25) * 10, low)

    def test_limit_short_and_leverage(self):
        bot = self.limit_bot(side="short", leverage=2, limit=10.01)
        self.assertEqual(bot.probe(is_short=True), ["6.25"])

    def test_limit_amount_filter(self):
        bot = self.limit_bot(minimum="6", notional="1")
        self.assertEqual(bot.probe(), ["6.25"])

    def test_limit_exchange_sets_first_step(self):
        bot = self.limit_bot(minimum="1", notional="61", step="1", target="6")
        self.assertEqual(bot.probe(), [])
        bot = self.limit_bot(minimum="1", notional="61", step="1", target="6")
        bot.callbacks.custom_stake_amount.return_value = 70
        self.assertEqual(bot.probe(), ["7"])

    def test_limit_first_positive_step(self):
        bot = self.limit_bot(minimum="0.1", notional="1", step="1", target="1")
        bot.callbacks.custom_stake_amount.return_value = 10
        self.assertEqual(bot.probe(), ["1"])

    def test_limit_rechecks_original_registration(self):
        for change in (dict(at=7), dict(max_qty="6"), dict(freqtrade_min_qty="6.5")):
            bot = self.limit_bot()
            intent = bot.strategy.intent
            bot.strategy.intent = replace(intent, rule=replace(intent.rule, **change))
            self.assertEqual(bot.probe(), [])

    def test_limit_requires_matching_floor(self):
        for target, stake in (("6.5", 65), ("6", 60)):
            bot = self.limit_bot(target=target)
            bot.callbacks.custom_stake_amount.return_value = stake
            self.assertEqual(bot.probe(), [])
        for invalid in (None, 0.0, False, float("nan")):
            bot = self.limit_bot()
            bot.callbacks.custom_stake_amount.return_value = 62.5
            bot.exchange.get_min_pair_stake_amount = lambda *args: invalid
            self.assertEqual(bot.probe(), [])

    def test_minimum_qty_after_real_wallet_and_precision(self):
        self.assertEqual(self.bot.probe(), ["0.03"])
        self.assertEqual(ControlFlow(self.guard).probe(), [])
        self.assertEqual(self.bot.exchange.exits, [])

    def test_stake_roundtrip_through_wallet(self):
        precision = self.bot.exchange.amount_to_contract_precision
        self.assertEqual(precision(PAIR, 7.209 / 240.3), 0.02)
        self.assertEqual(precision(PAIR, 9.62 / 240.5), 0.03)
        for rate, stake, expected in (
            (240.5, 9.62, []),
            (240.3, stake_for_quantity(PAIR, "0.03", 240.3, 1, precision), ["0.03"]),
        ):
            bot = ControlFlow(self.guard)
            bot.strategy.intent = replace(bot.strategy.intent, rule=replace(
                RULE, mark_price=str(rate), limit_price=str(rate)))
            bot.callbacks.custom_entry_price.return_value = rate
            bot.callbacks.custom_stake_amount.return_value = stake
            self.assertEqual(bot.probe(), expected)
        with self.assertRaises(ValueError):
            stake_for_quantity(PAIR, "0.031", 240.3, 1, precision)

    def test_short_and_wrong_side(self):
        self.assertEqual(self.bot.probe(is_short=True), [])
        self.assertEqual(ControlFlow(self.guard,"short").probe(is_short=True), ["0.03"])

    def test_fault_rejection_and_invalid_number(self):
        for name in ("custom_stake_amount","leverage","custom_entry_price","confirm_trade_entry"):
            for val in [False, None, float("nan"), ValueError("测试")]:
                with self.subTest(name=name, val=val):
                    bot = ControlFlow(self.guard)
                    cb = getattr(bot.callbacks, name)
                    if isinstance(val, Exception):
                        cb.side_effect = val
                    else:
                        cb.return_value = val
                    self.assertEqual(bot.probe(), [])
                    cb.assert_called_once()
        self.assertEqual(self.bot.probe(), ["0.03"])

    def test_missing_confirmation_record_never_accepted(self):
        with patch.object(self.bot.strategy, "confirm_trade_entry", return_value=True):
            self.assertEqual(self.bot.probe(), [])

    def test_halt_between_approval_and_final_check(self):
        def stop(**kw):
            self.assertEqual(self.guard.observe(Sample("80",10,"equity",10,(),True),10),"halt")
            return True
        self.bot.callbacks.confirm_trade_entry.side_effect = stop
        self.assertEqual(self.bot.probe(), [])
        self.assertEqual(self.guard.status(10),"halt")
        for mode in ("pos_adjust","replace"):
            trade = SimpleNamespace(leverage=1,stake_amount=7.2)
            self.assertEqual(ControlFlow(self.guard).probe(trade=trade,mode=mode), [])

    def test_quantity_and_precision_errors(self):
        self.bot.callbacks.custom_stake_amount.return_value = 12
        self.assertEqual(self.bot.probe(), [])
        for result in (0.04,0.02,None,False):
            bot = ControlFlow(self.guard)
            with patch.object(bot.exchange, "amount_to_contract_precision", return_value=result):
                self.assertEqual(bot.probe(), [])

    def test_protective_exit_control_flow(self):
        self.guard.observe(Sample("79",10,"loss",10,(),True),10)
        for kind in (ExitType.STOP_LOSS, ExitType.EMERGENCY_EXIT, ExitType.FORCE_EXIT):
            for short in [True, False]:
                bot = ControlFlow(self.guard)
                bot.callbacks.confirm_trade_exit.return_value = False
                trade = SimpleNamespace(pair=PAIR, amount=0.03, is_short=short, leverage=1,
                    date_last_filled_utc=None,set_funding_fees=Mock(), has_open_orders=False,
                    exit_side="buy" if short else "sell")
                with self.assertRaises(EndOfProbe):
                    FreqtradeBot.execute_trade_exit(bot,trade,240,ExitCheckTuple(kind))
                self.assertEqual(len(bot.exchange.exits),1)
                exit_probe = bot.exchange.exits[0]
                self.assertIs(exit_probe["reduceOnly"], True)
                self.assertEqual(exit_probe["side"],trade.exit_side)
                self.assertEqual(exit_probe["amount"],trade.amount)
                self.assertEqual(bot.exchange.accepted,[])
                bot.callbacks.confirm_trade_exit.assert_not_called()
