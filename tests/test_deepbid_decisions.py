"""原生策略装载与撤单行为，使用本机合成行情。"""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
from freqtrade.freqtradebot import FreqtradeBot

from user_data import DeepBid


def test_closed_minute_only():
    at = pd.Timestamp("2026-03-02 10:00", tz="UTC")
    close = pd.Series([99.9, 100.1]*30, index=pd.date_range(at-timedelta(hours=1), periods=60, freq="min"))
    price = DeepBid.price(close, at)
    assert price > 0
    future = pd.concat([close, pd.Series([1, 90000], index=[at, at+timedelta(minutes=1)])])
    assert DeepBid.price(future, at) == price
    for hole in (close[:-1], close.drop(close.index[4])):
        assert DeepBid.price(hole, at) is None


def test_native_partial_below_minimum():
    # 原生可能拒撤不足最低额的部分成交，不能把调用撤单当成已撤。
    trade = SimpleNamespace(pair="AAVE/USDT:USDT", entry_side="buy", exit_side="sell", amount=0, open_rate=100)
    order = SimpleNamespace(ft_order_side="buy", order_id="11", filled=.01, status="open")
    bot = SimpleNamespace(exchange=Mock(), strategy=SimpleNamespace(stoploss=-.25))
    bot.exchange.get_min_pair_stake_amount.return_value = 7
    assert not FreqtradeBot.handle_cancel_enter(bot, trade, {"filled": .01, "status": "open"}, order, "partial")
    bot.exchange.cancel_order_with_result.assert_not_called()


def test_strategy_scan():
    # 部署会带上共用模块，策略解析器不得识别出第二个策略。
    from pathlib import Path
    from freqtrade.resolvers import StrategyResolver
    path = Path(__file__).resolve().parents[1]/"user_data/strategies/BouncePair.py"
    assert [c[0].__name__ for c in StrategyResolver._get_valid_object(path,None,enum_failed=True)] == ["BouncePair"]
