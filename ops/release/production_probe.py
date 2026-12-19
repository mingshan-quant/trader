"""在隔离目录使用真实配置、策略解析器和交易所校验，不构造交易客户端。"""
from pathlib import Path
import hashlib
import json
import sys


def local_only(event, args):
    if event in {"socket.connect", "socket.sendto", "socket.bind", "subprocess.Popen", "os.system"}:
        raise PermissionError(event)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("需要启用断言")
    sys.addaudithook(local_only)
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root))
    from freqtrade import __version__
    from freqtrade.configuration import Configuration
    from freqtrade.configuration.config_validation import validate_config_consistency
    from freqtrade.enums import RunMode, MarginMode, TradingMode
    from freqtrade.resolvers import StrategyResolver
    from freqtrade.exchange.binance import Binance
    from freqtrade.exchange import validate_exchange
    from freqtrade.exchange.exchange import Exchange
    import ccxt
    import pandas as pd

    strategy_file = root / "user_data/strategies/Production.py"
    source = root / "user_data/config-production.public.json"
    assert set(json.loads(source.read_bytes())["exchange"]) == {"name", "pair_whitelist", "pair_blacklist"}
    config = Configuration(dict(config=[str(source)], user_data_dir=str(root / "user_data")), RunMode.LIVE).get_config()
    strategy = StrategyResolver.load_strategy(config)
    validate_config_consistency(config)
    assert config["runmode"] == RunMode.LIVE and config["dry_run"] is False
    assert config["initial_state"] == "stopped" and config["force_entry_enable"] is False
    assert config["trading_mode"] == TradingMode.FUTURES and config["margin_mode"] == MarginMode.ISOLATED
    assert config["exchange"]["name"] == "binance"
    assert config["max_open_trades"] == 1 and strategy.position_adjustment_enable is False
    assert strategy.order_types["stoploss_on_exchange"] is True
    assert strategy.order_types["stoploss_price_type"] == "mark"
    assert strategy.order_types["entry"] == "limit" and strategy.order_time_in_force["entry"] == "PO"
    assert strategy.order_types["force_exit"] == strategy.order_types["emergency_exit"] == "market"
    assert strategy.__class__.__name__ == "Production"
    assert Path(strategy.__file__).resolve() == strategy_file
    ok, _, _, meta = validate_exchange("binance")
    assert ok

    class Static:
        name = "binance"
        _ft_has = Binance.combine_ft_has(include_futures=True)
        _params = Binance._params
        _supported_trading_mode_margin_pairs = Binance._supported_trading_mode_margin_pairs
        trading_mode = TradingMode.FUTURES
        validate_stop_ordertypes = Exchange.validate_stop_ordertypes

        def exchange_has(self, name):
            return bool(meta.has.get(name))

    venue = Static()
    Exchange.validate_ordertypes(venue, config["order_types"])
    Exchange.validate_order_time_in_force(venue, config["order_time_in_force"])
    for pair in config["exchange"]["pair_whitelist"]:
        df = pd.DataFrame({"close": [1.0]})
        for fn in (strategy.populate_indicators, strategy.populate_entry_trend, strategy.populate_exit_trend):
            df = fn(df, {"pair": pair})
        assert not df[["enter_long", "enter_short"]].any().any()
    print(json.dumps(dict(freqtrade=__version__, ccxt=ccxt.__version__, strategy=type(strategy).__name__,
                          config=hashlib.sha256(source.read_bytes()).hexdigest(),
                          code=hashlib.sha256(strategy_file.read_bytes()).hexdigest(),
                          live_config=True, start=False, isolated=True, signals=0,
                          pairs=len(config["exchange"]["pair_whitelist"])), sort_keys=True))
