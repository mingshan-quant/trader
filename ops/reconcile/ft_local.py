"""唯一 FT 的只读本机投影。调用方先核准账户归属、本批独立读回和并发边界。"""
from dataclasses import dataclass
from types import SimpleNamespace

from freqtrade.enums import State
from freqtrade.persistence import Order, Trade

from ops.release.book import Order as Saved
from ops.risk.nav import Unproven, ref
from ops.risk.orders import decimal_text, symbol_ok
from ops.risk.protection import Snapshot, _qty
from .readback import Local, project


@dataclass(frozen=True, repr=False)
class Checked:
    """只收外部已核实的同批凭据，止损登记须独立于列表。"""
    protection: Snapshot | None
    known: bool
    quote: bool
    manageable: bool
    protection_failed: bool


def read_protection(bot, batch, symbol, *, reference, complete=False):
    """调用方已预留模式和逐单查询权重。完整性另证，不按查询返回时间推定。"""
    if (batch.symbol not in (None, symbol) or batch.conditional is None or not symbol_ok(symbol)
            or symbol in batch.invalid or not ref(reference)):
        raise ValueError("保护读取目标未核定")
    pair = symbol[:-4] + "/USDT:USDT"
    client = bot.exchange._api
    listed = tuple(o for o in batch.conditional if o["info"]["symbol"] == symbol)
    links, details = [], []
    for saved in Order.get_open_orders():
        if saved.ft_pair == pair and saved.ft_order_side == "stoploss":
            row = SimpleNamespace(side=saved.trade.trade_direction)
            link, report = bot._stop_detail(saved, row, pair)
            links.append(link)
            details.append(report)
    return Snapshot(batch.start_ns // 10**9, reference, complete is True,
                    client.fetch_margin_mode(pair), client.fetch_position_mode(pair),
                    tuple(links), listed, tuple(details))


def _ordinary(t, o, key, entry, batch):
    side = o.ft_order_side
    inc = side == t.entry_side
    if (o.ft_trade_id != t.id or o.ft_pair != t.pair or o.side != side or not ref(o.order_id)
            or not inc and side != t.exit_side or o.status != "open"):
        raise ValueError
    total, filled = _qty(o.amount), _qty(o.filled)
    if total - filled != _qty(o.remaining) or total <= filled:
        raise ValueError
    if inc and (not entry or entry.order_id not in (None, o.order_id)
                or not ref(t.enter_tag) or o.ft_order_tag != t.enter_tag or t.enter_tag != entry.request_id
                or _qty(entry.quantity) != total or _qty(entry.rules.limit_price) != _qty(o.price)):
        raise ValueError
    # 列表不再有该单时保留本机原号，交由 FT 同步终态。
    if batch.ordinary is None:
        raise ValueError
    for live in batch.ordinary:
        if live["symbol"] == t.pair and live["id"] == o.order_id and (
                o.order_type != live["type"] or inc and t.enter_tag != live["clientOrderId"]
                or o.order_type == "limit" and _qty(o.price) != _qty(live["price"])):
            raise ValueError
    return Saved(o.order_id, str(t.id), key, side, "entry" if inc else "exit",
                 decimal_text(total), decimal_text(filled), not inc)


def ft_positions(bot, batch, *, checked, reference, now, max_age, stopping,
                 coherent=False, complete=False, explicit=frozenset()):
    """供 make_sample 的 position_evidence 使用。explicit 只列独立核准的明示行。"""
    guard = bot._risk_guard
    coherent = coherent is True and batch.symbol is None and batch.orders_read and not batch.invalid
    if batch.symbol is not None:
        explicit = (frozenset({batch.symbol}) if type(explicit) is frozenset
                    and batch.symbol in explicit else frozenset())
    full = complete is True and coherent
    try:
        entries = {e.rules.symbol: e for e in guard.active_entries(now, settling=True)}
    except Unproven:
        entries, full = {}, False
    trades, orders = Trade.get_open_trades(), Order.get_open_orders()
    targets = set(entries)
    for pair in {t.pair for t in trades} | {o.ft_pair for o in orders}:
        if not isinstance(pair, str):
            full = False
            continue
        key = pair.removesuffix("/USDT:USDT") + "USDT"
        if not symbol_ok(key) or pair != key[:-4] + "/USDT:USDT":
            full = False
            continue
        targets.add(key)
    local = {}
    for key in sorted(targets):
        if coherent is not True and (type(explicit) is not frozenset or key not in explicit):
            continue
        pair = key[:-4] + "/USDT:USDT"
        entry = entries.get(key)
        try:
            proof = checked[key]
            if type(proof) is not Checked:
                raise ValueError
            current = [o for o in orders if o.ft_pair == pair]
            t, = [t for t in trades if t.pair == pair] or [None]
            if not t and entry and entry.order_id:
                original = Order.order_by_id(entry.order_id, pair)
                if original:
                    t = original.trade
                    if (t.is_open is not False or t.pair != pair or t.enter_tag != entry.request_id
                            or original.ft_order_tag != entry.request_id or original.ft_order_side != t.entry_side):
                        raise ValueError
            if not t and current and all(o.ft_order_side in ("stoploss", o.trade.exit_side) for o in current):
                # FT 平仓后仍可留下待补核的保护和普通退出单。只从原生关联取得持有人，不由此认定已平。
                t = current[0].trade
                if t.is_open is not False or t.pair != pair or any(o.ft_trade_id != t.id for o in current):
                    raise ValueError
                full = False
            side = t.trade_direction if t else entry.side
            if (t and t.exchange != bot.exchange.id or entry and entry.side != side
                    or side not in ("long", "short")):
                raise ValueError
        except (KeyError, AttributeError, ValueError, TypeError):
            full = False
            continue
        snap = None if key in batch.invalid else proof.protection
        known = proof.known is True
        try:
            quantity = decimal_text(_qty(t.amount)) if t and t.is_open else None
            if (not t and entry and not current and not entry.order_id and not _qty(entry.filled)
                    and known and full and not guard.pending_stop(key)):
                rejected = guard.entry_unplaced_at(entry.request_id)
                if rejected is None or rejected < batch.start_ns // 10**9:
                    # 这里只投影本机数量。已送出或结果不明的原号仍占槽，
                    # 由 _recover_initial 按客户号、交易所单号、零成交终态逐项核销。
                    quantity = entry.filled
            if t and t.is_open is False:
                # 已平 Trade.amount 仍可保留上次仓量。仅按同一原单及本机逐单实际成交核算。
                if any(o.ft_pair != pair or o.ft_order_side not in (t.entry_side, t.exit_side, "stoploss")
                       for o in t.orders):
                    raise ValueError
                net = sum(_qty(o.filled) * (1 if o.ft_order_side == t.entry_side else -1) for o in t.orders)
                if net == 0:
                    quantity = decimal_text(net)
            saved = tuple(_ordinary(t, o, key, entry, batch) for o in current if o.ft_order_side != "stoploss")
            # 退出标签是原因。只对保护按本机持久原号与独立登记复核。
            stops = [o for o in current if o.ft_order_side == "stoploss"]
            if not isinstance(snap, Snapshot) or len(stops) != len(snap.local):
                raise ValueError
            for o in stops:
                link, = (s for s in snap.local if s.order_id == o.order_id)
                if (o.ft_trade_id != t.id or o.side != t.exit_side or not ref(o.ft_order_tag)
                        or o.ft_order_tag != link.client_id or _qty(o.amount) != _qty(link.quantity)
                        or _qty(o.stop_price) != _qty(link.trigger) or _qty(o.filled)):
                    raise ValueError
        except (KeyError, AttributeError, ValueError, TypeError, ArithmeticError):
            full, known, quantity, saved = False, False, None, ()
            snap = None
        local[key] = Local(side, quantity, saved, snap, known, proof.quote, proof.manageable,
                           proof.protection_failed, closed_pending=t is not None and t.is_open is False)
    # 无 Trade 或本地投影损坏时也要保留已核实的非零仓。方向和数量由
    # project 用同批的原始行与原生解析逐项复核。不能据此认领交易或认零。
    for position in batch.positions:
        try:
            key = position["info"]["symbol"]
            if key in local or not symbol_ok(key):
                continue
            full = False
            if not coherent and (type(explicit) is not frozenset or key not in explicit):
                continue
            proof = checked[key]
            if type(proof) is Checked and _qty(position["contracts"]) > 0:
                local[key] = Local(position["side"], None, (), None, False,
                                   proof.quote, proof.manageable, proof.protection_failed)
        except (KeyError, AttributeError, ValueError, TypeError, ArithmeticError):
            full = False
    v3 = batch.evidence(targets=frozenset(targets), reference=reference, coherent=coherent)
    # 未核准整批时只认有独立依据的明示行。缺行不核零，不承认整户完成。
    raw = v3 if v3.coherent else batch.raw_positions
    return project(raw_positions=raw, positions=batch.positions, ordinary=batch.ordinary,
                   conditional=batch.conditional, local=local, at=v3.at, reference=reference,
                   complete=full, running=bot.state in (State.RUNNING, State.PAUSED),
                   stopping=stopping, now=now, max_age=max_age)
