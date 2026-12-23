"""原生缺口：Freqtrade 不合并异机事件和研究台账。只接收本机定稿与丞相的事件类型。大将军按日整理历史，保留事件标记。"""
import collections, fcntl, hashlib, json, subprocess, sys, time
from pathlib import Path
from ops.risk.nav import replace_file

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

def ingest(folder, *, root, wake):
    for file in folder.glob("*.json"):
        try:
            item = json.loads(file.read_text())
            if file.stem != item["id"]:
                raise ValueError
            if item["kind"] == "hold": continue
            title = TITLES[item["kind"]]
            text = time.strftime("%m-%d %H:%M ", time.localtime(item["ts"])) + title
            add("异常", text, "risk-" + file.stem, root=root, wake=wake)
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            add("异常", "全停提醒待核", "invalid-" + file.stem, root=root, wake=wake)

def liquidation_summary(root, state=STATE):
    def report(source):
        files = sorted((root.parent / "明山数据" / source).glob("*.csv"))[-2:]
        rows = [row.split(",") for f in files for row in f.read_text().splitlines()]
        times = [float(row[0]) for row in rows] + [time.time()]
        gaps = [f"{time.strftime('%m-%d %H:%M', time.gmtime(a + 32400))} 断 {round((b - a) / 60)} 分" for a, b in zip(times, times[1:]) if b - a > 120]
        return f"{source} 近两天 {sum(row[1] != '在' for row in rows)} 条，{'、'.join(gaps) or ('没断' if rows else '没数据')}"
    return "爆仓数据 （日本时间） " + " ｜ ".join(map(report, ("binance", "bybit"))) + "\n"

def daily(root, state=STATE):
    path, book = root/"明山看板.md", root/"ops/research/登记.json"
    if not path.exists() or not book.exists(): return
    data = json.loads(book.read_text())
    day = time.strftime("%F", time.gmtime(time.time() + 32400))
    rows = [(k, p) for d,k,p in data["独验"].values() if d == day and type(p) is bool]
    n, wins = collections.Counter(k for k,p in rows), collections.Counter(k for k,p in rows if p)
    counts = " ".join(f"{k}{n[k]}/{wins[k]}" for k in n)
    total = "/".join(str(len(data[k])) for k in ("开发", "独验", "真钱"))
    summary = f"今日独验 {day} 共{len(rows)}，过独立检验{sum(wins.values())}。分组检/过 {counts or '无'}。反证 {'、'.join(i+v for i,v in data.get('反证', {}).items()) or '无'}。累计下限 开发登记/独验/真钱 {total}，另存历史比较 {sum(data.get('历史比较', {}).values())} 列，另记搜索 {sum(data.get('搜索', {}).values())} 次、迁移 {sum(data.get('迁移比较', {}).values())} 组、归属核对 {sum(data.get('归属核对', {}).values())} 组。\n"
    liquidations = liquidation_summary(root, state)
    with (root / ".board.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = path.read_text()
        lines = old.splitlines(True)
        labels = ("今日独验 ", "爆仓数据 ")
        if "## 今天\n" in lines:
            i = lines.index("## 今天\n")
            lines[:i] = [v for v in lines[:i] if not v.startswith(labels)]
            i = lines.index("## 今天\n") + 1
        else:
            i = next((n for n,v in enumerate(lines) if v.startswith(labels)), None)
            if i is None: return
        while i < len(lines) and lines[i].startswith(labels): lines.pop(i)
        lines[i:i] = [summary, liquidations]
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


def book(state=STATE):
    from ops.research.整圈 import post
    root = Path(json.loads((state/'host.json').read_text())['root'])
    folder, tree, ledger = root/'策略库/真钱', state/'book', 'ops/research/登记.json'
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=root, timeout=60).decode()
    pending = {}
    def receipt(number):
        path = folder/'核对'/f'receipt-{number}.json'
        if path.exists():
            return json.loads(path.read_bytes())
        pending[path] = fetch_receipt(state, number)
        return pending[path]
    git('fetch', '-q', '--no-tags', 'origin', '+refs/heads/main:refs/remotes/origin/main')
    main = git('rev-parse', 'refs/remotes/origin/main').strip()
    old = git('show', f'{main}:{ledger}')
    new, note, alerts = post(old, json.loads((folder/'trades.json').read_bytes()), receipt,
                             git('show', f'{main}:user_data/config-production.public.json'))
    # 手续费或交收迟到时，post 会先报错。只保存已经逐笔对平的证据，重跑只补缺的。
    for path, proof in pending.items():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        replace_file(path, json.dumps(proof, allow_nan=False))
    if old != new:
        if tree.exists():
            if git('-C', str(tree), 'rev-parse', 'HEAD').strip() != main or (tree/ledger).read_text() != new:
                return '\n'.join(['上次工作树仍有内容，大将军先核对未合入的登记', *alerts])
        else:
            git('worktree', 'add', '-q', '--detach', str(tree), main)
            replace_file(tree/ledger, new)
        note += f'，待提 PR {tree}'
    # 核差和实付分开报。原生核差需要处置相应标签，不应让已经对平的旧账挡住后续登记。
    print(note, *alerts, sep='\n')


if __name__ == '__main__':
    raise SystemExit({'book': book}[sys.argv[1]]())
