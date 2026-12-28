"""原生缺口：Freqtrade 不合并异机事件和研究台账。只接收本机定稿与丞相的事件类型。大将军按日整理历史，保留事件标记。"""
import collections, fcntl, hashlib, json, os, re, statistics, subprocess, sys, time
from pathlib import Path
from datetime import date, timedelta
from decimal import Decimal
from math import isqrt
from ops.risk.nav import F, replace_file, snapshot

STATE = Path.home() / "Library/Application Support/mingshan-quant"
TITLES = {"halt":"账户全停", "continuity":"净值记录连续性未确认",
          "unresolved":"持仓或委托待核", "first_fill":"首笔成交待核验",
          "deploy":"丞相换版未成", "replay":"实盘和回测不符，或发单超过 30 秒", "size":"实开数量和应开不符",
          "stuck":"开仓许可停发满 10 分钟", "unlock":"全停或断档已解除，待核是不是明山点的"}

def add(category, text, event_id, *, root=None, wake=None):
    root = Path(root or Path.cwd())
    dest = root / "明山看板.md"
    marker = f"<!-- {hashlib.sha256(str(event_id).encode()).hexdigest()} -->"
    with (root / ".board.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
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
        if not panel.exists(): return
        header, sep, body = panel.read_text().partition("\n")
        parts = [s for s in header.split(" ｜ ") if s in texts or not mine.fullmatch(s)]
        parts += [s for s in texts if s not in header]
        if (new := " ｜ ".join(parts)) != header: replace_file(panel, new + sep + body)

def ingest(folder, failed, *, root, wake):
    for file in (*folder.glob("*.json"), *failed):
        try:
            item = json.loads(failed[file] if file in failed else file.read_text())
            if file.stem != item["id"]:
                raise ValueError
            if item["kind"] == "hold": continue
            title = TITLES[item["kind"]]
            text = time.strftime("%m-%d %H:%M ", time.localtime(item["ts"])) + title
            add("异常", text, "risk-" + file.stem, root=root, wake=wake)
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            add("异常", "全停提醒待核", "invalid-" + file.stem, root=root, wake=wake)

def entered(t):
    # 首次入场成交的毫秒时刻。没成交是 None，旧记录看不出来是 0。加仓和分批成交都还是这一笔。
    if not any(k in t for k in ("open_fill_timestamp", "nr_of_successful_entries", "orders")): return 0
    if t.get("open_fill_timestamp"): return t["open_fill_timestamp"]
    # 入场单成交了一部分、还挂着，原生两格都当没成交，其实已经有仓。未平的那份导出没有 ft_is_entry，看买卖方向。
    side = "sell" if t.get("is_short") else "buy"
    parts = [o.get("order_filled_timestamp") or o.get("order_timestamp") or 0 for o in t.get("orders") or () if o["ft_order_side"] == side and o["filled"]]
    return min(parts) if parts else (t.get("open_timestamp") or 0) if t.get("nr_of_successful_entries") else None

def kind(key):
    # 新料的独验题号是 <类>-01，取出类名。别的题号是空的。D-01 是用类名以前登记的，算盘口。
    found = re.fullmatch(r"(\D+)-\d\d", key)
    return {"D": "盘口"}.get(found[1], found[1]) if found else ""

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


def today(root, data, state=STATE):
    # 首页「今天的数」。开仓、持仓看交易库。净收益只认已入账的实付净额，已平、还没入账的另外报，不混着加。
    japan = time.time() + 32400
    stamp = time.strftime("%F %H:%M", time.gmtime(japan))
    day, cash = stamp[:10], root / "策略库/真钱"
    paid = [(row["退出JST"][:10], F(str(row["净额"] if "净额" in row else row["实付净额USDT"]))) for row in data["真钱"].values()]
    now = [net for date, net in paid if date == day]
    try:
        nav = json.loads((state / "halt-backup-v5/journal.ndjson").read_text())["state"]["nav"]
        drop = drawdown(nav)
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError): drop = "读不到"
    try:
        trades = json.loads((cash / "trades.json").read_text())
        deals = [(t["is_open"], at) for t in trades if (at := entered(t)) is not None]
        opened = sum(at > 0 and time.strftime("%F", time.gmtime(at / 1000 + 32400)) == day for _, at in deals)
        unsure, late = sum(not at for _, at in deals), sum(not is_open for is_open, _ in deals) - len(paid)
        live = f"开仓成交 {opened} 笔，现持仓 {sum(is_open for is_open, _ in deals)} 笔" + (f"，另有 {unsure} 笔看不出入场时刻" if unsure else "") + "。平仓入账"
        if deals and unsure == len(deals): live = ""  # 旧记录一笔都没有入场时刻，数不出开仓，只报入账
        # 旧单没核平不能把今天报成待入账。只看未入账编号，按凭据末笔成交分日，不重算净额。
        midnight = (int(japan) // 86400 * 86400 - 32400) * 1000
        posted = {k.rsplit("-", 1)[-1] for k, row in data["真钱"].items() if "净额" in row}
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
    from ops.research.整圈 import post
    from ops.risk.halt import symbol
    folder = root/"策略库/真钱"
    day = date(now.tm_year, now.tm_mon, now.tm_mday)
    paid = json.loads(raw, parse_float=Decimal)["真钱"]
    if not paid: return ""
    start = date.fromisoformat(min(row["退出JST"][:10] for row in paid.values()))
    latest = ""
    quarters = range(start.year*4 + (start.month-1)//3 + 1, day.year*4 + (day.month-1)//3 + 1)
    if quarters and subprocess.check_output(["git", "show", "origin/main:ops/research/登记.json"], cwd=root, timeout=10) != raw:
        raise ValueError
    for q in quarters:
        first = date(q//4, q%4*3+1, 1)
        end = first - timedelta(days=1)
        rows = {k: r for k, r in paid.items() if r["退出JST"][:10] < str(first)}
        cutoff = (first - date(1970, 1, 1)).days * 86400 - 32400
        with (folder/"trades.json").open("rb") as f:
            if os.fstat(f.fileno()).st_mtime < cutoff+60: return f"{end} 季末待核，等成交导出。"
            exported = [t for t in json.load(f) if entered(t) is not None]
        def prior(t):
            return min(t["open_timestamp"], entered(t) or t["open_timestamp"]) < cutoff*1000
        carried = [t for t in exported if t["is_open"] and prior(t)]
        if carried:
            nav = confirmed(state)
            if nav["ms"] < cutoff*1000 or any(F(nav["held"][symbol(t)]) != F(str(t["amount"])) * (-1 if t["is_short"] else 1) for t in carried):
                raise ValueError
        # 跨季持仓平掉后，退出日按实际成交核定。不能凭原生平仓时刻直接归入次季。
        trades = [t for t in exported if not t["is_open"] and
                  (prior(t) or t["close_timestamp"] < (cutoff+60)*1000)]
        try:
            close = json.loads((state/"halt-backup-v5"/f"季末-{end}.json").read_bytes())
            stamp = time.gmtime(close["at"]+32400)
            if time.strftime("%F", stamp) != str(end): raise ValueError
            drop = f"{time.strftime('%T', stamp)} JST 离峰值回撤 {drawdown(close, state)}。"
        except (OSError, KeyError, TypeError, ValueError, ArithmeticError):
            drop = "季末回撤未取到，回撤待核。"
        # 只复用同一份已核的账、成交和实付凭据。归档文字可能精简，不作为核算依据。
        proofs = {t["trade_id"]: json.loads((folder/"核对"/f"receipt-{t['trade_id']}.json").read_bytes()) for t in trades}
        days = strategy_days(rows, str(end))
        # 核账仍按原数值类型比对，摘要另含精确日净额，防止复用浮点误判的旧结论。
        inputs = [str(end), rows, trades, proofs, drop, {d: str(net) for d, net in days.items()}]
        source = hashlib.sha256(json.dumps(inputs, sort_keys=True, default=float).encode()).hexdigest()
        report = folder/f"G1-{end}.json"
        try:
            last = json.loads(report.read_bytes())
            text = last["结果"]
            if last["摘要"] == hashlib.sha256((source+text).encode()).hexdigest():
                latest = text
                continue
        except (OSError, KeyError, TypeError, ValueError): last = {}
        checked, _, _ = post(json.dumps({"真钱": rows}, ensure_ascii=False, indent=2, default=float), trades, proofs.__getitem__, require_all=True)
        if any(k not in rows and r["退出JST"][:10] <= str(end) for k, r in json.loads(checked)["真钱"].items()): raise ValueError
        x = list(days.values())
        text = f"{end} 季末核算，当季策略平仓 {len(x)} 天，净收益 {float(sum(x)):+.8f} USDT，"
        if len(x) < 30:
            text += "不足 30 天，未判定。"
        else:
            lower = lower95(x)
            text += f"95% 下限每天 {lower:.4g} USDT，{'达标' if lower > 0 else '未达标'}。"
        latest = text + drop + "同季按最新账为准。"
        event = last.get("事件", "")
        if latest != last.get("结果"):
            event = hashlib.sha256((event+latest).encode()).hexdigest()
            add("进度", latest, f"G1-{end}-{event}", root=root)
        replace_file(report, json.dumps({"结果": latest, "事件": event, "摘要": hashlib.sha256((source+latest).encode()).hexdigest()}, ensure_ascii=False))
    return latest.replace("季末核算", "季末")

def daily(root, state=STATE):
    path, book = root/"明山看板.md", root/"ops/research/登记.json"
    if not path.exists() or not book.exists(): return
    raw = book.read_bytes()
    numbers = today(root, json.loads(raw), state)
    now = time.gmtime(time.time()+32400)
    alarm = "季末待核，核对跨季持仓并运行 book"
    try:
        result = quarter(root, state, raw, now)
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
        result = ""
        if alarm not in path.read_text().partition("\n")[0]:
            add("异常", alarm, f"G1-待核-{time.time_ns()}", root=root, wake=state/"wake")
    else:
        if alarm in path.read_text().partition("\n")[0]: current(root, re.compile(alarm), [])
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
    from ops.research.整圈 import post, settle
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
    new, note, alerts = post(old, trades, receipt,
                             git('show', f'{main}:user_data/config-production.public.json'))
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
            new, batch, _ = post(old, [t for t in trades if t['trade_id'] not in later], checked.__getitem__)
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
