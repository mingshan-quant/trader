"""在指定 Python 环境中用 Freqtrade 试读副本。禁止传入实盘配置和凭据。"""

from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

_TRADE = ("id", "pair", "is_short", "amount", "stop_loss", "open_rate")
_ORDER = ("id", "ft_trade_id", "ft_pair", "order_id", "ft_order_side", "side",
          "amount", "filled", "remaining", "stop_price")


def _fingerprint(trades, orders):
    body = json.dumps([trades, orders], allow_nan=False, separators=(",", ":"))
    return {"open_trades": len(trades), "open_orders": len(orders),
            "open_sha256": sha256(body.encode()).hexdigest()}


def _expected(copy):
    with closing(sqlite3.connect(copy.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        trades = db.execute(f"SELECT {','.join(_TRADE)} FROM trades WHERE is_open=1 ORDER BY id").fetchall()
        orders = db.execute(f"SELECT {','.join(_ORDER)} FROM orders WHERE ft_is_open=1 ORDER BY id").fetchall()
    return _fingerprint(trades, orders)


def _validate(config):
    if (config.get("dry_run") is not True or config.get("trading_mode") != "futures"
            or config.get("margin_mode") != "isolated" or config.get("stake_currency") != "USDT"
            or config.get("exchange", {}).get("name") != "binance"
            or config["exchange"].keys() - {"name", "pair_whitelist", "pair_blacklist"}
            or config.keys() & {"db_url", "api_server", "telegram", "webhook", "add_config_files"}):
        raise ValueError("只接受不含连接信息的逐仓模拟配置")


def probe(source, config, *, interpreter, timeout):
    """真实库只用于只读快照，任何 Freqtrade 迁移都局限于一次性副本。"""
    from .snapshot import snapshot

    _validate(config)
    if not Path(interpreter).is_absolute():
        raise ValueError("须明确指定已核验的解释器")
    with TemporaryDirectory() as folder:
        copy = Path(folder).resolve() / "probe.sqlite3"
        checksum = snapshot(source, copy)
        expected = _expected(copy)
        data = json.dumps(config, sort_keys=True, allow_nan=False).encode()
        result = subprocess.run(
            [str(interpreter), "-I", "-B", str(Path(__file__).resolve()), "--copy-only"],
            cwd=folder, env={"HOME": folder, "TMPDIR": folder, "PATH": "/usr/bin:/bin"},
            input=data, capture_output=True, timeout=timeout, check=False,
        )
        if result.returncode:
            raise ValueError("指定环境未通过 Freqtrade 配置与副本试载")
        report = json.loads(result.stdout)
        if report["open"] != expected:
            raise ValueError("试载后持仓或委托投影发生改变")
        return {**report, "snapshot_sha256": checksum, "config_sha256": sha256(data).hexdigest()}


def _child():
    from freqtrade import __version__
    from freqtrade.configuration import validate_config_consistency
    from freqtrade.enums import RunMode
    from freqtrade.persistence import Order, Trade, init_db
    from sqlalchemy import select

    config = json.load(sys.stdin)
    _validate(config)
    config["runmode"] = RunMode.DRY_RUN
    validate_config_consistency(config)
    copy = Path.cwd() / "probe.sqlite3"
    if copy.is_symlink() or not copy.is_file():
        raise ValueError("缺少一次性副本")
    init_db("sqlite:///" + str(copy))
    trades = []
    for trade in sorted(Trade.get_open_trades(), key=lambda t: t.id):
        trade_row = [getattr(trade, field) for field in _TRADE]
        trade_row[_TRADE.index("is_short")] = int(trade.is_short)
        trades.append(trade_row)
    query = select(Order).where(Order.ft_is_open.is_(True)).order_by(Order.id)
    orders = [[getattr(order, field) for field in _ORDER]
              for order in Trade.session.scalars(query)]
    print(json.dumps({"version": __version__, "open": _fingerprint(trades, orders)}))


if __name__ == "__main__" and sys.argv[1:] == ["--copy-only"]:
    _child()
