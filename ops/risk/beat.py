"""只在原有撤平、许可决策完成后交给本机只读消费者。绝不转存原始账户或请求头。"""
import json, re
from email.utils import parsedate_to_datetime
from fractions import Fraction as F
from hashlib import sha256
from .nav import encode, replace_file

DAY = 86400000
POINT = "ms sure value born"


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


def _last(root, tip):
    record = json.loads((root / ".deepbid").read_bytes())
    data = record["data"]
    if not tip or data["tip"] != tip or sha256(encode(data)).hexdigest() != record["digest"]:
        raise ValueError
    return data


def previous_stops(root, parent):
    # 上一拍实读的标签只在本账的直接前一代有效，不能拿旧副本认后来开的仓。
    if not parent: return {}
    try:
        stops = _last(root, parent)["balance"]["verified"]
        if isinstance(stops, dict): return stops
    except Exception: pass
    return {}


def _recover(beat, prior, nav, old):
    # 只复核上一拍空仓转单仓的单笔手续费，不能用复核拍价格顶替成交拍。
    wait = prior["day_wait"]
    day = wait["day"]
    before = day["now"]
    symbol, = old["held"]
    left, right = before["ms"], beat["observed"]
    stamp = prior["meter"][0]
    fee, = [r for r in beat["day_rows"] if int(r["time"]) >= left]
    debit = F(wait["wallet"]) - F(old["wallet"])
    shares = F(old["shares"])
    if (not left < fee["time"] < right or not old["ms"] <= stamp < right
            or fee["time"] > stamp or left // DAY != nav["ms"] // DAY
            or fee["asset"] != "USDT" or fee["incomeType"] != "COMMISSION"
            or fee["symbol"] != symbol or not debit > 0 or F(fee["income"]) != -debit
            or old["paid"] == nav["paid"] or "COMMISSION"+str(fee["tranId"]) not in nav["paid"]
            or any(nav[k] != old[k] for k in ("shares", "ledger", "wallet", "held"))
            or F(prior["totalWalletBalance"]) != F(old["wallet"]) or shares <= 0):
        return None
    value = F(prior["totalMarginBalance"]) / shares
    if value <= 0:
        return None
    point = dict(ms=max(old["ms"], fee["time"]), born=old["born"], value=str(value), sure=True)
    if value < F(day["days"][-1][1]["value"]):
        day["days"][-1][1] = point
    return day["days"]


def _day(root, beat, nav, previous):
    # 只存各日实读的最差拍和末拍。单位净值已含浮盈亏、剔除划转，不拿钱包差额算日损。
    try:
        ms = nav["ms"]
        if (not previous or nav["locked"] or previous["locked"] or previous["born"] != nav["born"]
                or not previous["ms"] < beat["observed"] <= ms or ms - previous["ms"] >= 12000
                or beat["observed"] // DAY != ms // DAY or F(nav["value"]) <= 0):
            return None
        now = pick(nav, POINT)
        days = []
        if nav["sure"] is False or previous["sure"] is False:
            prior = _last(root, beat["parent"])["balance"]
            if nav["sure"] is False:
                day = prior["daily"]
                if (previous["sure"] is True and day and day["now"] == pick(previous, POINT)
                        and previous["ms"] // DAY == ms // DAY and not previous["held"]
                        and len(nav["held"]) == 1 and F(previous["wallet"]) > F(nav["wallet"])
                        and all(nav[k] == previous[k] for k in ("shares", "ledger"))):
                    beat["wait_day"] = dict(day=day, wallet=previous["wallet"])
                return None
            if nav["sure"] is not True or previous["sure"] is not False:
                return None
            days = _recover(beat, prior, nav, previous)
            if not days:
                return None
        elif nav["sure"] is not True or previous["sure"] is not True:
            return None
        try:
            prior = _last(root, beat["parent"])["balance"].get("daily")
            if prior and prior["now"] == pick(previous, POINT):
                days = prior["days"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if previous["ms"] // DAY < ms // DAY:
            days.append([now, now])
        elif not days:
            return None
        elif F(now["value"]) < F(days[-1][1]["value"]):
            days[-1][1] = now
        return dict(days=days, now=now)
    except Exception:
        return None  # 缺日损记录不能影响止损交接。


def publish(root, beat, until):
    try:
        nav, previous, tip = beat.get("book", ({}, None, None))
        if (previous and nav["sure"] and not nav["locked"] and previous["born"] == nav["born"]
                and previous["ms"] // DAY + 1 == beat["observed"] // DAY == nav["ms"] // DAY
                and nav["ms"] % DAY < 12000):
            # 只认实际跨日的那一拍。中途重启、错过零点或换账，不拿之后的价格补起点。
            try: save(root / ".deepbid-day", pick(nav, POINT))
            except OSError: pass
        orders, stops, positions, trades = beat["venue"]
        raw = beat.get("balance")
        if not isinstance(raw, dict): raw = {}
        balance = pick(raw, "multiAssetsMargin totalWalletBalance totalMarginBalance availableBalance")
        balance["daily"] = _day(root, beat, nav, previous)
        if "wait_day" in beat: balance["day_wait"] = beat["wait_day"]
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
            positions=[pick(p, "symbol positionSide positionAmt markPrice entryPrice") for p in positions],
            stops=[pick(o, "symbol algoId algoStatus orderType workingType side triggerPrice quantity closePosition reduceOnly")
                   for o in stops], balance=balance, orders=active, trades=local))
    except Exception:
        pass  # 缺本拍原件就不发新单，不干预守护原有决定。
