"""单写者隔离演练入口。仅产出本地判定、证据和待办，不连接交易所或交易进程。"""
from dataclasses import asdict
from hashlib import sha256
from secrets import token_hex
import json

from .nav import Nav, Policy, Sample, Unavailable, Unproven, UnprovenTail, number, ref, stamp
from .orders import ActiveEntry, Checks, Minimum, Readback, Receipt, Resolution, decimal_text, reconcile
from .store import RiskStore, exclusive


# USD-M 入场参数、精度、价格数量过滤及撮合窗口明确拒绝。
ENTRY_PARAMETER_REJECTIONS = (
    -1100, -1101, -1102, -1103, -1104, -1105, -1106, -1111, -1114, -1115, -1116, -1117, -1118,
    -1128, -1130, -1136, -4001, -4002, -4003, -4004, -4005, -4013, -4014, -4015, -4016,
    -4023, -4024, -4029, -4030, -4060, -5028,
)


class Guard:
    def __init__(self, directory):
        self._lock = exclusive(directory)
        self._state = None
        self._fresh = False
        self._active = False

    def __enter__(self):
        root = self._lock.__enter__()
        try:
            self.store = RiskStore(root)
        except Exception:
            self._lock.__exit__(None, None, None)
            raise
        self._active = True
        return self

    def __exit__(self, *args):
        self._active = self._fresh = False
        try:
            self.store.retry_pending()
        finally:
            self._lock.__exit__(*args)

    def _check(self):
        if not self._active:
            raise RuntimeError("须持有本机写入权")

    def provision(self, sample: Sample, policy: Policy, now: int, *, scope=None):
        """仅供有独立首次证明的空环境。恢复路径绝不调用。"""
        self._check()
        if (self._state or self.store.path.exists() or self.store.unknown or self.store.halted
                or any(self.store.events.iterdir())):
            raise ValueError("已有历史，禁止重新起算")
        tag = self.store.bind(scope)
        nav = Nav.first(sample, now, policy)
        self.store.mark_first(now, policy.max_age)
        self._state = dict(policy=asdict(policy), nav=asdict(nav), first={}, intents={},
                           bad=[], force=[], active={}, expected=[], unhealthy=False, readback_at=sample.at)
        if tag:
            self._state["scope_tag"] = tag
        self.store.append(self._state, now)
        self._fresh = True

    def recover(self, peer, trusted_tip: str, now: int, *, scope=None, retained=None):
        self._check()
        if self._state is not None:
            raise ValueError("本轮已打开")
        self._state = self.store.recover(peer, trusted_tip, now, scope=scope, retained=retained)
        self._fresh = False  # 必须重查交易所流水与权益
        if self._state:
            for pair, item in self.store.pending(now).items():
                if item["forced"]:
                    self._require_exit(pair, item.get("readback_at", 0))

    def _require_exit(self, pair, at):
        """只继承减险义务，不以待办替代入场回报或建账证明。"""
        s = self._state
        if pair not in s["force"]:
            s["force"].append(pair)
        rid = s["active"].get(pair)
        if rid and not s["intents"][rid]["done"] and pair not in s["bad"]:
            s["bad"].append(pair)
        s["readback_at"] = max(s.get("readback_at", 0), at)

    @property
    def nav(self):
        if not self._state:
            return None
        return Nav(**self._state["nav"])

    @property
    def first_evidence(self):
        return self._state["first"].copy() if self._state else {}

    @property
    def first_complete(self):
        return all(k in self.first_evidence for k in ("trade", "stop", "equity"))

    def status(self, now: int) -> str:
        if self.store.halted:
            return "halt"
        if not self._active or not self._state or not self.store.intact(now):
            return "continuity"
        if (self.store.deferred or not self._fresh or not stamp(now) or self._state["unhealthy"]
                or self._state.get("unbooked")
                or now < max(self.store.pending_since, self._state.get("readback_at", 0))
                or not 0 <= now - self.nav.at <= self._state["policy"]["max_age"]):
            return "hold"
        return "ready"

    def observe(self, sample: Sample, now: int):
        self._check()
        self._fresh = False
        if self._state and self.store.intact(now):
            pending = self._state.get("unbooked", ())
            try:
                nav = self.nav.update(sample, now, Policy(**self._state["policy"]), pending=pending)
            except Unavailable:
                return self.status(now)
            except Unproven as exc:
                try:
                    if isinstance(exc, UnprovenTail):
                        self._state["unproven_tail"] = True
                        self._record_nav(exc.nav, now)
                finally:
                    self.store.event("continuity", now, "划转流水或划转前权益无法核准，停止新增风险")
            else:
                self._state["unbooked"] = [
                    flow.identity() for flow in sample.transfers[len(nav.ledger):]
                ] + [row for row in pending if row["at"] > sample.through]
                self._record_nav(nav, now)
                self._fresh = True
        return self.status(now)

    def _record_nav(self, nav, now):
        if nav.locked and not self.store.halted:
            self._state["halt_at"] = now
            self.store.event("halt", now, "单位净值回撤达到触发线，已全停")
        self._state["nav"] = asdict(nav)
        self.store.append(self._state, now)

    def reserve(self, *, request_id: str, side: str, rules: Minimum, checks: Checks,
                confirm, size, now: int, action: str) -> str | None:
        """只登记未晋级候选的仿真拟发量。任何回调异常或拒绝均不得通过。"""
        self._check()
        if (action != "open" or self.status(now) != "ready" or side not in ("long", "short")
                or not isinstance(rules, Minimum)
                or not ref(request_id) or not isinstance(checks, Checks) or not checks.passed()):
            return None
        s = self._state
        if (now < s.get("readback_at", 0)
                or request_id in s["intents"] or rules.symbol in s["bad"] + s["force"]
                or rules.symbol in s["active"] or rules.symbol in s["expected"]
                or any(not intent["done"] and (not self.first_complete
                       or intent["rules"]["symbol"] == rules.symbol)
                       for intent in s["intents"].values())):
            return None
        try:
            qty = rules.quantity(now, s["policy"]["max_age"])
            if confirm() is not True or number(size()) != number(qty):
                return None
        except Exception:
            return None
        if (self.status(now) != "ready" or request_id in s["intents"]
                or rules.symbol in s["active"] or rules.symbol in s["expected"]
                or not self.first_complete and any(not i["done"] for i in s["intents"].values())):
            return None
        s["intents"][request_id] = dict(rules=asdict(rules), side=side, qty=qty,
                                        at=now, done=False, receipts=[], order_id=None)
        s["active"][rules.symbol] = request_id
        s["readback_at"] = now
        self.store.append(s, now)  # 先占槽位再返回；结果未知时绝不重发
        return qty

    def record_entry_basis(self, cid, terms, amount, leverage, now):
        self._check()
        item = self._state["intents"][cid]
        if (item["done"] or item["order_id"] is not None or "basis" in item
                or self._state["active"].get(item["rules"]["symbol"]) != cid):
            raise ValueError("入场依据与占位不符")
        item["basis"] = dict(at=item["at"], terms=terms, amount=amount, leverage=leverage)
        self.store.append(self._state, now)

    def entry_basis(self, cid):
        self._check()
        return self._state["intents"][cid].get("basis")

    def entry_unplaced_at(self, cid):
        """只有已持久核准的未送出或明确拒绝能给出时点。"""
        self._check()
        return self._state["intents"][cid].get("unplaced", {}).get("at")

    def record_unplaced(self, cid, reason, now, *, stop=None):
        """只记本次未送出或明确拒绝，等下一次独立读回。"""
        self._check()
        s = self._state
        if stop is None:
            key, name = cid, "intents"
            item = s[name][key]
            valid = (s["active"].get(item["rules"]["symbol"]) == cid and not item["done"]
                     and item["order_id"] is None and not item["receipts"])
            codes = (-1021, -2018, -2019, -4164, -5021, -5022, *ENTRY_PARAMETER_REJECTIONS)
        else:
            key, name = stop, "pending_stops"
            item = s[name][key]
            valid = item["cid"] == cid
            codes = (-1021, -2019, -2021)
        if (not valid or "unplaced" in item or not stamp(now) or now < item["at"]
                or (reason != "not_sent" and (type(reason) is not int or reason not in codes))):
            raise ValueError("未成交依据不符")
        updated = dict(item, unplaced=dict(reason=reason, at=now))
        state = {**s, name: {**s[name], key: updated}}
        self.store.append(state, now)
        self._state = state

    def active_entries(self, now: int, *, settling=False) -> tuple[ActiveEntry, ...]:
        """按仍占用的槽位恢复原号。未知历史不能解释为空，已锁时仍可核对。"""
        self._check()
        if not stamp(now) or not self._state or not self.store.intact(now):
            raise Unproven("入场登记连续性未核准")
        targets = self._state["active"].copy()
        if settling:
            # 原委托先核销，持久撤平待办仍须等下次整户读回。仅返回有唯一原号的目标。
            for pair, pending in self.store.pending(now).items():
                if pair in targets:
                    continue
                matches = [key for key, item in self._state["intents"].items()
                           if item["rules"]["symbol"] == pair and item["side"] == pending["side"]
                           and item["done"] and item["order_id"] and item["receipts"]
                           and item["receipts"][-1]["at"] >= pending["since"]
                           and item["receipts"][-1]["terminal"] is True
                           and item["receipts"][-1]["orders_clear"] is True
                           and item["receipts"][-1]["reconciled"] is True]
                if len(matches) == 1:
                    targets[pair] = matches[0]
        entries = []
        for pair, request_id in sorted(targets.items()):
            intent = self._state["intents"][request_id]
            rules = Minimum(**intent["rules"])
            if rules.symbol != pair:
                raise Unproven("合约登记不一致")
            rows = intent["receipts"]
            entries.append(ActiveEntry(request_id, intent["order_id"], rules, intent["side"],
                                       intent["qty"], rows[-1]["filled"] if rows else "0", intent["done"]))
        return tuple(entries)

    def limit_receipt(self, result: Receipt, order: dict, now: int) -> str:
        """先核对原始客户号和交易所回报，再由现有收据逻辑绑定委托与判定超量。"""
        try:
            entries = self.active_entries(now)
        except Unproven:
            return "unknown"
        for entry in entries:
            if entry.consistent_limit_report(order, result):
                return self.receipt(result, now)
        return "unknown"

    def receipt(self, result: Receipt, now: int) -> str:
        self._check()
        s = self._state
        if not s or not self.store.intact(now) or result.request_id not in s["intents"]:
            return "unknown"
        intent = s["intents"][result.request_id]
        pair = intent["rules"]["symbol"]
        if (intent["done"] or pair != result.symbol or not ref(result.exchange_ref)
                or not ref(result.order_id)
                or not stamp(result.at) or not stamp(now) or result.at < intent["at"]
                or not 0 <= now - result.at <= s["policy"]["max_age"]):
            return "unknown"
        try:
            qty = number(intent["qty"])
            original, filled, current = map(number, (result.original, result.filled, result.position))
            previous = intent["receipts"][-1] if intent["receipts"] else None
            if previous and (result.at < previous["at"] or filled < number(previous["filled"])):
                return "unknown"
            if result.fee is not None:
                number(result.fee)
            if result.held_equity is not None:
                number(result.held_equity)
        except ValueError:
            return "unknown"

        oversized = max(original, current, filled) > qty
        stale = result.at < s.get("readback_at", 0)
        if oversized:
            fingerprint = sha256(json.dumps(asdict(result), sort_keys=True).encode()).hexdigest()
        if stale:
            # 只补录已登记的同一笔超量事实，不以旧回报解除减险或退回读回时点。
            if (not oversized or pair not in s["force"] or previous == asdict(result)
                    or self.store.pending(now).get(pair, {}).get("force_receipt") != fingerprint
                    or self.store.unknown):
                return "unknown"
        if (intent["order_id"] not in (None, result.order_id)
                or any(k != result.request_id and other["order_id"] == result.order_id
                       and other["rules"]["symbol"] == pair for k, other in s["intents"].items())):
            if pair not in s["bad"]:
                s["bad"].append(pair)
            intent.setdefault("conflicts", []).append(asdict(result))
            self.store.append(s, now)
            return "mismatch"
        if previous == asdict(result):
            if pair in s["force"]:
                return "exit"
            return "mismatch" if pair in s["bad"] else "pending"
        if oversized:
            self._require_exit(pair, result.at)
            pending = self.store.pending(now)
            item = pending.setdefault(pair, dict(since=now, side=intent["side"],
                                                 quantity=decimal_text(current) if current >= 0 else ""))
            item.update(forced=True, force_receipt=fingerprint,
                        readback_at=max(item.get("readback_at", 0), s["readback_at"]))
            self.store.save_pending(pending)
            if self.store.unknown:
                return "unknown"
        # 通知或写日志中断时，不能把尚未持久化的回报当成已处理。
        intent = dict(intent, receipts=list(intent["receipts"]))
        s = dict(s, intents={**s["intents"], result.request_id: intent},
                 first=s["first"].copy(), active=s["active"].copy(),
                 force=list(s["force"]), bad=list(s["bad"]), expected=list(s["expected"]))
        intent["order_id"] = result.order_id
        s["readback_at"] = max(s.get("readback_at", 0), result.at)
        intent["receipts"].append(asdict(result))
        flat = not stale and current == 0 and result.orders_clear is True and result.reconciled is True
        mismatch = (original != qty or not 0 <= current <= filled <= qty
                    or result.side != intent["side"] or result.isolated is not True)
        if mismatch and pair not in s["bad"]:
            s["bad"].append(pair)
        if filled > 0 and not s["first"].get("reported"):
            self.store.event("first_fill", now, "首笔成交已读回，逐项核对证据",
                             symbol=pair, side=intent["side"], quantity=decimal_text(filled),
                             once=result.request_id)
            s["first"]["reported"] = result.request_id

        if pair in s["bad"]:
            if flat and result.terminal is True and ref(result.repair_ref):
                s["bad"].remove(pair)
                intent["done"] = True
        elif result.terminal is True and result.reconciled is True:
            if filled == 0:
                intent["done"] = flat
            elif result.fee is not None:
                evidence = s["first"]
                previously_complete = self.first_complete
                evidence.setdefault("trade", result.request_id)
                if ref(result.stop_ref):
                    evidence.setdefault("stop", result.request_id)
                if result.held_equity is not None:
                    evidence.setdefault("equity", result.request_id)
                complete = all(k in evidence for k in ("trade", "stop", "equity"))
                intent["done"] = complete or flat
                if complete and not previously_complete:
                    self.store.event("first_fill", now, "方向、逐仓、费用、止损和有仓权益均已核对",
                                     symbol=pair, side=intent["side"], quantity=decimal_text(filled),
                                     once="verified:" + result.request_id)
        if intent["done"] and flat:
            s["active"].pop(pair, None)
            if pair in s["expected"]:
                s["expected"].remove(pair)
        self.store.append(s, now)
        self._state = s
        if pair in s["force"]:
            return "exit"
        if pair in s["bad"]:
            return "mismatch"
        return "verified" if intent["done"] else "pending"

    def pending_stop(self, symbol):
        self._check()
        return (self._state or {}).get("pending_stops", {}).get(symbol, {}).copy()

    def stops_to_check(self, at):
        self._check()
        return tuple((pair, stop.copy()) for pair, stop in (self._state or {}).get("pending_stops", {}).items()
                     if stamp(at) and at > stop["at"] and "unplaced" not in stop)

    def settle_stop(self, row, link, owner, report, now, *, execution=None):
        """核销同一持仓的保护请求。成交时必须另有 FT 已结转并逐笔核准的执行号。"""
        from .protection import _matches

        old = self.pending_stop(row.symbol)
        pair = row.symbol[:-4] + "/USDT:USDT"
        if (not old or not self.store.intact(now) or row.protection_known is not True
                or row.known is not True or row.side != old["side"] or owner != old["owner"]
                or old["at"] >= self._state["readback_at"]):
            return False
        if "unplaced" in old:
            if (old["cid"] != link or old["unplaced"]["at"] >= self._state["readback_at"]
                    or report != [] or row.other_orders or number(row.protective)):
                return False
        elif (old["cid"] != link.client_id or number(old["qty"]) != number(link.quantity)
                or number(old["price"]) != number(link.trigger)):
            return False
        elif execution is not None:
            if (not ref(execution) or report["id_stop"] != execution or report["id"] != link.order_id
                    or report["symbol"] != pair or report["status_stop"] != "triggered"
                    or report["status"] not in ("closed", "expired", "canceled")
                    or report["reduceOnly"] is not True or not number(str(report["filled"]))):
                return False
        elif not _matches(report, row, link, pair, terminal=True):
            return False
        pending = self._state["pending_stops"].copy()
        pending.pop(row.symbol)
        state = dict(self._state, pending_stops=pending)
        self.store.append(state, now)
        self._state = state
        return True

    def stop_under_review(self, symbol, now):
        self._check()
        return (not self._state or not self.store.intact(now)
                or symbol in self._state["expected"] or bool(self.pending_stop(symbol)))

    def reserve_stop(self, row, trigger, owner, now):
        """同一保护请求先留存再交 FT。未知回报不得用重复空列表消除。"""
        self._check()
        if (not self._state or not self.store.intact(now) or self.pending_stop(row.symbol)
                or row.protection_known is not True or row.protection_failed is not False
                or row.manageable is not True or not ref(owner) or number(trigger) <= 0):
            return None
        qty, _, covered = row.quantities()
        if not qty or covered:
            return None
        cid = "sl" + token_hex(16)
        state = dict(self._state)
        pending = dict(state.get("pending_stops", {}))
        pending[row.symbol] = dict(cid=cid, qty=decimal_text(qty), price=trigger,
                                   owner=owner, side=row.side, at=now)
        state["pending_stops"] = pending
        self.store.append(state, now)
        self._state = state
        return cid

    def inspect(self, view: Readback, now: int, normal_interval: int) -> Resolution:
        """独立于策略的退出分支。交易所全量、逐合约及本地一致读回后才可消除待办。"""
        self._check()
        if not stamp(normal_interval):
            raise ValueError("需要实测正常间隔")
        s = self._state
        prior = self.store.pending(now)
        source = s or self.store.exit_state or {}
        at = source.get("readback_at", 0)
        settled = {pair for pair in self.store.cleared if self.store.settled(pair, at)}
        force = set(source.get("force", ())) - settled
        force.update(pair for pair, item in prior.items() if item.get("forced"))
        expected = (set(source.get("expected", ())) - settled) | set(prior)
        active = {k: v for k, v in source.get("active", {}).items() if k not in settled}
        intents = source.get("intents", {})
        outstanding = {pair for pair, rid in active.items() if not intents[rid]["done"]}
        expired = frozenset(pair for pair in outstanding
                            if now - intents[active[pair]]["at"] >= normal_interval)
        max_age = s["policy"]["max_age"] if s else self.store.exit_max_age
        # 窗口内但早于本次入场、最近回报、触发全停或前一次仓位核验的快照不能消除待办。
        # 账本暂停写入时，逐笔仓位核对仍在推进。两种来源只能提高时间下界。
        cutoff = max(self.store.exit_readback_at, s.get("readback_at", 0) if s else 0)
        if s and self.store.halted:
            cutoff = max(cutoff, s.get("halt_at", s["nav"]["at"]))
        current = (stamp(now) and stamp(view.at) and 0 <= now - view.at <= max_age
                   and view.at >= cutoff and ref(view.exchange_ref))
        rows = {}
        if current:
            for row in view.exposures:
                try:
                    qty, increase, protected = row.quantities()
                except (ValueError, AttributeError):
                    continue
                pair = row.symbol
                rows[pair] = (row, qty, increase, protected)
                if pair in active:
                    minimum = number(intents[active[pair]]["qty"])
                    if qty + increase > minimum:
                        force.add(pair)
                        if s and pair in outstanding and pair not in s["bad"]:
                            s["bad"].append(pair)
        # 按首次查实的缺口计时，换客户号或重启不能延长。只用新快照判定仍未覆盖。
        overdue = set()
        if current and s:
            gaps = s.setdefault("protection_gaps", {})
            for pair, (row, qty, _, protected) in rows.items():
                if row.protection_known is not True:
                    continue
                if qty <= protected:
                    gaps.pop(pair, None)
                # 停止态首次见仓时还不能补保护。既有尝试不因重启或切换状态重置。
                elif view.running is True and view.at - gaps.setdefault(pair, view.at) > normal_interval:
                    overdue.add(pair)

        def plan(can_protect):
            return reconcile(view, halted=self.store.halted, forced=force,
                             expected=expected | set(active), now=now, max_age=max_age,
                             expired=expired, can_protect=can_protect, overdue=overdue)

        writable = bool(s) and self.store.intact(now)
        if current:
            self.store.exit_readback_at = view.at
            result = plan(writable)
        else:
            result = Resolution(False, ("未确认",), ())
        pending = set(result.pending)
        # 连续性停止后不得补录入场回报。全量核准的零仓零单可以结清撤平，
        # 不解除停止标记或恢复开仓权。正常模式仍须等原委托终态。
        if (not self.store.unknown or not current or "未确认" in pending
                or now < self.store.pending_since):
            pending |= outstanding
        if now < self.store.pending_since:
            # 暂不消除既有待办，仍允许处理已核准的减险任务。
            pending.add("未确认")
        if not current or "未确认" in pending:
            pending |= expected | force | set(active)
        if writable:
            if (current and "未确认" not in pending and view.running is True
                    and len(rows) == len(view.exposures)):
                for pair in outstanding & rows.keys():
                    item = intents[active[pair]]
                    proof = item.get("unplaced")
                    row, qty, increase, protected = rows[pair]
                    if (proof and proof["at"] < view.at and not item["receipts"]
                            and item["order_id"] is None and row.side == item["side"]
                            and row.known is True and row.manageable is True and row.local_match is True
                            and row.protection_known is True and not self.pending_stop(pair)
                            and not (qty or increase or protected or row.other_orders)
                            and pair not in s["bad"] and pair not in force):
                        item["done"] = True
                        item["empty"] = dict(at=view.at, exchange_ref=view.exchange_ref)
                        pending.discard(pair)
            if current:
                s["readback_at"] = view.at
            s["expected"] = sorted(pending - {"未确认"})
            s["force"] = sorted(force & pending)
            s["unhealthy"] = bool("未确认" in pending or view.running is not True
                                  or view.stopping is True)
            # 仅在其余状态可界定时，把明确的行级同步差异交给 expected 逐合约拦截。
            can_scope = (self.first_complete and view.stopping is False and pending <= rows.keys()
                         and all(r.protection_known is True and r.protection_failed is False
                                 for r, *_ in rows.values()))
            for pair, (row, qty, _, protected) in rows.items():
                scoped = can_scope and row.local_match is False and pair in pending
                if (row.known is not True or qty > protected or row.manageable is not True
                        or (row.local_match is not True and not scoped)):
                    s["unhealthy"] = True
                stop = s.get("pending_stops", {}).get(pair)
                if (stop and view.at > stop["at"] and row.known is True and row.local_match is True
                        and row.protection_known is True and view.complete is True
                        # 先看独立读回。待核原入场仍占用槽位，不把它误作未结止损。
                        and qty == protected and (qty or (
                            pair not in result.pending and "未确认" not in pending))):
                    s["pending_stops"].pop(pair, None)
                if pair not in pending and view.complete is True and view.local_match is True:
                    s["active"].pop(pair, None)
            try:
                self.store.append(s, now)
            except (OSError, ValueError):
                if not self.store.unknown:
                    raise
                # 本次不能登记补保护。只重算已核准快照的减险动作，不重放账本或持久强退。
                if current:
                    result = plan(False)
        self._track(rows, pending, prior, force, now, normal_interval,
                    confirmed=current and "未确认" not in pending)
        return Resolution(not pending, tuple(sorted(pending)), result.tasks)

    def _track(self, rows, pending, prior, force, now, normal_interval, *, confirmed):
        todo = {}
        for pair in pending - {"未确认"}:
            if not self.store.halted and pair not in force:
                if pair in rows:
                    row, qty, increase, protected = rows[pair]
                    # 持仓仍然计入敞口。核准接管及保护后，解除的只是异常提醒。
                    if (confirmed and not self.store.unknown and row.known is True
                            and row.local_match is True and row.manageable is True
                            and row.protection_known is True and row.protection_failed is False
                            and qty and qty == protected and not increase and not row.other_orders):
                        continue
                    if pair not in prior and row.manageable is True and row.local_match is True:
                        continue
                elif pair not in prior:
                    continue
            # 原号收据按仓单采样时刻登记。已核准的同批待办也从该时刻起算。
            since = self.store.exit_readback_at if confirmed and pair in rows else now
            item = prior.get(pair, dict(since=since, side="", quantity="")).copy()
            item["forced"] = pair in force
            item["readback_at"] = self.store.exit_readback_at
            if pair in rows and (pair not in prior or any(rows[pair][1:]) or (
                    confirmed and rows[pair][0].known is True and rows[pair][0].local_match is True)):
                row, qty, increase, protected = rows[pair]
                item.update(side=row.side, quantity=decimal_text(qty or increase or protected),
                            remainder=decimal_text(increase) if qty and increase else "")
            todo[pair] = item
            if now - item["since"] < normal_interval:
                continue
            reason = "撤平未核准，保留待办并继续核查"
            if pair not in rows or not rows[pair][0].known:
                reason = "委托或持仓未确认，数量按最后读回，继续核查"
            elif rows[pair][0].manageable is not True:
                reason = "交易进程无法接管，保留撤平待办"
            elif rows[pair][1] and rows[pair][0].quote is not True:
                reason = "缺少报价，持仓仍未平"
            elif rows[pair][1]:
                reason = "持仓仍未平，继续核查"
            elif rows[pair][2]:
                reason = "增险余单未撤，继续核查"
            elif (confirmed and not self.store.unknown and rows[pair][0].local_match is True
                  and rows[pair][0].protection_known is True and not rows[pair][3]
                  and not rows[pair][0].other_orders):
                reason = "仓单读空，原单与退出成交待对账，未确认结清"
            key = f"{pair}:{item['since']}:{item['side']}"
            self.store.event("unresolved", now, reason, symbol=pair, side=item["side"],
                             quantity=item["quantity"], once=f"{key}:{reason}:{item['quantity']}")
            if item.get("remainder"):
                self.store.event("unresolved", now, "增险余单未核准撤销，继续核查",
                                 symbol=pair, side=item["side"], quantity=item["remainder"],
                                 once=f"{key}:entry:{item['remainder']}")
        cleared = set(rows) - pending if confirmed and self.store.unknown else set()
        cleared = {p for p in cleared if not self.store.settled(p, self.store.exit_readback_at)}
        # 损坏的副本也可能只保留核销时点，空待办仍要补写。
        if todo != prior or cleared or self.store.pending_repair:
            self.store.save_pending(todo, cleared=cleared)
