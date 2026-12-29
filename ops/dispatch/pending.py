"""原生缺口：GitHub 能按 CI 绿不绿筛 PR，但不认检查是哪个 App 发的，也不分碰没碰真钱，列不出「CI 没红、这个头提交还没独审」的单子；Checks 同名的能一直发，不管 PR 换没换头、发没发过。
serve 给 roster 的「待审」用，只读，打印 [[优先级, PR 号, 头提交], …]，先真钱，再候选。
send 给 counsel 的「junshi-shencha」用，把军师写好的结论转交成检查，自己不判。否决的，只公开军师在原话开头选出的类别，写法是【否决类别：会亏钱、越硬线】，能选的见 KINDS。
身份只在同目录的 app.py 里，用军师的 App，能读 PR、读写检查就够。它不带参数先调 vouch(call)，出错记到看板，接着调 serve(call)。发独审结论调 send(call, *参数, 标准输入)。
  call(route, method="GET", data=None, ok=(200,))：route 相对仓库，开头不带斜线，返回读好的 JSON。serve 只传 route，从不写。send 只写一次，发检查，ok 是 (201,)。
  读不到、超时、状态码不对，call 都要抛错，不能拿空的顶。它不往标准输出写字，也不自己重发。serve 全部读完要在 45 秒内，过了 roster 就不等；send 是 60 秒。
vouch 给合并队列用：队列在合好的提交上也要 junshi-shencha，这里照 PR 那个头已有的通过补发，不重审，也不改结论。合出来的内容要和 git 自己合的一字不差，夹带了别的不补。
CI 还在跑的也列，审查和 CI 一起跑。send 等 CI 绿才发，没出结果抛 Early，入口换成退出码 75，counsel 记着结论，过会儿补发。
send 抛别的错就是没发成或没核实，入口照样别接住。再调一次，它先看发过没有，已发到的不重发。
serve 有一条读不到，整份都不出：退出码不是 0，标准输出是空的，roster 下一轮再试。入口别接住这个错，接住就成了「没有待审」。"""
import json, os, re, subprocess, sys
from pathlib import Path

OURS = "mingshan-quant", "lianghua-dajiangjun[bot]", "lianghua-junshi[bot]"  # 和 ci.yml 的 AUTHORS 是同一份名单
LIVE = re.compile(r"ops/(compose|deploy/|risk/)|user_data/")  # 丞相会换版的，合了要读回，大将军一份一份入队。别的双绿自动进
# 先审碰真钱、守护、检查和判卷的，再审候选上线的，其余最后。没登记过的目录也排 0。
# 策略文件新加的是候选，改、删、改名的是在跑的。新加的料文件是候选的前一步，它合了候选才能送检。整圈和流水是真钱的账，备份存着锁和峰值，解锁能解除全停，都不往后排。
RANK = {1: r"added (user_data/strategies|ops/research/料)/|\w+ ops/research/登记\.json$",
        2: r"\w+ ([^/]+$|ops/(dispatch|launchd|research)/(?!整圈|流水|.*unlock|dispatch\.template)|tests/|策略库/(?:新料|料)/)"}


class Early(ValueError):
    """ci 还没出结果，过会儿再发。"""


KINDS = "会亏钱", "越硬线", "证据不成立"  # 和 AGENTS.md 里能否决的三类是同一份
STAND = "【御史审】"  # 御史审的，理由这样开头


def pages(call, route, least, page=1):
    # 这一页够 least 条，才翻下一页。
    rows = call(f"{route}per_page=100&page={page}")
    return rows + pages(call, route, least, page + 1) if len(rows) >= least else rows


def mine(call):
    # 只收明山和两个 AI 的 App 从本仓分支开到 main 的，返回 {PR 号: 头提交}。草稿合不了，标成能审再列。
    # 谁都能来开 PR。一直翻到空页，外人开得再多，也挤不掉自己人的。外人删了号、删了分叉，那一格是空的，不能因此读崩。
    return {pr["number"]: pr["head"]["sha"] for pr in pages(call, "pulls?state=open&base=main&", 1)
            if (pr["user"] or {}).get("login") in OURS and (pr["head"]["repo"] or {}).get("id") == pr["base"]["repo"]["id"]
            and pr["base"]["ref"] == "main" and not pr.get("draft")}


def last(runs, name, app):
    # 检查名谁都能起，App 冒充不了，两样一起认。重跑过的只认最近一次。
    return max((run for run in runs if run["name"] == name and run["app"] and run["app"]["slug"] == app), key=lambda run: run["id"], default={}).get("conclusion")


def rank(files):
    # 改名的，新旧两个名字都算。
    touched = [f"{file['status']} {name}" for file in files for name in (file["filename"], file.get("previous_filename", file["filename"]))]
    return min((next((place for place, rule in RANK.items() if re.match(rule, line)), 0) for line in touched), default=2)


def money(files):
    # 用最高档审的：碰真钱、守护、下单、换版、检查和判卷的，没登记过的目录也算。新候选合入后就拿真钱下单，一样算。
    return rank(files) == 0 or any(file["filename"].startswith("user_data/strategies/") for file in files)


def writes(give):
    return [{"status": "modified" if os.path.exists(f) else "added", "filename": f} for f in re.split(r"[\s、，,；;`]+", give) if f]


def guarded(files, task=""):
    # 御史不能代审的：碰真钱的，还有规矩和派工自己，防它把自己那道门改宽。
    if "ops/research/登记.json" in task and re.search(r"独验|独立检验|已揭区间|真钱|留样|规则基线|加仓线|撤下线|「说明」", task): return True
    files = [part for f in files for part in ([{"status": "removed", "filename": f["previous_filename"]}, {"status": "added", "filename": f["filename"]}] if f.get("previous_filename") else [f])]
    # recheck.yml 用主线的 screen 和已有料重算独验，纯新增料不影响旧题。
    if any(f["status"] != "added" and name.startswith("ops/research/料/") or name == "ops/research/screen.py"
           for f in files for name in (f["filename"], f.get("previous_filename", ""))): return True
    return money(files) or any(re.match(r"(.*/)?(AGENTS|CLAUDE|GEMINI)[^/]*\.md$|ops/dispatch/", name) for file in files for name in (file["filename"], file.get("previous_filename", "")))


def written(state, number):
    return state / f"online/军师写-{number}"  # 有这个文件，这份 PR 军师写过，归御史审


def changed_exam(git, base, head):
    def exam(ref):
        book = json.loads(git("show", f"{ref}:ops/research/登记.json"))
        rules = {(tag, field): row[field] for tag, row in book.get("策略索引", {}).items() for field in ("加仓线", "撤下线") if field in row}
        return rules, [book.get(k) for k in ("独验", "独验登记", "已揭区间", "真钱", "留样", "说明", "规则基线")]
    return exam(base) != exam(head)


def reserved(git, head="HEAD"):
    """只能大将军写、军师审的：guarded，再加改了「独验」的，判卷的人要如实写军师。git 在那棵树里跑，和它跟主线分开的那一版比。"""
    base = git("merge-base", "origin/main", head)
    names = git("diff", "--name-status", "--no-renames", "-z", base, head).split("\0")
    return changed_exam(git, base, head) or guarded([{"status": {"A": "added", "D": "removed"}.get(how, "modified"), "filename": f} for how, f in zip(names[::2], names[1::2])])


def serve(call):
    """没有身份，列不出待审。由本机受控入口带着 call 来调 serve(call)，写法见本文件开头。"""
    jobs = []
    for number, head in mine(call).items():
        runs = call(f"commits/{head}/check-runs?per_page=100")["check_runs"]
        # CI 一项都没起的不列：和主线冲突的 PR 起不了 CI，头一定还要换，审了白审。
        going = any(run["app"] and run["app"]["slug"] == "github-actions" for run in runs)
        if going and last(runs, "ci", "github-actions") in (None, "success") and last(runs, "junshi-shencha", "lianghua-junshi") not in ("success", "failure"):
            jobs.append([rank(pages(call, f"pulls/{number}/files?", 100)), number, head])
    now = mine(call)  # 最后再对一遍名单，读的这会儿头换了、关了的，下一轮再说
    print(json.dumps(sorted(job for job in jobs if now.get(job[1]) == job[2])))
    return now


QUEUE = "heads/gh-readonly-queue/main/"


def host_git(*args):
    return subprocess.run(["git", *args], cwd=Path(__file__).resolve().parents[2], env=os.environ | {"GIT_TERMINAL_PROMPT": "0"}, timeout=20, check=True, capture_output=True, text=True).stdout.strip()


def plain(sha, parents):
    """这个提交的内容，就是两个上家自动合出来的，一个字没多没少。队列分支谁有写权限都能建，只看名字和上家认不出夹带。"""
    def git(*args): return host_git(*args).split()
    git("fetch", "-q", "--no-tags", "--no-write-fetch-head", "origin", sha)  # 取不到就抛错，看板上有话，不当成内容不对。不写 FETCH_HEAD，免得别人追平主线时拿错
    if git("show", "-s", "--format=%P", sha) != parents: return False
    try: tree = git("merge-tree", "--write-tree", *parents)
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1: return False  # 合并冲突。读不到对象等错误要交给入口报。
        raise
    return tree == git("rev-parse", sha + "^{tree}")


def vouch(call, plain=plain, blocked=lambda n, h: False, withdraw=None):
    """合并队列里排着的，PR 现在的头审过了，就在合好的那个提交上补发同名检查。返回补发了哪几个 PR。
    队列把几个 PR 排成一串，一个接着一个合。每个提交要三样都对：带进来的正是审过的头；接着的是主线，或是前面已经补发过的；内容就是这两个自动合出来的。
    那个提交上已经有否决的，不盖掉，接在它后面的也不补。"""
    waiting, done = {}, []
    for ref in call(f"git/matching-refs/{QUEUE}"):  # 没开队列就是空的，一次就回来
        if name := re.match(r"pr-(\d+)-", ref["ref"].partition(QUEUE)[2]): waiting[ref["object"]["sha"]] = int(name[1])
    if not waiting: return done
    heads, sure = mine(call), {call("commits/main")["sha"]: ()}
    commits = {sha: [parent["sha"] for parent in call(f"commits/{sha}")["parents"]] for sha in waiting}
    while ready := [sha for sha, up in commits.items() if len(up) == 2 and up[0] in sure]:
        for sha in ready:
            parents = commits.pop(sha)
            head, number = parents[1], waiting[sha]
            runs = {at: call(f"commits/{at}/check-runs?per_page=100")["check_runs"] for at in (head, sha)}
            light = {at: last(rows, "junshi-shencha", "lianghua-junshi") for at, rows in runs.items()}
            if heads.get(number) != head or light[head] != "success" or light[sha] == "failure" or not plain(sha, parents): continue
            chain = sure[parents[0]] + (number,)
            if any(blocked(n, heads[n]) for n in chain):
                if withdraw and light[sha] == "success" and blocked(number, head): withdraw(number, head)
                continue
            if last(runs[sha], "ci", "github-actions") != "success": continue
            sure[sha] = chain
            if light[sha] == "success": continue
            call("check-runs", "POST", {"name": "junshi-shencha", "head_sha": sha, "status": "completed", "conclusion": "success",
                                        "output": {"title": f"PR #{number} 通过", "summary": f"合并队列。{head} 审过，这里只是和主线合在一起，沿用那次的结论。"}}, (201,))
            done.append(number)
    return done


def public_reason(text):
    # 只传事先写定的原因，不能把服务器的原话、路径或账号抄上看板。
    return text if text in {
        "没有军师的原结论，不代签", "PR 换了头、关了，或来源不对，不发", "碰真钱、改规矩和派工的要军师自己审，不发",
        "改独验的要军师自己审，不发", "这个头提交已有相反的结论，不盖掉", "ci 没过，不发",
        "没读回军师的 App 发在这个头提交上的同一个结论，待核", "军师写过，只能御史审", "缺这份提交的御史独审回执",
        "本机权限不足", "请求超时", "连接失败", "本机文件缺失", "回复格式不对"
    } or re.fullmatch(r"GitHub HTTP [45][0-9]{2}", text) else ""


def send(call, number, head, light, why):
    """把军师对这个头提交的原结论发成 junshi-shencha。只有本次新发且读回双绿，才返回真供入口考虑入队。"""
    word = {"success": "通过", "failure": "否决"}[light]
    if not why.strip(): raise ValueError("没有军师的原结论，不代签")

    def sent():
        runs = [run for run in call(f"commits/{head}/check-runs?per_page=100")["check_runs"] if run["head_sha"] == head]
        return last(runs, "ci", "github-actions"), last(runs, "junshi-shencha", "lianghua-junshi")
    ci, old = sent()
    if mine(call).get(int(number)) != head: raise ValueError("PR 换了头、关了，或来源不对，不发")
    if why.startswith(STAND):
        files = pages(call, f"pulls/{number}/files?", 100)
        if guarded(files): raise ValueError("碰真钱、改规矩和派工的要军师自己审，不发")
        if any("ops/research/登记.json" in (f["filename"], f.get("previous_filename")) for f in files):
            host_git("fetch", "-q", "--no-tags", "--no-write-fetch-head", "origin", "main", head)
            if changed_exam(host_git, host_git("merge-base", "origin/main", head), head): raise ValueError("改独验的要军师自己审，不发")
    if old == light: return False  # 上次发到了，只是没收到回执
    if old in ("success", "failure"): raise ValueError("这个头提交已有相反的结论，不盖掉")
    if ci is None: raise Early("ci 还没出结果，先不发")
    if ci != "success": raise ValueError("ci 没过，不发")
    # 仓库是公开的，原话里可能有没修好的弱点，程序分不出来，所以一句不带。
    who, why = ("御史" if why.startswith(STAND) else "军师"), why.removeprefix(STAND)
    tail = "理由在本机的审查记录里，不公开。"
    if light == "failure":
        # 只认开头那一格，里面全是标准类别才算，不从别处猜。审查台账把换行压成空格，所以靠括号收尾，不靠换行。
        mark = re.match("\\s*【否决类别：([^】]*)】", why)
        picked = set(mark[1].split("、")) if mark else set()
        if picked and picked <= set(KINDS): tail = f"否决理由：{'、'.join(kind for kind in KINDS if kind in picked)}。细节在本机的审查记录里，不公开。"
        else: tail = f"{who}没按格式选否决类别。" + tail
    lost = None
    try: call("check-runs", "POST", {"name": "junshi-shencha", "head_sha": head, "status": "completed", "conclusion": light,
                                     "output": {"title": f"PR #{number} {word}", "summary": f"{who}的独审结论。" + tail}}, (201,))
    except Exception as exc: lost = exc  # 回执丢了不等于没发到，不重发，去读
    ci, seen = sent()
    if seen != light: raise ValueError("没读回军师的 App 发在这个头提交上的同一个结论，待核") from lost
    return ci == light == "success"


if __name__ == "__main__": sys.exit(serve.__doc__)
