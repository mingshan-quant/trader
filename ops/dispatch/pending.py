"""原生缺口：GitHub 能按 CI 绿不绿筛 PR，但不认检查是哪个 App 发的，也不分碰没碰真钱，列不出「CI 没红、这个头提交还没独审」的单子；Checks 同名的能一直发，不管 PR 换没换头、发没发过。
serve 给 roster 的「待审」用，只读，打印 [[优先级, PR 号, 头提交], …]，先真钱，再候选。审过、只是追平主线的也列，要不要重审归 counsel。
send 给 counsel 的「junshi-shencha」用，把军师写好的结论转交成检查，自己不判。否决的，只公开军师在原话开头选出的类别，写法是【否决类别：会亏钱、越硬线】，能选的见 KINDS。
身份只在同目录的 app.py 里，用军师的 App，能读 PR、读写检查就够。它不带参数调 serve(call)，带参数调 send(call, *参数, 标准输入)。
  call(route, method="GET", data=None, ok=(200,))：route 相对仓库，开头不带斜线，返回读好的 JSON。serve 只传 route，从不写。send 只写一次，发检查，ok 是 (201,)。
  读不到、超时、状态码不对，call 都要抛错，不能拿空的顶。它不往标准输出写字，也不自己重发。serve 全部读完要在 45 秒内，过了 roster 就不等；send 是 60 秒。
vouch 给合并队列用：队列在合好的提交上也要 junshi-shencha，这里照 PR 那个头已有的通过补发，不重审，也不改结论。合出来的内容要和 git 自己合的一字不差，夹带了别的不补。
CI 还在跑的也列，审查和 CI 一起跑。send 等 CI 绿才发，没出结果抛 Early，入口换成退出码 75，counsel 记着结论，过会儿补发。
send 抛别的错就是没发成或没核实，入口照样别接住。再调一次，它先看发过没有，已发到的不重发。
serve 有一条读不到，整份都不出：退出码不是 0，标准输出是空的，roster 下一轮再试。入口别接住这个错，接住就成了「没有待审」。"""
import json, os, re, subprocess, sys
from pathlib import Path

OURS = "mingshan-quant", "lianghua-dajiangjun[bot]", "lianghua-junshi[bot]"  # 和 ci.yml 的 AUTHORS 是同一份名单
# 先审碰真钱、止损、守护的，再审候选上线的，其余最后。认得出是候选的排 1，认得出不碰真钱的排 2，别的都排 0，防新加的目录没人登记，落到最后。
# 策略文件新加的是候选，改、删、改名的是在跑的。新加的料文件是候选的前一步，它合了候选才能送检。整圈和流水是真钱的账，备份存着锁和峰值，解锁能解除全停，都不往后排。
RANK = {1: r"added (user_data/strategies|ops/research/料)/|\w+ (ops/research/登记\.json|user_data/adverse\.py)$",
        2: r"\w+ ([^/]+$|\.github/|ops/(dispatch|launchd|research)/(?!整圈|流水|.*(backup|unlock))|tests/(research/|test_(adverse|board|dispatch|governance|pending|repo)\.))"}


class Early(ValueError):
    """ci 还没出结果，过会儿再发。"""


KINDS = "会亏钱", "越硬线", "证据不成立"  # 和 AGENTS.md 里能否决的三类是同一份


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
    # 用最高档审的：碰真钱、守护、下单、换版的，没登记过的目录也算。新候选合入后就拿真钱下单，一样算。
    return rank(files) == 0 or any(file["filename"].startswith("user_data/strategies/") for file in files)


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


QUEUE = "heads/gh-readonly-queue/main/"


def plain(sha, parents):
    """这个提交的内容，就是两个上家自动合出来的，一个字没多没少。队列分支谁有写权限都能建，只看名字和上家认不出夹带。"""
    def git(*args):
        return subprocess.run(["git", *args], cwd=Path(__file__).resolve().parents[2], env=os.environ | {"GIT_TERMINAL_PROMPT": "0"}, timeout=20, check=True, capture_output=True, text=True).stdout.split()
    git("fetch", "-q", "--no-tags", "--no-write-fetch-head", "origin", sha)  # 取不到就抛错，看板上有话，不当成内容不对。不写 FETCH_HEAD，免得别人追平主线时拿错
    try: return git("show", "-s", "--format=%P", sha) == parents and git("merge-tree", "--write-tree", *parents) == git("rev-parse", sha + "^{tree}")
    except subprocess.CalledProcessError: return False  # 自动合不了的，也不是队列合的


def vouch(call, plain=plain):
    """合并队列里排着的，PR 现在的头审过了，就在合好的那个提交上补发同名检查。返回补发了哪几个 PR。
    队列把几个 PR 排成一串，一个接着一个合。每个提交要三样都对：带进来的正是审过的头；接着的是主线，或是前面已经补发过的；内容就是这两个自动合出来的。
    那个提交上已经有否决的，不盖掉，接在它后面的也不补。"""
    waiting, done = {}, []
    try: refs = call(f"git/matching-refs/{QUEUE}")  # 没开队列就是空的，一次就回来
    except Exception as exc:  # 连 GitHub 断了，接着列名单也会断，那边会报，这里不重复报
        print("合并队列没读到", type(exc).__name__, exc, file=sys.stderr)
        return done
    for ref in refs:
        if name := re.match(r"pr-(\d+)-", ref["ref"].partition(QUEUE)[2]): waiting[ref["object"]["sha"]] = int(name[1])
    if not waiting: return done
    heads, sure = mine(call), {call("commits/main")["sha"]}
    commits = {sha: [parent["sha"] for parent in call(f"commits/{sha}")["parents"]] for sha in waiting}
    parents = dict(commits)
    while ready := [sha for sha, up in commits.items() if len(up) == 2 and up[0] in sure]:
        for sha in ready:
            head, number = commits.pop(sha)[1], waiting[sha]
            light = {at: last(call(f"commits/{at}/check-runs?per_page=100")["check_runs"], "junshi-shencha", "lianghua-junshi") for at in (head, sha)}
            if heads.get(number) != head or light[head] != "success" or light[sha] == "failure" or not plain(sha, parents[sha]): continue
            sure.add(sha)
            if light[sha] == "success": continue
            call("check-runs", "POST", {"name": "junshi-shencha", "head_sha": sha, "status": "completed", "conclusion": "success",
                                        "output": {"title": f"PR #{number} 通过", "summary": f"合并队列。{head} 审过，这里只是和主线合在一起，沿用那次的结论。"}}, (201,))
            done.append(number)
    return done


def send(call, number, head, light, why):
    """把军师对这个头提交的原结论发成 junshi-shencha，读回对上才算发了。light 是 success 或 failure，why 是军师的原话。"""
    word = {"success": "通过", "failure": "否决"}[light]
    if not why.strip(): raise ValueError("没有军师的原结论，不代签")

    def sent():
        runs = [run for run in call(f"commits/{head}/check-runs?per_page=100")["check_runs"] if run["head_sha"] == head]
        return last(runs, "ci", "github-actions"), last(runs, "junshi-shencha", "lianghua-junshi")
    ci, old = sent()
    if mine(call).get(int(number)) != head: raise ValueError("PR 换了头、关了，或来源不对，不发")
    if old == light: return  # 上次发到了，只是没收到回执
    if old in ("success", "failure"): raise ValueError("这个头提交已有相反的结论，不盖掉")
    if ci is None: raise Early("ci 还没出结果，先不发")
    if ci != "success": raise ValueError("ci 没过，不发")
    # 仓库是公开的，原话里可能有没修好的弱点，程序分不出来，所以一句不带。沿用的那句是 counsel 写死的，照登，后面接的才是军师的原话。
    first, _, rest = why.partition("\n")
    note, said = (first, rest) if re.fullmatch("改动和 [0-9a-f]{40} 一样，只追平了主线，沿用那次的结论，没有重审。", first) else ("军师的独审结论。", why)
    tail = "理由在本机的审查记录里，不公开。"
    if light == "failure":
        # 只认开头那一格，里面全是标准类别才算，不从别处猜。审查台账把换行压成空格，所以靠括号收尾，不靠换行。
        mark = re.match("\\s*【否决类别：([^】]*)】", said)
        picked = set(mark[1].split("、")) if mark else set()
        if picked and picked <= set(KINDS): tail = f"否决理由：{'、'.join(kind for kind in KINDS if kind in picked)}。细节在本机的审查记录里，不公开。"
        else: tail = "军师没按格式选否决类别。" + tail
    lost = None
    try: call("check-runs", "POST", {"name": "junshi-shencha", "head_sha": head, "status": "completed", "conclusion": light,
                                     "output": {"title": f"PR #{number} {word}", "summary": note + tail}}, (201,))
    except Exception as exc: lost = exc  # 回执丢了不等于没发到，不重发，去读
    if sent()[1] != light: raise ValueError("没读回军师的 App 发在这个头提交上的同一个结论，待核") from lost


if __name__ == "__main__": sys.exit(serve.__doc__)
