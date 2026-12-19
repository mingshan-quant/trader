"""公开快照上的 Freqtrade 数量函数离线复算。无交易接口，不可作为实盘准入。"""
from decimal import Decimal, ROUND_CEILING

import ccxt
from freqtrade.enums import TradingMode
from freqtrade.exchange import Exchange


class Snapshot:
    """只绑定原生纯计算函数，不初始化网络、账户或委托客户端。"""
    trading_mode = TradingMode.FUTURES
    precisionMode = ccxt.TICK_SIZE
    get_contract_size = Exchange.get_contract_size
    _contracts_to_amount = Exchange._contracts_to_amount
    _get_stake_amount_limit = Exchange._get_stake_amount_limit
    _get_stake_amount_considering_leverage = Exchange._get_stake_amount_considering_leverage
    get_min_pair_stake_amount = Exchange.get_min_pair_stake_amount
    get_precision_amount = Exchange.get_precision_amount
    amount_to_contract_precision = Exchange.amount_to_contract_precision

    def __init__(self, symbol, minimum, step, notional):
        self._config = {"dry_run":True, "margin_mode":"isolated"}
        self.markets = {symbol: {"contractSize":1, "precision":{"amount":float(step)},
            "limits":{"amount":{"min":float(minimum)}, "cost":{"min":float(notional)}}}}


def measure(row, *, stoploss, leverage, limit_price=None):
    """显式指定已对齐的限价才计算限价下界。默认保留旧快照的连续资金参考，不代表拟发量。"""
    if row.get("status")!="TRADING" or row.get("contract")!="PERPETUAL":
        return {"symbol":row["symbol"], "state":"excluded", "reason":row.get("status")}
    filters={f["filterType"]:f for f in row["filters"]}
    if len(filters)!=len(row["filters"]):
        raise ValueError("重复规则")
    lots = [filters["LOT_SIZE"]]
    if limit_price is None:
        lots.append(filters["MARKET_LOT_SIZE"])
    step = Decimal(lots[0]["stepSize"])
    if step <= 0 or any(Decimal(f["stepSize"]) != step for f in lots):
        raise ValueError("数量步长需独立核验")
    minimum = max(Decimal(f["minQty"]) for f in lots)
    maximum = min(Decimal(f["maxQty"]) for f in lots)
    notional=Decimal(filters["MIN_NOTIONAL"]["notional"])
    price = Decimal(row["price"]) if limit_price is None else Decimal(str(limit_price))
    if (min(price, minimum, maximum, leverage) <= 0 or not -1 < stoploss < 0
            or notional < 0 or (notional == 0 and limit_price is None)):
        raise ValueError("缺少有效价格或规则")
    symbol=row["symbol"]
    pair = symbol if limit_price is None else symbol[:-4] + "/USDT:USDT"
    snap = Snapshot(pair, minimum, step, notional)
    stake=snap.get_min_pair_stake_amount(pair,float(price),float(stoploss),float(leverage))
    if limit_price is not None:
        from ops.decision import limit_size
        from ops.risk.orders import Minimum

        rule = Minimum(symbol, "limit", str(step), str(minimum), str(maximum), str(notional),
                       str(step), "", str(price), row["at"], "snapshot")
        quantity, chosen = limit_size(rule, float(price), float(leverage), stake, snap.amount_to_contract_precision)
        return dict(symbol=symbol, state="precision-only", sample_time=row["at"], basis="limit",
                    quantity=quantity, notional=str(Decimal(quantity)*price),
                    min_stake=str(stake), stake=str(chosen))
    floor=max(minimum,notional/price,Decimal(str(stake))*Decimal(str(leverage))/price)
    q=(floor/step).to_integral_value(rounding=ROUND_CEILING)*step
    native=Decimal(str(snap.amount_to_contract_precision(symbol,float(q))))
    if not (q<=maximum and native==q and q>=floor and q-step<floor):
        raise ValueError("原生精度与独立复核不符")
    return dict(symbol=symbol,state="precision-only",sample_time=row["at"],
                quantity=str(q),notional=str(q*price),min_stake=str(stake))


if __name__=="__main__":
    import sys,json
    from pathlib import Path
    raw=json.loads(Path(sys.argv[1]).read_text())
    # 仅沿用 R001 的离线参数检验数量精度。不得代表现行下单配置。
    out=dict(rule_time=raw["serverTime"],scope="offline-only",live=False,
             rows=[measure(r,stoploss=-0.99,leverage=1) for r in raw["records"]])
    print(json.dumps(out,ensure_ascii=False,indent=2))
