"""只在原有撤平、许可决策完成后交给本机只读消费者。绝不转存原始账户或请求头。"""
import json, re
from email.utils import parsedate_to_datetime
from hashlib import sha256
from .nav import encode, replace_file


def pick(row, names):
    if not isinstance(row, dict): return {}
    return {k: row[k] for k in names.split() if type(row.get(k)) in (str, int, float, bool)}


def save(path, data):
    replace_file(path, encode(dict(data=data, digest=sha256(encode(data)).hexdigest())))


def meter(headers):
    """仅留下响应时间和合约额度的数字。调用方只交同一账户、出口的原响应头。"""
    h = {k.lower(): str(v) for k, v in headers.items()}
    t = parsedate_to_datetime(h["date"])
    if not t.tzinfo: raise ValueError
    return int(t.timestamp() * 1000), {k: int(v) for k, v in h.items() if
        re.fullmatch("x-mbx-(?:used-weight|order-count)-[1-9][0-9]*[smhd]", k) and v.isdecimal()}


def collect(beat, ex):
    # 交易所仓位刚读成功。之后权限检查可能把 last_response_headers 换成另一种接口的回执。
    try:
        url = ex.last_request_url
        if not isinstance(url, str) or not url.startswith("https://fapi.binance.com/fapi/"): return
        stamp, counts = meter(ex.last_response_headers)
        if counts and beat["observed"] - 999 <= stamp <= beat["book"][0]["ms"] + 12000:
            beat["meter"] = stamp, counts
    except Exception: pass  # 无权重时只停采集，照常保护仓位。


def previous_stops(root, parent):
    # 上一拍实读的标签只在本账的直接前一代有效，不能拿旧副本认后来开的仓。
    if not parent: return {}
    try:
        record = json.loads((root / ".deepbid").read_bytes())
        data = record["data"]
        if data["tip"] == parent and sha256(encode(data)).hexdigest() == record["digest"]:
            stops = data["balance"]["verified"]
            if isinstance(stops, dict): return stops
    except Exception: pass
    return {}


def publish(root, beat, until):
    try:
        nav, previous, tip = beat.get("book", ({}, None, None))
        if (previous and nav["sure"] and not nav["locked"] and previous["born"] == nav["born"]
                and previous["ms"] // 86400000 + 1 == beat["observed"] // 86400000 == nav["ms"] // 86400000
                and nav["ms"] % 86400000 < 12000):
            # 只认实际跨日的那一拍。中途重启、错过零点或换账，不拿之后的价格补起点。
            try: save(root / ".deepbid-day", pick(nav, "ms sure value born"))
            except OSError: pass
        orders, stops, positions, trades = beat["venue"]
        raw = beat.get("balance")
        if not isinstance(raw, dict): raw = {}
        balance = pick(raw, "multiAssetsMargin totalWalletBalance totalMarginBalance availableBalance")
        if beat.get("verified"): balance["verified"] = beat["verified"]
        if "meter" in beat: balance["meter"] = beat["meter"]
        if isinstance(raw.get("positions"), list):
            balance["positions"] = [pick(p, "symbol positionAmt isolated") for p in raw["positions"]]
        active, local = [], []
        for order in orders:
            o = pick(order, "symbol orderId side type timeInForce status reduceOnly origQty executedQty price")
            if isinstance(order, dict) and re.fullmatch("DB-[0-9]{10}-[0-9a-f]{20}", str(order.get("clientOrderId"))):
                o["clientOrderId"] = order["clientOrderId"]
            active.append(o)
        for trade in trades:
            t = pick(trade, "pair is_short amount leverage trade_id open_rate open_timestamp")
            if isinstance(trade, dict) and isinstance(trade.get("orders"), list):
                if trade.get("enter_tag") in ("DeepBid", "RangeLong", "RangeShort"): t["enter_tag"] = trade["enter_tag"]
                t["orders"] = [pick(o, "order_id is_open ft_order_side filled") for o in trade["orders"]]
            local.append(t)
        save(root / ".deepbid", dict(
            observed=beat["observed"], tip=tip, until=until,
            positions=[pick(p, "symbol positionSide positionAmt markPrice") for p in positions],
            stops=[pick(o, "symbol algoId algoStatus orderType workingType side triggerPrice quantity closePosition reduceOnly")
                   for o in stops], balance=balance, orders=active, trades=local))
    except Exception:
        pass  # 缺本拍原件就不发新单，不干预守护原有决定。
