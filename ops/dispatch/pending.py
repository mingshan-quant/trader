"""原生缺口：GitHub 不按提交作者和检查来源派独审。审查和 CI 一起跑，发结论要等 CI 绿。"""
import json, os, re, subprocess, sys
from pathlib import Path

OURS = "mingshan-quant", "lianghua-dajiangjun[bot]", "lianghua-junshi[bot]"  # 和 ci.yml 的 AUTHORS 是同一份名单
LIVE = re.compile(r"ops/(compose|deploy/|risk/|research/流水\.py$)|user_data/")  # 丞相会换版的，合了要读回，大将军一份一份入队。别的双绿自动进
# 新策略合入就可能下单。守护、策略、换版、检验、检查及其测试都排在普通改动前，防停派恢复后耽误真钱修复。
RANK = {1: r"added ops/research/料/|\w+ ops/research/登记\.json$",
        2: r"\w+ ([^/]+$|ops/(dispatch/|launchd/(?!.*unlock|dispatch\.template)|research/料/)|"
           r"tests/test_(board|daily|dispatch|pending)\.py$|策略库/(?:新料|料)/)"}

class Early(ValueError):
    """ci 还没出结果，过会儿再发。"""

KINDS = "会亏钱", "越硬线", "证据不成立"  # 和 AGENTS.md 里能否决的三类是同一份
STAND = "【御史审】"
repair = "修 PR #{}，头提交 {}".format
AUTHORS = {"codex": OURS[1], "claude": OURS[2]}
JOINT = " + ".join(AUTHORS.values())
NAMES = {"claude": "军师", "codex": "大将军", "yushi": "御史"}
PREFIX = {"claude": "", "codex": "【大将军审】", "yushi": STAND}

def pages(call, route, least, page=1):
    rows = call(f"{route}per_page=100&page={page}")
    return rows + pages(call, route, least, page + 1) if len(rows) >= least else rows

def trusted(pr, drafts=False):
    return ((pr["user"] or {}).get("login") in OURS and pr["state"] == "open" and pr["base"]["ref"] == "main"
            and pr["base"]["repo"]["id"] and (pr["head"]["repo"] or {}).get("id") == pr["base"]["repo"]["id"]
            and (pr["draft"] is False or drafts and pr["draft"] is True) and bool(re.fullmatch("[a-f0-9]{40}", pr["head"]["sha"])))

def opened(call):
    # 翻到空页，外人开得再多也挤不掉自己人的。草稿占文件，不能审、不能合。
    return {p["number"]: (p["head"]["sha"], p["draft"]) for p in pages(call, "pulls?state=open&base=main&", 1) if trusted(p, True)}

def lights(call, head, *, details=False):
    # 同名检查只认这个头、指定 App 最近一次。漏页会把重跑前的旧绿当成现在的。
    route = f"commits/{head}/check-runs?per_page=100"
    page = call(route)
    runs, total = list(page["check_runs"]), page["total_count"]
    for i in range(1, (total + 99) // 100):
        page = call(f"{route}&page={i+1}")
        if page["total_count"] != total: raise ValueError("检查已变")
        runs.extend(page["check_runs"])
    if len(runs) != total or len({r["id"] for r in runs}) != total: raise ValueError("检查没取全")
    latest = {(r["name"], r["app"]["slug"]): r for r in sorted(runs, key=lambda r: r["id"]) if r["app"]}
    pair = [latest.get(k, {}) for k in (("ci", "github-actions"), ("junshi-shencha", "lianghua-junshi"))]
    results = tuple(r.get("conclusion") if r.get("head_sha") == head and r.get("status", "completed") == "completed" else None for r in pair)
    if not details: return results
    return results, any(a == "github-actions" and r.get("head_sha") == head for (_, a), r in latest.items()), max(r.get("completed_at") or "~" for r in pair)

def paths(f):
    return (f["filename"], f["previous_filename"]) if f["status"] == "renamed" or "previous_filename" in f else (f["filename"],)

def rank(files):
    touched = (f"{file['status']} {name}" for file in files for name in paths(file))
    return min((next((place for place, rule in RANK.items() if re.match(rule, line)), 0) for line in touched), default=2)

def money(files):
    return rank(files) == 0

def changes(git, head="HEAD"):
    paths = git("diff", "--name-status", "--no-renames", "-z", f"origin/main...{head}").split("\0")
    return [{"status": {"A": "added", "D": "removed"}.get(kind, "modified"), "filename": path}
            for kind, path in zip(paths[::2], paths[1::2])]

def preferred(names):
    # 推送者始终是大将军 App。只认主线之外每一条提交的原作者，不能证明是单家写的就只让御史审。
    if not (authors := set(names)): raise ValueError("缺提交作者")
    return "codex" if authors == {AUTHORS["claude"]} else "claude" if authors == {AUTHORS["codex"]} else "yushi"

class Down(set):
    def __init__(self, down, state):
        super().__init__(down)
        try: self.routes = json.loads((state/"online/审者.json").read_bytes())
        except FileNotFoundError: self.routes = {}

def reviewer(first, down, number=None, head=None):
    # first 表示按全部提交作者排除自审后的可选人。大将军独写时优先御史。
    if len(down) >= 2: return None
    route = getattr(down, "routes", {}).get(str(number))
    if route and route[0] == head:
        if route[1] is None: return "yushi" if "yushi" not in down else None
        if route[1] == "yushi" and first != "claude": first = "yushi"
    choices = ("yushi", "claude") if first == "claude" else (first, "yushi")
    return next((who for who in choices if who not in down), None)

def author(pr, head, commits):
    # 分页期间换头、接口截断或缺页，都不能从部分作者里选出审者。
    if pr["head"]["sha"] != head or not trusted(pr): return None
    if not commits or commits[-1]["sha"] != head or not len(commits) == len({c["sha"] for c in commits}) == pr["commits"]: raise ValueError("提交没取全")
    return preferred(c["commit"]["author"]["name"] for c in commits)

def report(box, number):
    return next((p for d in ("待判", "活") for p in (box/d).glob(f"审-{number}-*.json")), None)

def details(query, before):
    # 忙时逐项读 PR 会拖过整轮。按号合读数量和来源，不省前后两次名单和逐头检查。
    numbers = list(before)
    for start in range(0, len(numbers), 25):
        batch = numbers[start:start+25]
        fields = """{number headRefOid isDraft state baseRefName author{login __typename}
                     headRepository{id} baseRepository{id} changedFiles commits(first:1){totalCount}}"""
        body = " ".join(f"p{int(n)}:pullRequest(number:{int(n)}){fields}" for n in batch)
        reply = query('{repository(owner:"mingshan-quant",name:"trader"){' + body + '}}')
        if reply.get("errors"): raise ValueError("PR 没读全")
        for n in batch:
            row = reply["data"]["repository"][f"p{n}"]
            actor = row["author"]
            name = actor["login"]
            if actor["__typename"] == "Bot": name = name.removesuffix("[bot]")+"[bot]"
            elif actor["__typename"] != "User": raise ValueError("PR 来源不明")
            yield n, {"number":row["number"], "head":{"sha":row["headRefOid"], "repo":row["headRepository"]},
                      "state":row["state"].lower(), "base":{"ref":row["baseRefName"], "repo":row["baseRepository"]},
                      "user":{"login":name}, "draft":row["isDraft"], "changed_files":row["changedFiles"],
                      "commits":row["commits"]["totalCount"]}

def serve(call, *, query=None, publish=None, taken=(), vetoes=None, down=(), blocked=lambda n, h: False, halt=False):
    """打印 [[优先级, PR 号, 头提交, 首选审者], …]。每分钟入口另收同一批头的文件、反例、红单和入队候选。"""
    jobs, held, waiting, repairs, ready, sent = [], {}, [], [], [], []
    before = opened(call)
    verify = []
    for number, (head, draft) in before.items():
        files = pages(call, f"pulls/{number}/files?", 100)
        place = rank(files)
        active = bool(files) and not (draft or halt and place)
        (ci, vote), going, when = lights(call, head, details=True) if active else ((None, None), False, "")
        audit = going and ci in (None, "success") and vote not in ("success", "failure")
        wait = active and blocked(number, head)
        commits = pages(call, f"pulls/{number}/commits?", 100) if audit or wait else []
        # 不保留所有文件的 patch 正文，整份名单核完之前不交付任何任务。
        names = held[str(number)] = sorted({name for f in files for name in paths(f)})
        if not all(names) or len(files) != len({f["filename"] for f in files}): raise ValueError("文件没取全")
        verify.append((number, len(files), place, audit, wait, commits))
        why = (vetoes or {}).get((str(number), head))
        if ci == vote == "success" and not (wait or why) and len(down) < 2: ready.append([when, number, head, any(LIVE.match(n) for n in names)])
        # 只认实领，名单里出现过、起过进程都不能代替领写。先判完同一头的反例再交修。
        if repair(number, head) in taken: sent.append([number, head])
        elif active and not wait and ("failure" in (ci, vote) or vote == "success" and why) and not set(AUTHORS) <= set(down):
            repairs.append([number, head, why or ("独审否决" if vote == "failure" else "CI 红")])
    bulk = dict(details(query, before)) if query and len(before) >= 10 else {}
    for number, count, place, audit, wait, commits in verify:
        # 文件按 PR 号分页。头或来源变了、改名少读一边，都不能把占着的文件放给别人。停派也保留占用。
        head, draft = before[number]
        pr = bulk[number] if bulk else call(f"pulls/{number}")
        if not trusted(pr, True) or pr["head"]["sha"] != head or pr["draft"] is not draft or pr["number"] != number: raise ValueError("PR 已变")
        if count != pr["changed_files"]: raise ValueError("文件没取全")
        if audit or wait:
            first = author(pr, head, commits)
            if audit: jobs.append([place, number, head, first])
            if wait: waiting.append([number, head, reviewer(first, down)])
    now = opened(call)
    if publish:
        if now != before: raise ValueError("PR 名单已变")
        publish({"占用": held, "待判": waiting, "待修": repairs, "已派": sent, "双绿": [r[1:] for r in sorted(ready)]})
    print(json.dumps(sorted(job for job in jobs if now.get(job[1]) == (job[2], False))))
    return {n: head for n, (head, _) in now.items()}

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
    """只给从 main 顺次自动合出的双绿头补发。前一份被否决或还有反例，后面也不补。"""
    waiting = {ref["object"]["sha"]: int(name[1]) for ref in call(f"git/matching-refs/{QUEUE}")
               if (name := re.match(r"pr-(\d+)-", ref["ref"].partition(QUEUE)[2]))}
    if not waiting: return []
    heads, sure, done = opened(call), {call("commits/main")["sha"]: ()}, []
    commits = {sha: [parent["sha"] for parent in call(f"commits/{sha}")["parents"]] for sha in waiting}
    while ready := [sha for sha, up in commits.items() if len(up) == 2 and up[0] in sure]:
        for sha in ready:
            (base, head), number = commits.pop(sha), waiting[sha]
            if heads.get(number) != (head, False): continue
            passed = lights(call, head) == ("success", "success")
            ci, vote = lights(call, sha)
            if vote == "failure" or not plain(sha, [base, head]): continue
            chain = sure[base] + ((number, head),)
            if held := next((job for job in chain if blocked(*job)), None):
                if withdraw and (held[0] != number or vote == "success"): withdraw(*held)
                continue
            if ci != "success" or not passed: continue
            sure[sha] = chain
            if vote == "success": continue
            call("check-runs", "POST", {"name": "junshi-shencha", "head_sha": sha, "status": "completed", "conclusion": "success",
                                        "output": {"title": f"PR #{number} 通过", "summary": f"合并队列。{head} 审过，这里只是和主线合在一起，沿用那次的结论。"}}, (201,))
            done.append(number)
    return done


def public_reason(text):
    # 只传事先写定的原因，不能把服务器的原话、路径或账号抄上看板。
    return text if text in {
        "没有独审的原结论，不代签", "PR 换了头、关了，或来源不对，不发", "不归这家审，等独审",
        "这个头已有实跑否决，等修正后再审", "这个头提交已有相反的结论，不盖掉", "ci 没过，不发",
        "没读回军师的 App 发在这个头提交上的同一个结论，待核", "缺提交作者", "提交没取全",
        *(f"{who}写过，不能自审" for who in NAMES.values()), *(f"缺这个头的{who}实跑回执" for who in NAMES.values()),
        "本机权限不足", "请求超时", "连接失败", "本机文件缺失", "回复格式不对"
    } or re.fullmatch(r"GitHub HTTP [45][0-9]{2}", text) else ""


def send(call, number, head, light, why, *, records, down):
    word = {"success": "通过", "failure": "否决"}[light]
    if not why.strip(): raise ValueError("没有独审的原结论，不代签")
    ci, old = lights(call, head)
    if opened(call).get(int(number)) != (head, False): raise ValueError("PR 换了头、关了，或来源不对，不发")
    client = next((k for k, prefix in PREFIX.items() if prefix and why.startswith(prefix)), "claude")
    who, prefix = NAMES[client], PREFIX[client]
    commits = pages(call, f"pulls/{number}/commits?", 100)
    if not (first := author(call(f"pulls/{number}"), head, commits)): raise ValueError("PR 换了头、关了，或来源不对，不发")
    if client != first and client != "yushi": raise ValueError(f"{who}写过，不能自审")
    if client != reviewer(first, down, number, head): raise ValueError("不归这家审，等独审")
    if [f"实跑-{who}", number, head, light, why] not in records: raise ValueError(f"缺这个头的{who}实跑回执")
    # 等 CI 时换人，不能把这一头已经实跑出的否决盖掉。写手修完提交新头再审。
    if light == "success" and any(r[0] in ("实跑-" + NAMES[first], "实跑-御史") and r[1:4] == [number, head, "failure"] for r in records):
        raise ValueError("这个头已有实跑否决，等修正后再审")
    if old == light: return False  # 上次发到了，只是没收到回执
    if old in ("success", "failure"): raise ValueError("这个头提交已有相反的结论，不盖掉")
    if ci is None: raise Early("ci 还没出结果，先不发")
    if ci != "success": raise ValueError("ci 没过，不发")
    # 仓库是公开的，原话里可能有没修好的弱点，程序分不出来，所以一句不带。
    tail = "理由在本机的审查记录里，不公开。"
    if light == "failure":
        mark = re.match(r"\s*【否决类别：([^】]*)】", why.removeprefix(prefix))
        picked = set(mark[1].split("、")) if mark else set()
        if picked and picked <= set(KINDS): tail = f"否决理由：{'、'.join(kind for kind in KINDS if kind in picked)}。细节在本机的审查记录里，不公开。"
        else: tail = f"{who}没按格式选否决类别。" + tail
    lost = None
    try: call("check-runs", "POST", {"name": "junshi-shencha", "head_sha": head, "status": "completed", "conclusion": light,
                                     "output": {"title": f"PR #{number} {word}", "summary": f"{who}的独审结论。" + tail}}, (201,))
    except Exception as exc: lost = exc  # 回执丢了不等于没发到，不重发，去读
    ci, seen = lights(call, head)
    if seen != light: raise ValueError("没读回军师的 App 发在这个头提交上的同一个结论，待核") from lost
    return ci == light == "success"

if __name__ == "__main__": sys.exit(serve.__doc__)
