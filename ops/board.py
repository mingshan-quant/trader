"""原生缺口：合并异机快照、交易库、研究台账和本机派工回执。看板只放现状，事件按日本日期归档。"""
import collections, fcntl, hashlib, json, os, re, statistics, subprocess, sys, time
from pathlib import Path
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from math import isfinite, isqrt
from ops.dispatch.pending import NAMES
from ops.risk.nav import F, replace_file, snapshot

STATE = Path.home() / "Library/Application Support/mingshan-quant"
TITLES = {"halt":"账户全停", "continuity":"净值记录连续性未确认",
          "unresolved":"持仓或委托待核", "first_fill":"首笔成交待核验",
          "deploy":"丞相换版未成", "replay":"实盘和回测不符，或发单超过 30 秒", "size":"实开数量和应开不符",
          "stuck":"开仓许可停发满 10 分钟", "unlock":"全停或断档已解除，待核是不是明山点的"}

UNKNOWN = "读不到"
READ_ERRORS = (OSError, KeyError, TypeError, ValueError, IndexError, ArithmeticError, AttributeError)


def japan(at, fmt="%F"):
    return time.strftime(fmt, time.gmtime(at + 32400))


def read(path):
    return path.read_text() if path.exists() else ""


def screen_enabled(root):
    # 还没收到现行令的旧工作区沿用旧日报。切换后即使令已办完、移走，也不会再往首屏追加流水。
    return ((root/"工作记录.md").exists() or (root/"策略库/令/现行.md").exists()
            or (root/"明山看板归档/切换前.md").exists())


def record_days(root, log, extra=""):
    # 先写归档再清当日文件。中间断电，重跑只补没落盘的整条记录，不覆盖同日已有的归档。
    path = root/"工作记录.md"
    day = japan(time.time())
    groups = collections.defaultdict(list)
    for text in (log, extra):
        for entry in re.split(r"(?m)(?=^- \d{4}-\d\d-\d\d )", text):
            stamp = re.match(r"- (\d{4}-\d\d-\d\d) ", entry)
            if entry.strip(): groups[stamp[1] if stamp else day].append(entry.strip())
    current_log = ""
    for stamp, entries in groups.items():
        dest = root/"明山看板归档"/f"{stamp}.md"
        if stamp == day:
            current_log = "\n\n".join(dict.fromkeys(entries)) + "\n"
        else:
            prior = read(dest)
            missing = [s for s in entries if s not in prior]
            if missing: replace_file(dest, "\n\n".join(missing + [prior.rstrip()]).rstrip() + "\n")
    if current_log != log or not path.exists(): replace_file(path, current_log)
    return current_log


def prepare(root):
    # 在 .board.lock 内切换。原件只改名，哪怕在改名后、生成首页前中断，也能从原件恢复。
    path, history = root/"明山看板.md", root/"明山看板归档"
    history.mkdir(mode=0o700, exist_ok=True)
    saved, log = history/"切换前.md", root/"工作记录.md"
    old = read(path)
    if saved.exists() and path.exists() and not log.exists():
        # 已有同名归档时不能覆盖它，也不能把这一次的原件当作已迁过的首页。
        saved.rename(history/f"切换前-{hashlib.sha256(saved.read_bytes()).hexdigest()}.md")
    if not saved.exists():
        if path.exists(): path.rename(saved)
        else: replace_file(saved, "")
        old = ""
    if not old:
        original = read(saved)
        extra = []
        for part in re.split(r"(?m)^## ", original)[1:]:
            title, _, content = part.partition("\n")
            if title.strip() in ("待办", "残留", "未完成"): continue
            for entry in re.findall(r"(?ms)^- .*?(?=^- |\Z)", content):
                if re.match(r"- \d{4}-\d\d-\d\d ", entry): extra.append(entry)
                elif title.strip() == "今天": extra.append(f"- {japan(time.time())} 旧记录　{entry[2:]}")
        front = original.partition("\n\n")[0].splitlines()
        alarms = front[0].split(" ｜ ")[1:] if front else []
        wait = next((s for s in front if s.startswith("等明山的事") and
                     not re.match(r"等明山的事\s*(?:无|没有)[。；，]", s)), "等明山的事　没有")
        old = " ｜ ".join(["# 明山看板", *alarms]) + "\n" + wait + "\n"
        records = record_days(root, read(log), "\n".join(sorted(extra, reverse=True)))
        replace_file(path, old)
        return old, records
    return old, record_days(root, read(log))


def alarm_line(text, alerts, missing=None):
    # 派工从标题的「 ｜ 」取当前故障，登录程序在首个空行前找「等明山的事」。
    header, sep, body = text.partition("\n")
    title = " ｜ ".join([header.split(" ｜ ")[0], *alerts])
    if missing is None:
        prior = next((s for s in body.splitlines() if s.startswith("现在的故障　")), "")
        missing = [s for s in prior.removeprefix("现在的故障　").split("，") if s not in ("", "没有", "见首行")]
    faults = (["见首行"] if alerts else []) + list(missing)
    body = re.sub(r"(?m)^现在的故障　.*$", "现在的故障　" + ("，".join(faults) or "没有"), body)
    return title + sep + body


def alarm_name(text):
    if text.startswith("开考停了，"): return "开考停了"
    return re.sub(r"^(?:\d{4}-)?\d\d-\d\d \d\d:\d\d(?::\d\d)? ", "", text)


def ring(root, wake, key):
    # 看护每分钟重报，用最后一次实际唤醒算一小时，不能按日期或整点截断。
    path, now = root/".board-wake.json", time.time()
    try: last = {k: t for k, t in json.loads(path.read_bytes()).items() if now - t < 3600}
    except READ_ERRORS: last = {}
    if key not in last:
        wake.touch()
        replace_file(path, json.dumps(last | {key: now}, ensure_ascii=False))


def add(category, text, event_id, *, root=None, wake=None):
    root = Path(root or Path.cwd())
    dest = root / "明山看板.md"
    event_id = str(event_id)
    marker = f"<!-- {hashlib.sha256(event_id.encode()).hexdigest()} -->"
    with (root / ".board.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if screen_enabled(root):
            page, log = prepare(root)
            alerts = page.partition("\n")[0].split(" ｜ ")[1:]
            # 看护按标题认复发，唯独对答案要认报告名和未知行摘要，笔数相同也可能换了一笔。
            watch = event_id.startswith("watch ")
            replay = watch and " replay-" in event_id
            distinct = replay or event_id.startswith(("risk-", "invalid-"))
            if text in alerts and not distinct: return False
            if category == "进度" and not re.search("合入|已合|换版|成交|止损|停考|停这类|能送|进池|没看清|季末|卡住|解开|恢复", text):
                # 同一批可以既有已考结论，也有缺项未开的题。只看有数的结论，沿用事件号去重。
                if not (re.search(r"(?:每笔净|净额|净 ?t|成绩)[ ，为:=：+−-]*\d", text)
                        and re.search(r"判停|均停|[，。 ]停[，。 ]|通过开发检验|留作组合|样本不足", text)):
                    return False
            if not watch or text in alerts:
                if marker in log or any(marker in f.read_text() for f in (root/"明山看板归档").glob("*.md")):
                    return False
            if wake:
                # 异机同名的两起事故也要分别报，整包重放由上面的编号判重。
                ring(root, wake, marker if distinct else alarm_name(text))
            stamp = japan(time.time(), "%F %T")
            entry = f"- {stamp} JST　**{category}**　{text} {marker}\n\n{log}"
            # 看护下轮按首行重试，异机重放按记录标记重试。各自用来判重的那份最后落盘。
            if watch: replace_file(root/"工作记录.md", entry)
            if category != "进度" and text not in alerts:
                if event_id.startswith("risk-"):
                    same = [s for s in alerts if alarm_name(s) == alarm_name(text)]
                    alerts = [s for s in alerts if s not in same]
                    text = max([text, *(s for s in same if re.match(r"^\d{4}-", s))])
                replace_file(dest, alarm_line(page, [*alerts, text]))
            if not watch: replace_file(root/"工作记录.md", entry)
            return True
        old = dest.read_text() if dest.exists() else "# 明山看板\n\n"
        if marker in old or any(marker in f.read_text() for f in (root/"明山看板归档").glob("*.md")): return False
        stamp = time.strftime("%F %T %Z")
        if wake: wake.touch()
        if category != "进度" and text not in old.partition("\n")[0]:
            header, _, body = old.partition("\n")
            old = f"{header} ｜ {text}\n{body}"
        replace_file(dest, f"{old.rstrip()}\n\n- {stamp}　**{category}**　{text} {marker}\n")
        return True

def current(root, mine, texts):
    # 首行里 mine 认得的提醒，只留眼下真有的 texts：好了就去掉，同一天又坏了再挂回来。别人写的一段不动。
    with (root / ".board.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        panel = root / "明山看板.md"
        if screen_enabled(root): old, log = prepare(root)
        elif panel.exists(): old = panel.read_text()
        else: return
        parts = [s for s in old.partition("\n")[0].split(" ｜ ")[1:] if s in texts or not mine.fullmatch(s)]
        parts += [s for s in texts if s not in parts]
        if (new := alarm_line(old, parts)) != old:
            if screen_enabled(root): recovered(root, old, parts, log)
            replace_file(panel, new)


def recovered(root, old, active, log):
    cleared = [alarm_name(s) for s in old.partition("\n")[0].split(" ｜ ")[1:] if s not in active]
    if cleared:
        stamp = japan(time.time(), "%F %T")
        replace_file(root/"工作记录.md", f"- {stamp} JST　**解开**　{'、'.join(cleared)}\n\n{log}")


def ingest(folder, failed, *, root, wake):
    # 每分钟会收到整份历史。整批只扫一次旧标记，新事件仍进锁复核。
    seen, new = set(), screen_enabled(root)
    if new:
        for path in (root/"工作记录.md", *(root/"明山看板归档").glob("*.md")):
            seen.update(re.findall(r"<!-- ([0-9a-f]{64}) -->", read(path)))
    for file in (*folder.glob("*.json"), *failed):
        try:
            item = json.loads(failed[file] if file in failed else file.read_text())
            if file.stem != item["id"]:
                raise ValueError
            if item["kind"] == "hold": continue
            title = TITLES[item["kind"]]
            # 备份只证明事件发生过。只认这两句固定原因，其他回执仍显示通用标题。
            if item["kind"] == "unresolved":
                if item.get("reason") == "持仓超过最小数量，停发开仓许可":
                    title += "（曾因持仓超过最小数量停发开仓许可）"
                elif item.get("reason") == "持仓最小数量未核实，停发开仓许可":
                    title += "（曾因最小数量未核实停发开仓许可）"
            text = japan(item["ts"], "%F %T " if new else "%m-%d %H:%M ") + title
            key = "risk-" + file.stem
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            key, text = "invalid-" + file.stem, "全停提醒待核"
        if hashlib.sha256(key.encode()).hexdigest() not in seen:
            add("异常", text, key, root=root, wake=wake)

def entered(t):
    # 首次入场成交的毫秒时刻。没成交是 None，旧记录看不出来是 0。加仓和分批成交都还是这一笔。
    if not any(k in t for k in ("open_fill_timestamp", "nr_of_successful_entries", "orders")): return 0
    if t.get("open_fill_timestamp"): return t["open_fill_timestamp"]
    # 入场单成交了一部分、还挂着，原生两格都当没成交，其实已经有仓。未平的那份导出没有 ft_is_entry，看买卖方向。
    side = "sell" if t.get("is_short") else "buy"
    parts = [o.get("order_filled_timestamp") or o.get("order_timestamp") or 0 for o in t.get("orders") or () if o["ft_order_side"] == side and o["filled"]]
    return min(parts) if parts else (t.get("open_timestamp") or 0) if t.get("nr_of_successful_entries") else None

def kind(key):
    # 旧题号不含类名。停考看台账「开发」，别把旧代号当作另一类料。
    if key == "D-01": return ""
    found = re.fullmatch(r"(\D+)-\d\d", key)
    return found[1] if found else ""

def strategy_days(rows, end):
    # 按当季交易所实际退出日合计。上季不能替本季凑样本，演练和量成本不算策略。
    last = date.fromisoformat(end)
    start = str(last.replace(month=(last.month-1)//3*3+1, day=1))
    own = collections.Counter()
    for key, row in rows.items():
        day = row["退出JST"][:10]
        if start <= day <= end and not re.search("-(量成本|AllDown)-", key):
            own[day] += F(str(row["净额"] if "净额" in row else row["实付净额USDT"]))
    return own

def review_high(nav):
    # 两段复核可能重叠，取守护当拍参与判线的最高值。季末文件还要保留原来记下的流水位置。
    reviews = (nav[k] for k in ("recheck", "late_cut") if k in nav and "high" in nav[k])
    return max(reviews, key=lambda r: F(r["high"]), default={})


def drawdown(nav, state=None):
    # 与守护用同一条线。跨季复核完只去掉标记，不能拿下一季的高点改写本季回撤。
    review = review_high(nav)
    peak = F(nav["peak"])
    pending = "high" in review
    if pending:
        peak = max(peak, F(review["high"]))
        if state is not None:
            try:
                later = confirmed(state)
                offset = review["offset"]
                if (later["at"] > nav["at"] and "recheck" not in later and "late_cut" not in later and F(later["peak"]) >= peak
                        and len(later["ledger"]) >= offset and all(
                            r["ms"] >= (nav["at"]+1)*1000 or not F(r["amount"]) for r in later["ledger"][offset:])):
                    pending = False
            except (OSError, KeyError, TypeError, ValueError, ArithmeticError): pass
    return f"{float(1 - F(nav['value']) / peak):.4%}" + "（待核）" * pending


HANDOVER = "2027-01-02"  # 日本时间。旧户最后一笔在上季，带单户的原生交易号可从 1 重新开始。
ARCHIVE = Path("旧净值") / "20270102-原账户"


def active_rows(folder, rows):
    if not (folder/ARCHIVE).is_dir(): return rows
    return {k: r for k, r in rows.items() if r["退出JST"][:10] >= HANDOVER}


def post_account(folder, text, *args, **kwargs):
    """两户可以复用交易号。原户另验，带单户只把自己的行交给原核账程序。"""
    from ops.research.整圈 import post
    if not (folder/ARCHIVE).is_dir() or kwargs.get("through", HANDOVER) < HANDOVER:
        return post(text, *args, **kwargs)
    # 直接切原文，不能用 float 读出再写回，哪怕差一位也要由 post 核出。
    decoder = json.JSONDecoder(parse_float=Decimal)
    start = re.search('^  "真钱": *', text, re.M).end()
    rows, end = decoder.raw_decode(text, start)
    pos, live = start + 1, []
    for key, row in rows.items():
        left = re.compile(r"[\s,]*").match(text, pos).end()
        name, pos = decoder.raw_decode(text, left)
        if name != key: raise ValueError("台账编号对不上")
        _, pos = decoder.raw_decode(text, re.compile(r"\s*:\s*").match(text, pos).end())
        if row["退出JST"][:10] >= HANDOVER: live.append(text[left:pos])
    prefix = '{\n  "真钱": {' + ",".join(live)
    part = prefix + "}}"
    checked, note, alerts = post(part, *args, **kwargs)
    if checked == part: return text, note, alerts
    # 只接新增行。旧户记录及其他字段留在原位，保留原文件的空白和精度。
    active = decoder.decode(checked)["真钱"]
    if active_rows(folder, active) != active: raise ValueError("带单账户的成交早于换户日")
    insert = len(text[:end-1].rstrip())
    extra = checked[len(prefix):-2].rstrip()
    result = text[:insert] + ("," if rows and not live else "") + extra + text[insert:]
    if decoder.decode(result) != decoder.decode(text) | {"真钱": rows | active}:
        raise ValueError("会改到台账别处")
    return result, note, alerts


def retired(folder, text):
    from ops.research.整圈 import post
    archive = folder/ARCHIVE
    previous = json.loads((archive/"trades.json").read_bytes())
    if not previous or any(t["is_open"] for t in previous): raise ValueError("原账户成交未核平")
    def receipt(number):
        return json.loads((archive/"核对"/f"receipt-{number}.json").read_bytes())
    post(text, previous, receipt, require_all=True, through="2027-01-01")
    return previous


def today(root, data, state=STATE):
    # 首页「今天的数」。开仓、持仓看交易库。净收益只认已入账的实付净额，已平、还没入账的另外报，不混着加。
    japan = time.time() + 32400
    stamp = time.strftime("%F %H:%M", time.gmtime(japan))
    day, cash = stamp[:10], root / "策略库/真钱"
    paid = [(row["退出JST"][:10], F(str(row["净额"] if "净额" in row else row["实付净额USDT"]))) for row in data["真钱"].values()]
    now = [net for date, net in paid if date == day]
    current = active_rows(cash, data["真钱"])
    try:
        nav = json.loads((state / "halt-backup-v5/journal.ndjson").read_text())["state"]["nav"]
        drop = drawdown(nav)
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError): drop = "读不到"
    try:
        trades = json.loads((cash / "trades.json").read_text())
        deals = [(t["is_open"], at) for t in trades if (at := entered(t)) is not None]
        opened = sum(at > 0 and time.strftime("%F", time.gmtime(at / 1000 + 32400)) == day for _, at in deals)
        unsure, late = sum(not at for _, at in deals), sum(not is_open for is_open, _ in deals) - len(current)
        live = f"开仓成交 {opened} 笔，现持仓 {sum(is_open for is_open, _ in deals)} 笔" + (f"，另有 {unsure} 笔看不出入场时刻" if unsure else "") + "。平仓入账"
        if deals and unsure == len(deals): live = ""  # 旧记录一笔都没有入场时刻，数不出开仓，只报入账
        # 旧单没核平不能把今天报成待入账。只看未入账编号，按凭据末笔成交分日，不重算净额。
        midnight = (int(japan) // 86400 * 86400 - 32400) * 1000
        posted = {k.rsplit("-", 1)[-1] for k, row in current.items() if "净额" in row}
        def waiting(t):
            number = t.get("trade_id")
            if t["is_open"] or type(number) is not int or str(number) in posted: return False
            try:
                proof = json.loads((cash / "核对" / f"receipt-{number}.json").read_bytes())
                return proof["trade"]["trade_id"] == number and midnight <= proof["fills"][-1]["time"] < midnight + 86400000
            except (OSError, KeyError, IndexError, TypeError, ValueError): return False
        pending = late > 0 and not now and any(waiting(t) for t in trades)
        if pending and not live: live = "平仓入账"
    except (OSError, KeyError, TypeError, ValueError, OverflowError): live, late, pending = "开仓和持仓读不到。平仓入账", 0, False
    gain = "待入账" if pending else f" {float(sum(now)):.8g} USDT"
    total = f"累计 {len(paid)} 笔，净收益 {float(sum(net for _, net in paid)):.8g} USDT" if paid else "累计暂无入账"
    days = len(strategy_days(data["真钱"], day))
    goal = f"本季策略平仓 {days} 天，" + ("满 30 天才算 95% 下限。" if days < 30 else "每季末算一次 95% 下限。")
    recent = ""
    if paid and not now:
        last = max(date for date, _ in paid)
        amounts = [net for date, net in paid if date == last]
        recent = f"{last} 平仓已入账 {len(amounts)} 笔，净收益 {float(sum(amounts)):.8g} USDT。"
    passed = sum(1 for row in data["独验"].values() if len(row) > 2 and row[0] == day and row[2] is True)
    quota = "".join(json.loads(f.read_text())["话"] if f.suffix == ".json" else f.read_text() for f in (state / "online/额度-大将军.json", state / "online/额度-御史.txt") if f.exists())
    return (f"今天的数　{stamp} 真钱{live} {len(now)} 笔，净收益{gain}。{total}，离峰值回撤 {drop}。{goal}{recent}"
            + (f"另有 {late} 笔已平、待入账。" if late > 0 else "")
            + f"今天通过独立检验的候选 {passed} 个。" + quota + "\n")


def confirmed(state):
    peer = state/"halt-backup-v5"
    _, data, tip, _ = snapshot(peer/"journal.ndjson")
    if tip != (peer/".tip").read_text() or data["nav"]["sure"] is not True: raise ValueError
    return data["nav"]


def stamp(at):
    now = time.time()
    fmt = "%H:%M" if japan(at) == japan(now) else "%m-%d %H:%M"
    return "（" + japan(at, fmt) + ("，旧数" if now - at > 900 else "") + "）"


def source(path):
    # 文件可能被原子替换，采集时刻必须和读到的内容属于同一份。
    with path.open("rb") as f:
        return f.read(), os.fstat(f.fileno()).st_mtime


def amount(value):
    if value is None: return UNKNOWN
    whole, fraction = f"{float(value):+.8f}".split(".")
    return whole + "." + fraction.rstrip("0").ljust(2, "0") + " U"


def changes(state, nav, net):
    # 日界留最后一份核平权益。空仓且平仓全入账时另留一份，之后用权益变化计入持仓期间
    # 真扣的开仓费、资金费和减仓回款。两种基准都只用同一本账，剔除其后划转。
    path = state/"看板日界.json"
    at = nav["ms"]/1000
    midnight = int(at + 32400) // 86400 * 86400 - 32400
    try: records = json.loads(path.read_bytes())
    except READ_ERRORS: records = {}
    if not isinstance(records, dict): records = {}
    equity = F(nav["shares"]) * F(nav["value"])
    latest = dict(ms=nav["ms"], born=nav["born"], equity=str(equity))
    old = dict(records)
    # 换版可能跨过最后十五分钟。始终留下当日末次实测，恰好零点的样本也可作日界。
    # 按交易所时钟归日，不把午夜后第一份快照倒填到昨天。
    key = japan((nav["ms"] - 1) / 1000)
    records = {k: v for k, v in records.items() if k == "flat" or k >= japan(midnight-1)}
    if records.get(key, {}).get("ms", 0) < nav["ms"]: records[key] = latest
    if net is not None and nav.get("held") == {} and equity == F(nav["wallet"]):
        flat = latest | {"net": str(net)}
        if any(records.get("flat", {}).get(k) != flat[k] for k in ("born", "equity", "net")):
            records["flat"] = flat
    if records != old: replace_file(path, json.dumps(records))
    def since(base):
        if base["born"] != nav["born"] or base["ms"] > nav["ms"]: return None
        flow = sum(F(r["amount"]) for r in nav["ledger"] if base["ms"] < r["ms"] <= nav["ms"])
        return equity - F(base["equity"]) - flow
    gain = total = None
    reference = ""
    last = records.get(japan(midnight-1))
    if last and japan(at) == japan(time.time()) and midnight-86400 <= (start := last["ms"]/1000) <= midnight:
        if start >= midnight-900: gain = since(last)
        elif (delta := since(last)) is not None:
            reference = f"（自昨 {japan(start, '%H:%M')} 起 {amount(delta)}）"
    if net is not None and (flat := records.get("flat")) and (delta := since(flat)) is not None:
        total = F(flat["net"]) + delta
    return gain, total, reference


def account(root, state, alerts):
    peer = state/"halt-backup-v5"
    try: nav = confirmed(state)
    except READ_ERRORS: nav = {}
    # 事件可能先于锁和新净值到达。只用比事件新的成功回执撤提醒，旧快照不能证明恢复。
    try: verified = json.loads((root/"策略库/真钱/risk/deploy.json").read_bytes())["verified"]
    except READ_ERRORS: verified = None
    when = nav.get("at")
    locks = []
    for kind, recovered in (("deploy", verified), ("halt", when), ("continuity", when)):
        name = TITLES[kind]
        active = kind != "deploy" and ((peer/kind).exists() or kind == "halt" and nav.get("locked"))
        prior = [s for s in alerts if alarm_name(s) == name]
        if active and not prior: alerts.append(name)
        if not active and type(recovered) in (int, float) and 0 < recovered <= time.time():
            cutoff = japan(recovered, "%F %T")
            for s in prior:
                if re.match(r"^\d\d-", s):
                    # 旧板只写月日和分钟，按日本时间最近一次该分钟还原年份。同分钟不能断定已恢复。
                    now = japan(time.time(), "%F %H:%M")
                    year = int(now[:4]) - (s[:11] > now[5:])
                    if f"{year}-{s[:11]}" < cutoff[:16]: alerts.remove(s)
                elif s == name or re.match(r"^\d{4}-", s) and s[:19] < cutoff:
                    alerts.remove(s)
        if kind != "deploy" and any(alarm_name(s) == name for s in alerts): locks.append(name)
    try:
        value = F(nav["value"])
        peak = max(F(nav["peak"]), F(review_high(nav).get("high", 0)))
        equity = value * F(nav["shares"])
        at = stamp(nav["ms"]/1000)
        drop = f"{float(1 - value/peak):.2%}" + "（待核）" * bool(review_high(nav))
        # 回撤按峰值算，距离触发线则以现在的单位净值作分母。
        if TITLES["halt"] in locks: limit = "已全停"
        elif 5*value <= 4*peak: limit = "已到全停线，等确认"
        else: limit = f"再跌 {float(1 - 4*peak/(5*value)):.2%} 会全停"
        money = f"{float(equity):.2f} U，离最高点跌 {drop}，{limit}{at}"
    except READ_ERRORS: return UNKNOWN, {}, "", locks
    return money, nav, at, locks


def position(symbol, qty, trade):
    def price(key):
        try:
            value = F(str(trade[key]))
            if value > 0: return value
        except READ_ERRORS: pass
    def show(value):
        return f"{float(value):.10g}" if value else UNKNOWN
    side = "多" if qty > 0 else "空"
    pair = symbol.removesuffix("USDT")
    entry, now, stop = map(price, ("open_rate", "current_rate", "stop_loss_abs"))
    prices = f"进价 {show(entry)}，现价 {show(now)}，止损 {show(stop)}"
    change = amount((now - entry) * qty) if now and entry else UNKNOWN
    return f"{pair} {side} {float(abs(qty)):.10g}，{prices}，{change}"


def inventory(root, held, nav_stamp):
    from ops.risk.halt import symbol
    try:
        raw, ts = source(root/"策略库/真钱/trades.json")
        rows = json.loads(raw)
        if not isinstance(rows, list) or any(type(t["is_open"]) is not bool for t in rows): raise ValueError
        filled = [(t, when) for t in rows if (when := entered(t)) is not None]
        live = {symbol(t): t for t, _ in filled if t["is_open"]}
        quantities = {s: F(str(t["amount"])) * (-1 if t["is_short"] else 1) for s, t in live.items()}
        opened = sum(when and japan(when/1000) == japan(time.time()) for _, when in filled)
        unsure = any(not when for _, when in filled)
        count = ("至少 " if unsure else "") + f"{opened} 笔" if opened or not unsure else UNKNOWN
        trades = f"今天开仓成交 {count}{stamp(ts)}"
        closed = [t for t, _ in filled if not t["is_open"]]
        rates = stamp(ts)
    except READ_ERRORS:
        live, quantities, trades, closed, rates = {}, {}, "今天开仓成交读不到", None, ""
    try:
        actual = {s: F(q) for s, q in held.items()} if held is not None else quantities
        rows = [position(s, q, live.get(s) if quantities.get(s) == q else None)
                for s, q in actual.items() if q and re.fullmatch(r"[A-Z0-9]+USDT", s)]
        if not rows: rows.append("没有" if held == {} and not live else UNKNOWN)
        if actual != quantities and closed is not None:
            rows.append("持仓和成交导出对不上")
            closed = None
        text = "。".join(rows)
        if held is not None: text += "，仓位" + nav_stamp
        if rates and live: text += "，交易库报价和止损" + rates
    except READ_ERRORS: text = UNKNOWN
    return text, trades, closed


def earnings(root, state, raw, ts, nav, at, closed):
    from ops.research.整圈 import covered
    book, posted, former = {}, None, ""
    folder = root/"策略库/真钱"
    switched = (folder/ARCHIVE).is_dir()
    try:
        book = json.loads(raw, parse_float=Decimal)
        paid = active_rows(folder, book["真钱"])
        if switched:
            old = retired(folder, raw.decode())
            prior = [r for k, r in book["真钱"].items() if k not in paid]
            if len(old) != len(prior): raise ValueError
            previous = sum(F(str(r.get("净额", r.get("实付净额USDT")))) for r in prior)
            former = f"。原账户 {len(old)} 笔 {amount(previous)}"
        net = sum(F(str(r["净额"] if "净额" in r else r["实付净额USDT"])) for r in paid.values())
        late = closed is not None and len(closed) > len(paid)
        realized = ("待入账" if late and not paid else amount(net)) + stamp(ts)
        if switched and not paid and closed == []: realized = "0 笔" + at
        if late and paid: realized += "，另有已平仓待入账"
    except READ_ERRORS: realized = UNKNOWN
    else:
        # 合批前可以在内存里核平。用入账程序逐笔校验本机实付，不取交易库估值，不改台账。
        if (late or switched and closed) and nav:
            def receipt(number):
                proof = json.loads((root/"策略库/真钱/核对"/f"receipt-{number}.json").read_bytes())
                if proof["fills"][-1]["time"] > nav["ms"]: raise ValueError
                return proof
            try:
                checked, _, _ = post_account(folder, raw.decode(), closed, receipt, require_all=True)
                rows = active_rows(folder, json.loads(checked, parse_float=Decimal)["真钱"])
                posted = sum(F(str(r.get("净额", r.get("实付净额USDT")))) for r in rows.values())
                if late: realized = amount(net) + stamp(ts) + f"，另有 {len(rows)-len(paid)} 笔已核待入账 {amount(posted-net)}"
            except READ_ERRORS: pass
        # 不能只比笔数。新账按编号核，旧账沿用核账程序的策略、合约和成交时间匹配。
        if closed is not None and len(closed) == len(paid) and not (switched and closed):
            ids = {k.rsplit("-", 1)[-1] for k, row in paid.items() if "净额" in row}
            legacy = {k: row for k, row in paid.items() if "净额" not in row}
            try:
                others = [t for t in closed if str(t["trade_id"]) not in ids]
                if len({t["trade_id"] for t in closed}) == len(paid) and covered(legacy, others): posted = net
            except READ_ERRORS: pass
    try: floating = F(nav["value"]) * F(nav["shares"]) - F(nav["wallet"])
    except READ_ERRORS: floating = None
    reference = ""
    try:
        gain, total, reference = changes(state, nav, posted)
        # 首日没有带单户的昨收。只用同日建账前已核的入金，扣掉建账后的划转，和空仓实付再对一次。
        if (switched and gain is None and total is not None and not nav["held"] and
                japan(time.time()) == japan(nav["ms"]/1000) == japan(nav["born"]/1000) == HANDOVER):
            before = sum(F(r["amount"]) for r in nav["ledger"] if r["ms"] < nav["born"])
            after = sum(F(r["amount"]) for r in nav["ledger"] if nav["born"] <= r["ms"] <= nav["ms"])
            if before == 3000 and F(nav["wallet"]) - before - after == total:
                gain, reference = total, "（自带单账户启用）"
    except READ_ERRORS: gain = total = None
    summed = amount(total)
    if total is None and posted is not None and floating is not None and nav.get("held"):
        summed = amount(posted + floating) + "（只含已核平仓和浮动，持仓费用待核）"
    elif total is not None and floating is not None and (paid_open := total - posted - floating):
        summed += "（含持仓已结 " + amount(paid_open) + "）"
    try:
        passed = sum(len(row) > 2 and row[0] == japan(time.time()) and row[2] is True for row in book["独验"].values())
        trials = f"今天通过独立检验 {passed} 个{stamp(ts)}"
    except READ_ERRORS: trials = "今天通过独立检验的数读不到"
    if former: former += "，两户合计 " + amount(None if total is None else previous + total)
    label = "带单总共" if switched else "总共"
    return f"今天 {amount(gain)}{at}{reference}。{label} {summed}{at}，平掉的 {realized}，手上的 {amount(floating)}{at}{former}", trials


YUSHI_WAIT = "御史额度用尽，停派至少半小时，等平台重置后先读余额。"


def yushi_wait(online, usage):
    # 平台拒绝和余额报零都要等。普通请求失败只退避，不是平台规定的停派。
    mark = online/"停派-御史"
    if not mark.exists(): return 0
    pause = json.loads(mark.read_text())
    until = pause["until"]
    if pause["refused"] is False and pause.get("reported") == until and "停派，到时复读" in usage:
        return until
    if pause["refused"] is True and pause.get("reported") == 0 and usage == YUSHI_WAIT:
        return until
    return 0


def quotas(state):
    online = state/"online"
    def one(who, name):
        try:
            raw, ts = source(online/name)
            if who == "军师":
                info = json.loads(raw)
                if info.get("login"): used = "登录失效"
                elif info.get("resetsAt", 0) < time.time(): used = UNKNOWN
                elif info.get("status") == "rejected": used = "额度用尽"
                elif 0 <= info["utilization"] <= 1: used = f"五小时用了 {info['utilization']:.0%}"
                else: used = UNKNOWN
            else:
                # 只取程序模板里的额度数字，不把日志、报错或在途任务内容带到首页。
                line = json.loads(raw)["话"] if who == "大将军" else raw.decode()
                if who == "御史" and (until := yushi_wait(online, line)) > time.time():
                    return "御史 等到 " + japan(until, "%m-%d %H:%M") + " 复读额度"
                used = "，".join(re.findall(r"(?:一周|五小时)(?:用了|剩) \d{1,3}%", line)) or UNKNOWN
            return who + " " + used + stamp(ts)
        except READ_ERRORS: return who + " " + UNKNOWN
    return "　".join([one("大将军", "额度-大将军.json"), one("军师", "额度.json"), one("御史", "额度-御史.txt")])


def reviews(online):
    try:
        raw, at = source(online/"待审.json")
        pending = json.loads(raw)
        if not pending: return ""
        if time.time() - at >= 300: return "待审名单待核"
    except FileNotFoundError: return ""
    except READ_ERRORS: return "待审名单待核"
    try:
        raw, seen = source(online/"审者.json")
        routes = json.loads(raw) if time.time() - seen < 300 else {}
    except READ_ERRORS: routes = {}
    parts = []
    try:
        for number, head in pending:
            if not re.fullmatch(r"[0-9]+", number): return "待审名单待核"
            record = routes.get(number)
            who = "待核"
            if isinstance(record,list) and len(record) == 2 and record[0] == head:
                who = "没人审" if record[1] is None else NAMES.get(record[1],"待核")
            parts.append(f"#{number} {who}")
    except READ_ERRORS: return "待审名单待核"
    if any(s.endswith("没人审") for s in parts):
        now = time.time()
        times = {}
        for file, name in (("停派-御史","御史"),("额度.json","军师"),("额度-codex.json","大将军"),("额度-大将军.json","大将军")):
            try:
                info = json.loads((online/file).read_bytes())
                for item in (info,info.get("week",{})):
                    if name == "御史": until = item.get("until",0)
                    elif item.get("status") == "rejected" or item.get("utilization",0) >= 1 or item.get("used",0) >= 1:
                        until = item["resetsAt"]
                    else: continue
                    if until > now and until > times.get(name,0):
                        times[name] = until
            except READ_ERRORS: continue
        schedule = []
        for name, at in times.items():
            try: schedule.append(name+" "+japan(at,"%m-%d %H:%M")+" 再看")
            except READ_ERRORS: pass
        parts.extend(schedule or [japan(now+60,"%H:%M")+" 再看派工"])
    return "，".join(parts)


def active_jobs(online):
    # 用派工一样的在办锁；领写回执和旧看板都不能证明仍在写。审查单只有两格。
    jobs = {}
    for note in (online/"在办").glob("*.json"):
        try:
            with note.open() as f:
                try: fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    note_data = json.load(f)
                    job = tuple(note_data["任务"])
                    if len(job) != 4 or not all(isinstance(v, str) for v in job): continue
                    jobs[job] = ("桌面" if "桌面" in job[0] else "后台", NAMES.get(note_data.get("会话类型")))
        except READ_ERRORS: pass
    return jobs


def research_progress(library, jobs=()):
    messages = []
    if any(job[0] == "找证据" and job[2].startswith("策略库/新料/续料-") for job in jobs):
        messages.append("正在取证")
    else:
        now, latest = time.time(), 0
        for item in (library/"新料").glob("续料-*/*"):
            if item.suffix not in (".md", ".json"): continue
            try: info = item.stat()
            except OSError: continue
            if info.st_size and now-7200 <= info.st_mtime <= now: latest = max(latest, info.st_mtime)
        if latest: messages.append("最近取证 " + japan(latest, "%H:%M"))
    if (library.parent/"ops/research/跑满.py").is_file():
        # 和 launchd/screen.sh 一样，只查检验进程，常驻的外层脚本不算。
        pattern = r"^(.*/)?[Pp]ython[0-9.]* (-[^ ]+ )*([^ ]*/跑满\.py [^ ]*策略库/screen[^ ]* 考 |[^ ]*策略库/[^ ]*/考\.py( |$))"
        try:
            if subprocess.run(["pgrep", "-f", pattern], stdout=subprocess.DEVNULL, timeout=2).returncode == 0:
                messages.append("开发检验运行中")
        except (OSError, subprocess.TimeoutExpired): pass
    return "，".join(messages)


def exam_queue(root):
    try:
        from ops.research.开考 import status
    except ModuleNotFoundError as e:
        if e.name != "ops.research.开考": raise
        return {}  # 旧版只有本机回执，还没有排队目录。
    return status(root)


def exam_times(library, now):
    # 月报、补台账、取证和预核不续时。旧台账只记日期时，不能把文件最后修改时间当出成绩时间。
    first, dates, starts, trials = {}, {}, [], {}
    def scores(rows, written=None):
        for name, r in rows.items():
            if not isinstance(r, dict) or r.get("开考", True) is not True: continue
            if r.get("结论") == "样本不足" and isinstance(r.get("开发测算"), dict):
                m = r["开发测算"]
                r = r | {k: m.get(k) for k in ("笔数", "净t", "成绩")} | {"每笔净基点": m.get("每笔净基点", m.get("净基点"))}
            score = r.get("成绩")
            if not ((type(score) in (float, int) and isfinite(score)) or
                    (isinstance(score, str) and re.search(r"[0-9]", score))): continue
            measured = (r.get("结论") == "样本不足" and r.get("开考") is True
                        and type(r.get("笔数")) is int and r["笔数"] > 0
                        and all(type(r.get(k)) in (int, float) and isfinite(r[k]) for k in ("成绩", "净t", "每笔净基点")))
            if not measured and r.get("结论") not in ("停", "能送", "通过", "进池", "留作组合"): continue
            try:
                if "出成绩时间" in r:
                    when = datetime.fromisoformat(r["出成绩时间"])
                    if when.tzinfo is None: continue
                    at = when.timestamp()
                elif written is not None:
                    if r.get("日期", japan(written)) != japan(written): continue
                    at = written
                else:
                    day = date.fromisoformat(r["日期"])
                    if day.isoformat() <= japan(now):
                        dates[name] = day
                        if r.get("开考") is True and r.get("笔数") and "每笔净基点" in r and "净t" in r:
                            trials[day.isoformat(), r["笔数"], r["每笔净基点"], r["净t"], r["结论"]] = name
                    continue
                if 0 < at <= now: first[name] = min(first.get(name, at), at)
            except READ_ERRORS: continue
    try: scores(json.loads((library.parent/"ops/research/登记.json").read_bytes())["开发"])
    except READ_ERRORS: pass
    # 旧台账只有日，按同一天、笔数、逐笔均值和净 t 找到原开发结果，读其落盘时刻。
    if trials:
        for f in (library/"验收").glob("*/开发结果.json"):
            try:
                raw, at = source(f)
                result = json.loads(raw)
                sample = result["主样本"]
                key = japan(at), sample["笔数"], sample["每笔净基点"], sample["净t"], result["结论"]
                if key in trials and at <= now:
                    name = trials[key]
                    first[name] = min(first.get(name, at), at)
            except READ_ERRORS: pass
    for f in (library/"开考").glob("*/成绩.json"):
        try: scores(json.loads(f.read_bytes()))
        except READ_ERRORS: pass
    # 只读正式开发目录。旧回执只记日，Mac 取首次落盘时间，避免补账触碰文件续时。
    for pattern in ("screen*/每边*/考过.txt", "screen*/*/每边*/考过.txt", "新料/续料-*/开发/*/每边*/考过.txt"):
        for f in library.glob(pattern):
            try:
                with f.open() as receipt:
                    stat = os.fstat(receipt.fileno())
                    at = min(stat.st_mtime, getattr(stat, "st_birthtime", stat.st_mtime))
                    if 0 < at <= now: starts.append(at)
                    scores(json.loads("{" + receipt.read().strip().removesuffix(",") + "}"), at)
            except READ_ERRORS: pass
    # 两类旧开发回执只认摘要和启动时间都对得上的第一次。
    for score in (*library.glob("*/开发得分.json"), *library.glob("*/*/开发得分.json")):
        try:
            result = json.loads(score.read_bytes())
            if result["类别"] != "开发，不占独立检验、不晋级" or not isinstance(result["逐笔"], list) or not result["逐笔"]: continue
            if result["统计"]["计分四线"] not in ("通过", "停", "未判定"): continue
            digest, raw = result["输入摘要"], score.with_name("开发输入.json").read_bytes()
            if digest != hashlib.sha256(raw).hexdigest() or not json.loads(raw): continue
            start = score.with_name("已启动").read_text().strip()
            if "日本时间" in result:
                stamp = result["日本时间"]
                if start != f"{stamp} {digest}": continue
            else:
                stamp = result["时间"]
                if json.loads(start) != {"时间": stamp, "输入摘要": digest}: continue
            moment = datetime.fromisoformat(stamp)
            if moment.tzinfo and (at := moment.timestamp()) <= now: first[digest] = min(first.get(digest, at), at)
        except READ_ERRORS:
            continue  # 尚未写全的回执不续时，也不能盖过其他题
    last = max(first.values(), default=None)
    day = max((dates[k] for k in dates.keys() - first.keys()), default=None)
    if day and (not last or day.isoformat() > japan(last)):
        end = datetime.combine(day+timedelta(days=1), datetime.min.time(), timezone(timedelta(hours=9)))
        return end.timestamp(), day.strftime("%m-%d") + "（未记时分）"
    return last or min(starts, default=None), japan(last, "%m-%d %H:%M") if last else "暂无"


def research_roles(library, jobs, running):
    labels, owners = [], {}
    for job, (_, who) in (jobs or {}).items():
        if job[0] != "出题并开考": continue
        match = re.fullmatch(r"策略库/新料/(续料-\d+)/、策略库/开考/\1/", job[2])
        if not who or not match: continue
        batch = match[1]
        if who != "御史":
            linked = False
            for path in (library/"开考").glob(batch+"*/登记.json"):
                if not re.fullmatch(batch+r"(-\d+)?", path.parent.name): continue
                try: names = json.loads(path.read_bytes())["题目"].keys()
                except READ_ERRORS: continue
                linked = True
                for name in names & set(running): owners[name] = who
            if linked: continue
        try:
            idea = json.loads((library/"新料"/batch/"题意.json").read_bytes())["题意"]
            short = re.split(r"[。？！？，、,：\n]",idea)[0].strip()
            if re.fullmatch(r"[一-鿿A-Za-z0-9 ]{1,24}",short): batch = short
        except READ_ERRORS: pass
        labels.append(who+"正在找 "+batch)
    labels.extend(owners.get(k,"开考程序")+"正在考 "+k for k in running)
    if not running: labels.append("正在考 无")
    return "，".join(labels)


def exams(library, jobs):
    now = time.time()
    try: info = exam_queue(library.parent)
    except READ_ERRORS: info = {"未开考": {"队列": "队列读不到"}}
    running, count = info.get("在考", []), len(info.get("排队", []))
    reserve = len(info.get("备用", []))
    activity = research_progress(library, jobs)
    since, latest = exam_times(library, now)
    if latest == "暂无" and info.get("最早"): since = min(since or now, info["最早"])
    text = research_roles(library, jobs, running) + f"，最近成绩 {latest}，排队 {count} 道"
    if reserve: text += f"，备用 {reserve} 道"
    if activity: text += "，" + activity
    alarms = []
    if since and now - since > 21600:
        if running or "开发检验运行中" in activity: why = "仍在计算，尚未出成绩"
        elif count: why = "有题排队，未见在考进程"
        elif reserve: why = "备用未启动"
        elif info.get("未开考"): why = next(iter(info["未开考"].values()))
        elif "取证" in activity: why = "只有取证，暂无排队题"
        else: why = "暂无排队题，也未见在考进程"
        alarms.append("开考停了，超过6小时没有新成绩，" + why)
    return text, alarms


def writing(online, library):
    jobs = active_jobs(online)
    counts = collections.Counter(place for place, _ in jobs.values())
    parts = [f"{place} {counts[place]} 路" for place in ("桌面", "后台") if counts[place]]
    progress, _ = exams(library, jobs)
    return progress + f"。正在写 {len(jobs)} 路" + (f"（{'；'.join(parts)}）" if parts else "")


def lower95(x):
    mean = statistics.mean(x)
    margin2 = F("1.96")**2 * statistics.variance(x, mean) / len(x)
    # 能开尽就保留精确分数，避免开方舍入改变四位有效数字的中点取舍。
    margin = F(isqrt(margin2.numerator), isqrt(margin2.denominator))
    if margin**2 == margin2:
        return mean - margin
    # 均值为正时用精确的平方差判号，避免相近两数相减把零报成达标。
    margin = F((Decimal(margin2.numerator) / margin2.denominator).sqrt())
    return (mean**2 - margin2) / (mean + margin) if mean > 0 else mean - margin


def quarter(root, state, raw, now):
    from ops.risk.halt import symbol
    folder = root/"策略库/真钱"
    day = date(now.tm_year, now.tm_mon, now.tm_mday)
    paid = json.loads(raw, parse_float=Decimal)["真钱"]
    # 第一笔可能跨季后才平。用同一份成交快照确定起季和边界，不能从第一笔退出日才开始。
    dates = [(r.get("入场JST") or r["退出JST"])[:10] for r in paid.values()]
    try:
        with (folder/"trades.json").open("rb") as f:
            stamp = os.fstat(f.fileno()).st_mtime
            exported = [t for t in json.load(f) if entered(t) is not None]
    except READ_ERRORS:
        # 尚无到期的账时，成交快照故障照常由日常看板报，不另报季末。
        if not dates or min(dates) >= str(day.replace(month=(day.month-1)//3*3+1, day=1)): return ""
        raise
    previous = retired(folder, raw.decode()) if (folder/ARCHIVE).is_dir() else []
    dates.extend(japan(ms/1000) for t in exported if (ms := entered(t) or t.get("open_timestamp")))
    if not dates: return ""
    start = date.fromisoformat(min(dates))
    latest = ""
    quarters = range(start.year*4 + (start.month-1)//3 + 1, day.year*4 + (day.month-1)//3 + 1)
    if quarters and subprocess.check_output(["git", "show", "origin/main:ops/research/登记.json"], cwd=root, timeout=10) != raw:
        raise ValueError
    for q in quarters:
        first = date(q//4, q%4*3+1, 1)
        end = first - timedelta(days=1)
        old = bool(previous and str(end) < HANDOVER)
        account_dir = folder/ARCHIVE if old else folder
        history = previous if old else exported
        rows = {k: r for k, r in paid.items() if r["退出JST"][:10] < str(first)}
        cutoff = (first - date(1970, 1, 1)).days * 86400 - 32400
        if stamp < cutoff+60: return f"{end} 季末待核，等成交导出。"
        def prior(t):
            return min(t["open_timestamp"], entered(t) or t["open_timestamp"]) < cutoff*1000
        carried = [t for t in history if t["is_open"] and prior(t)]
        days = strategy_days(rows, str(end))
        if carried and days:
            nav = confirmed(state)
            if nav["ms"] < cutoff*1000 or any(F(nav["held"][symbol(t)]) != F(str(t["amount"])) * (-1 if t["is_short"] else 1) for t in carried):
                raise ValueError
        # 跨季持仓平掉后，退出日按实际成交核定。不能凭原生平仓时刻直接归入次季。
        # 原生时刻也可能比实际成交晚。已入账的跨界单以交易所首笔成交归属为准。
        across = sorted(k for k, r in paid.items() if r.get("入场JST") and
                        r["入场JST"][:10] < str(first) <= r["退出JST"][:10])
        prior_ids = {k.rsplit("-", 1)[-1] for k in across}
        trades = [t for t in history if not t["is_open"] and
                  (prior(t) or str(t["trade_id"]) in prior_ids or t["close_timestamp"] < (cutoff+60)*1000)]
        try:
            risk = account_dir/"risk" if old else state/"halt-backup-v5"
            close = json.loads((risk/f"季末-{end}.json").read_bytes())
            at = time.gmtime(close["at"]+32400)
            if time.strftime("%F", at) != str(end): raise ValueError
            drop = f"{time.strftime('%T', at)} JST 离峰值回撤 {drawdown(close, None if old else state)}。"
        except (OSError, KeyError, TypeError, ValueError, ArithmeticError):
            drop = "季末回撤未取到，回撤待核。"
        # 只复用同一份已核的账、成交和实付凭据。归档文字可能精简，不作为核算依据。
        proofs = {t["trade_id"]: json.loads((account_dir/"核对"/f"receipt-{t['trade_id']}.json").read_bytes()) for t in trades}
        # 在仓不进已平账，但必须进摘要。以前的报告只核对了数量，不能用来判跨季盈亏。
        active = [(t["trade_id"], entered(t), t.get("enter_tag") or t.get("strategy")) for t in carried]
        # 同日两笔尾差可能相抵。摘要保留逐笔十进制净额，旧版核过的账也要按流水重核。
        def digest(loss):
            inputs = [str(end), rows, trades, proofs, active, across, loss, {k: str(r.get("净额", r.get("实付净额USDT"))) for k, r in rows.items()}]
            return hashlib.sha256(json.dumps(inputs, sort_keys=True, default=float).encode()).hexdigest()
        source = digest(drop)
        report = folder/f"G1-{end}.json"
        try:
            last = json.loads(report.read_bytes())
            text = last["结果"]
            # 换户后若旧季末快照已移出，仅在旧文、成交、台账和所有凭据的原摘要仍相符时复用。
            check = source
            if old and "未取到" in drop and (m := re.search(r"\d\d:\d\d:\d\d JST 离峰值回撤 [^。]+。", text)):
                check = digest(m[0])
            if last["摘要"] == hashlib.sha256((check+text).encode()).hexdigest():
                latest = text
                continue
        except (OSError, KeyError, TypeError, ValueError): last = {}
        post_account(folder, raw.decode(), trades, proofs.__getitem__, require_all=True, through=str(end))
        # 次季平仓也要按交易所首末成交重查两道季界。只有全账户净值，无法拆出每笔跨季浮动和费用。
        begin = date((q-1)//4, (q-1)%4*3+1, 1)
        edges = ((cutoff - (first-begin).days * 86400)*1000, cutoff*1000)
        excluded = ("量成本", "AllDown")
        carry = any(tag not in excluded for _, _, tag in active)
        carry |= any(not re.search("-(量成本|AllDown)-", k) for k in across)
        for t in trades:
            if (t["enter_tag"] or t["strategy"]) in excluded: continue
            fills = proofs[t["trade_id"]]["fills"]
            carry |= any(fills[0]["time"] < edge <= fills[-1]["time"] for edge in edges)
        x = list(days.values())
        text = f"{end} 季末核算，当季策略平仓 {len(x)} 天，"
        if x or not carry:
            text += ("已平" if carry else "") + f"净收益 {float(sum(x)):+.8f} USDT，"
        if len(x) < 30:
            text += "不足 30 天，"
        else:
            lower = lower95(x)
            text += ("仅平仓日 " if carry else "") + f"95% 下限每天 {lower:.4g} USDT，"
        if carry: text += "跨季持仓损益待核，未判定。"
        elif len(x) < 30: text += "未判定。"
        else: text += "达标。" if lower > 0 else "未达标。"
        latest = text + drop + "同季按最新账为准。"
        event = last.get("事件", "")
        if latest != last.get("结果"):
            event = hashlib.sha256((event+latest).encode()).hexdigest()
            note = latest.replace("季末核算", "季末复核") if last and carry != last.get("跨季", False) else latest
            add("进度", note, f"G1-{end}-{event}", root=root)
        replace_file(report, json.dumps({"结果": latest, "事件": event, "跨季": carry, "摘要": hashlib.sha256((source+latest).encode()).hexdigest()}, ensure_ascii=False))
    return latest.replace("季末核算", "季末")

def dashboard(root, state, raw, ts, result):
    path = root/"明山看板.md"
    busy = writing(state/"online", root/"策略库")
    quota = quotas(state)
    audit = reviews(state/"online")
    with (root/".board.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old, log = prepare(root)
        alerts = old.partition("\n")[0].split(" ｜ ")[1:]
        money, nav, at, locks = account(root, state, alerts)
        positions, trades, closed = inventory(root, nav.get("held"), at)
        profit, trials = earnings(root, state, raw, ts, {} if TITLES["continuity"] in locks else nav, at, closed)
        missing = []
        if money == UNKNOWN: missing.append("净值读不到")
        if UNKNOWN in positions or closed is None: missing.append("持仓或成交待核")
        prior = next((s for s in old.splitlines() if s.startswith("等明山的事")), "")
        tasks = [s for s in prior.removeprefix("等明山的事").strip().split(" ｜ ")
                 if s not in ("", "没有", "无") and not s.endswith("由明山决定是否解除")]
        if locks: tasks.append("核对" + "、".join(locks) + "，由明山决定是否解除")
        wait = "等明山的事　" + (" ｜ ".join(tasks) or "没有")
        progress = f"{trades}，{trials}。{busy}"
        if alerts: todo = "先核对首行故障，恢复后复查"
        elif missing: todo = "核对净值和交易库备份"
        elif "待入账" in profit: todo = "核对平仓凭据，按日入账"
        else: todo = "核对持仓和止损，等下一笔成交"
        lines = ["# 明山看板　" + japan(time.time(), "%m-%d %H:%M"), "账户里的钱　" + money,
                 "赚亏　" + profit, "手上的仓　" + positions, "现在的故障　没有",
                 "走到哪　" + progress, "下一步　" + todo, wait, "额度　" + quota]
        if audit: lines.append("审查　"+audit)
        if result: lines.append(result)
        text = alarm_line("\n".join(lines) + "\n", alerts, missing)
        if text != old:
            recovered(root, old, alerts, log)
            replace_file(path, text)


def daily(root, state=STATE):
    path, book = root/"明山看板.md", root/"ops/research/登记.json"
    new = screen_enabled(root)
    if not new and (not path.exists() or not book.exists()): return
    try: raw, ts = source(book)
    except OSError: raw, ts = b"", None
    now = time.gmtime(time.time()+32400)
    alarm = "季末待核，核对跨季持仓并运行 book"
    try:
        result = quarter(root, state, raw, now)
    except (*READ_ERRORS, subprocess.SubprocessError):
        result = ""
        if alarm not in read(path).partition("\n")[0]:
            add("异常", alarm, f"G1-待核-{time.time_ns()}", root=root, wake=state/"wake")
    else:
        if alarm in read(path).partition("\n")[0]: current(root, re.compile(alarm), [])
    if new: return dashboard(root, state, raw, ts, result)
    numbers = today(root, json.loads(raw), state)
    if result: numbers = numbers.rstrip() + result + "\n"
    with (root / ".board.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = path.read_text()
        lines = old.splitlines(True) or ["# 明山看板\n"]
        lines[-1] = lines[-1].rstrip("\n") + "\n"
        # 首页是标题下面到第一个空行。标题那行挂着异常，不动它。「今天的数」只留一行，放在「等明山的事」前面。
        end = next((n for n, v in enumerate(lines) if n and (v == "\n" or v.startswith("## "))), len(lines))
        page = [v for v in lines[1:end] if not v.startswith(("今天的数", "今日不同题"))]
        at = next((n for n, v in enumerate(page) if v.startswith("等明山的事")), len(page))
        lines[1:end] = [*page[:at], numbers, *page[at:]]
        if (text := "".join(lines)) != old: replace_file(path, text)


def fetch_receipt(state, number):
    # 只把本机核账脚本和整数交易编号送去丞相。交易所密钥留在守护容器，错误响应不抄进日志。
    if type(number) is not int or number <= 0:
        raise ValueError('交易编号无效')
    reader = Path(__file__).with_name('research')/'流水.py'
    result = subprocess.run(['/usr/bin/ssh', '-F', str(state/'private/ssh/config'), '-oBatchMode=yes',
                             '-oStrictHostKeyChecking=yes', '-oClearAllForwardings=yes', '-oForwardAgent=no',
                             'chengxiang', f'sudo -n docker exec -i mingshan-guard-1 python -B - {number}'],
                            input=reader.read_bytes(), capture_output=True, timeout=40)
    if result.returncode:
        raise ValueError(f'交易 {number} 未取得完整流水，稍后重跑 book')
    return json.loads(result.stdout)


def book(state=STATE, stuck=None):
    from ops.research.整圈 import settle
    root = Path(json.loads((state/'host.json').read_text())['root'])
    folder, tree, ledger = root/'策略库/真钱', state.resolve()/'book', 'ops/research/登记.json'
    day = time.strftime('%F', time.gmtime(time.time() + 32400))
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=root, timeout=60).decode()
    trades = json.loads((folder/'trades.json').read_bytes())
    pending, checked, stuck = {}, {}, set() if stuck is None else stuck
    def receipt(number):
        # 只留对平的凭据。没有、存坏了或对不上现在的导出，都重新取。取来还不平就抛错，post 写明原因，不落盘。
        # 防没对平的凭据存下后不再取，原生自己改对了，这笔也永远入不了账。
        path = folder/'核对'/f'receipt-{number}.json'
        trade, = [t for t in trades if t['trade_id'] == number]
        stuck.add(number)
        try:
            proof = json.loads(path.read_bytes())
            settle(trade, proof)
        except Exception:
            proof = fetch_receipt(state, number)
            settle(trade, proof)
            pending[path] = proof
        stuck.remove(number)
        checked[number] = proof
        return proof
    git('fetch', '-q', '--no-tags', 'origin', '+refs/heads/main:refs/remotes/origin/main')
    main = git('rev-parse', 'refs/remotes/origin/main').strip()
    old = git('show', f'{main}:{ledger}')
    if (folder/ARCHIVE).is_dir():
        retired(folder, old)
        if all(t["is_open"] is True for t in trades) and not active_rows(folder, json.loads(old)["真钱"]):
            print("带单账户暂无平仓，原账户已核平")
            return
    new, note, alerts = post_account(folder, old, trades, receipt, git('show', f'{main}:user_data/config-production.public.json'))
    # 核差先报，不能让后面的存盘或重建失败吞掉止损、撤下提醒。
    if alerts: print(*alerts, sep='\n')
    # 台账对不上时 post 整个报错，走不到这里，一份也不存。
    for path, proof in pending.items():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        replace_file(path, json.dumps(proof, allow_nan=False))
    # 每天首轮提昨日及更早的漏单。按交易所实际平仓时刻分日，已合的行原样留着。
    if old != new and checked:
        prior = json.loads(old)['真钱']
        later = {int(key.rsplit('-', 1)[1]) for key, row in json.loads(new)['真钱'].items()
                 if key not in prior and row['退出JST'][:10] >= day}
        if later:
            new, batch, _ = post_account(folder, old, [t for t in trades if t['trade_id'] not in later], checked.__getitem__)
            note = f'已核平 {len(checked)} 笔，其中 {len(later)} 笔今日平仓，等次日提。本批{batch}'
    # 只重建本机专用的 book 树，防沿链接强删别处。凭据在树外，前一份合过、还没合都从最新主线重算。
    if tree.is_symlink():
        raise ValueError('入账工作树不能是链接')
    if tree.exists():
        git('worktree', 'remove', '--force', str(tree))
    if old != new:
        git('worktree', 'add', '-f', '--detach', '-q', str(tree), main)
        replace_file(tree/ledger, new)
        note += f'，日本时间每天首轮用 dajiangjun/book-{day}，待提 PR {tree}'
    print(note)


def command(state=STATE):
    # 别的单照常入账。有卡住的就带着话退出，退出码不为 0，免得被当成全部入账。
    stuck = set()
    book(state, stuck)
    if stuck: return f'卡住 {len(stuck)} 笔没核平，重跑 book 会重新取'


if __name__ == '__main__':
    raise SystemExit({'book': command}[sys.argv[1]]())
