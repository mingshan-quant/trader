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


def measure(row, *, stoploss, leverage):
    if row.get("status")!="TRADING" or row.get("contract")!="PERPETUAL":
        return {"symbol":row["symbol"], "state":"excluded", "reason":row.get("status")}
    filters={f["filterType"]:f for f in row["filters"]}
    if len(filters)!=len(row["filters"]):
        raise ValueError("重复规则")
    regular,market=filters["LOT_SIZE"],filters["MARKET_LOT_SIZE"]
    step=Decimal(regular["stepSize"])
    if step!=Decimal(market["stepSize"]) or step<=0:
        raise ValueError("数量步长需独立核验")
    minimum=max(Decimal(f["minQty"]) for f in (regular,market))
    maximum=min(Decimal(f["maxQty"]) for f in (regular,market))
    notional=Decimal(filters["MIN_NOTIONAL"]["notional"])
    price=Decimal(row["price"])
    if min(price,minimum,maximum,notional,leverage)<=0 or not -1<stoploss<0:
        raise ValueError("缺少有效价格或规则")
    symbol=row["symbol"]
    snap=Snapshot(symbol,minimum,step,notional)
    stake=snap.get_min_pair_stake_amount(symbol,float(price),float(stoploss),float(leverage))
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
