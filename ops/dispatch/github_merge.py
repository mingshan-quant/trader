"""核对已准入且发出前未合并的同仓 PR。结果不能用于授权或重发。"""

from datetime import datetime
import hashlib
from http.client import HTTPSConnection, HTTPException
import json
from pathlib import Path
import re
import time

from ops.board import replace_file
from . import Action, _identifier

_REPO = "mingshan-quant/trader"
_REPO_ID = 1500510868
_MERGER = 371044700
_SHA = r"[0-9a-f]{40}"
_KEY = re.compile(rf"ghmerge\.open\.v2\.([1-9][0-9]{{0,8}})\.({_SHA})\.({_SHA})")
_LIMIT = 512 * 1024
_FIELDS = frozenset("number user id type head base repo full_name ref sha object tree parents "
                    "state merged merged_at merged_by merge_commit_sha".split())


def _check(value):
    if not value:
        raise ValueError("合并结果未核准")


def _bot(user):
    return type(user["id"]) is int and user["id"] == _MERGER and user["type"] == "Bot"


def _identity(pr, number, head):
    _check(_bot(pr["user"]) and type(pr["number"]) is int and pr["number"] == number)
    for side in ("base", "head"):
        repo = pr[side]["repo"]
        _check(type(repo["id"]) is int and repo["id"] == _REPO_ID and repo["full_name"] == _REPO)
    _check(pr["base"]["ref"] == "main" and pr["head"]["sha"] == head)


def merge_key(pr, *, number, base, head):
    """已通过合并门禁的发送方用同次受信 GET 结果生成 ctx.remote 的稳定操作号。"""
    key = f"ghmerge.open.v2.{number}.{base}.{head}"
    _check(type(number) is int and _KEY.fullmatch(key) and base != head)
    _identity(pr, number, head)
    _check(pr["base"]["sha"] == base and pr["state"] == "open" and pr["merged"] is False
           and pr["merged_at"] is None and pr["merged_by"] is None)
    return key


def intent(action):
    _check(type(action) is Action and type(action.id) is int and action.id > 0
           and action.target == "github" and _identifier(action.round_id))
    key = _KEY.fullmatch(action.key)
    _check(key and key[2] != key[3] and (action.proof in ("", "unconfirmed")
                                        or re.fullmatch(_SHA, action.proof)))
    return int(key[1]), key[2], key[3]


def _secondary_limit(response):
    # 只识别平台固定错误前缀。未知或不完整的 403 仍然封锁，不保存返回内容。
    from .receipts import _unique
    raw = response.read(4097)
    _check(len(raw) <= 4096)
    message = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)["message"]
    return isinstance(message, str) and message.startswith("You have exceeded a secondary rate limit.")


def _budget(response, pause, previous):
    wait = response.getheader("Retry-After", "")
    left = response.getheader("X-RateLimit-Remaining", "")
    reset = response.getheader("X-RateLimit-Reset", "")
    backoff = 0
    if response.status in (401, 403, 429, 451):
        replace_file(pause, "blocked")
        _check(response.status in (403, 429))
        if not wait and left != "0":
            _check(response.status == 429 or _secondary_limit(response))
            backoff = min(3600, max(60, previous * 2))
    elif response.status == 200:
        _check(left.isdecimal() and reset.isdecimal())
    else:
        _check(wait.isdecimal() or left == "0")
    now = int(time.time())
    _check(not wait or wait.isdecimal())
    due = now + int(wait or backoff) + 1 if wait or backoff else 0
    if left.isdecimal() and int(left) <= 2 and (reset or left == "0" or not backoff):
        _check(int(reset) >= now)
        due = max(due, int(reset) + 1)
    replace_file(pause, f"{due}:{backoff}" if backoff else str(due))
    _check(response.status == 200)


def begin_read(pause, root):
    from .receipts import _read_local
    due = _read_local(pause.parent, root, pause.name, optional=True)
    previous = 0
    if due is not None:
        _check(re.fullmatch(rb"[0-9]+(?::[0-9]+)?", due))
        deadline, _, delay = due.partition(b":")
        _check(int(deadline) <= time.time())
        previous = int(delay or 0)
    # 仅断线或中断且未收到预算头时暂缓。成功后立即按 GitHub 实际余量更新。
    replace_file(pause, str(int(time.time()) + 60))
    return previous


def _get(path, requests, pause, root):
    from .receipts import _unique
    previous = begin_read(pause, root)
    conn = HTTPSConnection("api.github.com", timeout=5)
    try:
        conn.request("GET", "/repos/" + _REPO + path, headers={
            "User-Agent": "mingshan-merge-receipt", "Cache-Control": "no-cache",
            "Accept": "application/vnd.github+json"})
        response = conn.getresponse()
        _budget(response, pause, previous)
        tag = response.getheader("X-GitHub-Request-Id")
        _check(tag and tag not in requests)
        requests.add(tag)
        raw = response.read(_LIMIT + 1)
        _check(len(raw) <= _LIMIT)
        return json.loads(raw.decode("utf-8"), object_pairs_hook=lambda pairs:
                          {k: v for k, v in _unique(pairs).items() if k in _FIELDS})
    finally:
        conn.close()


def _parents(row):
    parents = [p["sha"] for p in row["parents"]]
    _check(len(parents) in (1, 2) and all(re.fullmatch(_SHA, p) for p in parents)
           and len(set([row["sha"], *parents])) == len(parents) + 1)
    return parents


def merged_commit(get, number, base, head, *, expected=None):
    """查询同仓已合并 PR。压缩合并另核受审树与唯一基线。"""
    pr = get(f"/pulls/{number}")
    _identity(pr, number, head)
    _check(pr["state"] == "closed" and pr["merged"] is True
           and datetime.fromisoformat(pr["merged_at"]).tzinfo is not None and _bot(pr["merged_by"]))
    sha = pr["merge_commit_sha"]
    _check(re.fullmatch(_SHA, sha))
    _check(expected is None or expected == sha)
    commit = get("/git/commits/" + sha)
    _check(commit["sha"] == sha)
    parents = _parents(commit)
    if parents == [base]:
        _check(sha != head and pr["base"]["sha"] == base)
        reviewed = get("/git/commits/" + head)
        tree = reviewed["tree"]["sha"]
        _check(reviewed["sha"] == head and re.fullmatch(_SHA, tree)
               and commit["tree"]["sha"] == tree)
    else:
        _check(parents == [base, head])
    return commit


def _landed(get, number, base, head):
    sha = merged_commit(get, number, base, head)["sha"]
    ref = get("/git/ref/heads/main")
    tip = ref["object"]["sha"]
    _check(ref["ref"] == "refs/heads/main" and ref["object"]["type"] == "commit"
           and re.fullmatch(_SHA, tip))
    return sha, tip


def _first_parent(get, path, root, sha, tip, base, head):
    """提交列表可交错包含第二父旁支。每次只沿已知 SHA 的第一父提交前进。"""
    from .receipts import _read_local

    def record(cursor):
        scope = f"{path.name} {sha} {tip} {cursor}"
        return cursor + " " + hashlib.sha256(scope.encode()).hexdigest()

    saved = _read_local(path.parent, root, path.name, optional=True)
    cursor = tip
    if saved:
        part = saved.decode("ascii")[:40]
        if re.fullmatch(_SHA, part) and saved == record(part).encode() and part != sha:
            cursor = part
    seen = {base, head}
    for _ in range(3):
        _check(cursor not in seen)
        rows = get(f"/commits?sha={cursor}&per_page=20")
        _check(type(rows) is list and 0 < len(rows) <= 20)
        page = {row["sha"]: row for row in rows}
        _check(len(page) == len(rows) and cursor in page)
        while cursor in page:
            _check(cursor not in seen)
            seen.add(cursor)
            cursor = _parents(page[cursor])[0]
            if cursor == sha:
                return
        _check(cursor not in seen)
        replace_file(path, record(cursor))
    raise ValueError("第一父链尚未核对完毕")


def read_merge(action, *, directory, root, twice):
    """只确认结果存在，不推断由哪一轮合并。不把游标或投影当作终态。"""
    from .receipts import Readback, _index
    args = intent(action)
    pause = Path(directory) / ".github-merge-next"
    path = Path(directory) / (".github-chain-" + _index(action))
    requests = set()

    def get(url):
        return _get(url, requests, pause, root)

    try:
        sha, tip = _landed(get, *args)
        _check(action.proof in ("", "unconfirmed", sha))
        if tip != sha:
            _first_parent(get, path, root, sha, tip, *args[1:])
        if twice:
            _check(_landed(get, *args) == (sha, tip))
    except (HTTPException, KeyError, AttributeError, OverflowError):
        raise ValueError("合并回执不全") from None
    path.unlink(missing_ok=True)
    return Readback(action.id, action.round_id, action.target, action.key, "applied", sha, True)
