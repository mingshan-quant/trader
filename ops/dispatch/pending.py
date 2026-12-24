"""原生缺口：GitHub 能按 CI 绿不绿筛 PR，但不认检查是哪个 App 发的，也不分碰没碰真钱，列不出「CI 绿、这个头提交还没独审」的单子。
给 roster 的「待审」用，只读，打印 [[优先级, PR 号, 头提交], …]，先真钱，再候选。审过、只是追平主线的也列，要不要重审归 counsel。
身份只在本机受控入口里，能读 PR 和检查就够。入口把部署好的 host 目录放在 sys.path 最前面，从这里导入 serve，调 serve(call)。不从当前目录导入，防 PR 里没审的代码拿着身份跑。
  call(route, method="GET", data=None, ok=(200,))：route 相对仓库，开头不带斜线，返回读好的 JSON。这里只传 route，从不写。
  读不到、超时、状态码不对，call 都要抛错，不能拿空的顶。它不往标准输出写字。全部读完要在 45 秒内，过了 roster 就不等。
有一条读不到，整份都不出：退出码不是 0，标准输出是空的，roster 下一轮再试。入口别接住这个错，接住就成了「没有待审」。"""
import json, re, sys

OURS = "mingshan-quant", "lianghua-dajiangjun[bot]", "lianghua-junshi[bot]"  # 和 ci.yml 的 AUTHORS 是同一份名单
# 先审碰真钱、止损、守护的，再审候选上线的，其余最后。认得出是候选的排 1，认得出不碰真钱的排 2，别的都排 0，防新加的目录没人登记，落到最后。
# 策略文件新加的是候选，改、删、改名的是在跑的。整圈和流水是真钱的账，备份存着锁和峰值，解锁能解除全停，都不往后排。
RANK = {1: r"added user_data/strategies/|\w+ (ops/research/登记\.json|user_data/adverse\.py)$",
        2: r"\w+ ([^/]+$|\.github/|ops/(dispatch|launchd|research)/(?!整圈|流水|.*(backup|unlock))|tests/(research/|test_(adverse|board|dispatch|governance|pending|repo)\.))"}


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


def serve(call):
    """没有身份，列不出待审。由本机受控入口带着 call 来调 serve(call)，写法见本文件开头。"""
    jobs = []
    for number, head in mine(call).items():
        runs = call(f"commits/{head}/check-runs?per_page=100")["check_runs"]
        if last(runs, "ci", "github-actions") == "success" and last(runs, "junshi-shencha", "lianghua-junshi") not in ("success", "failure"):
            jobs.append([rank(pages(call, f"pulls/{number}/files?", 100)), number, head])
    now = mine(call)  # 最后再对一遍名单，读的这会儿头换了、关了的，下一轮再说
    print(json.dumps(sorted(job for job in jobs if now.get(job[1]) == job[2])))


if __name__ == "__main__": sys.exit(serve.__doc__)
