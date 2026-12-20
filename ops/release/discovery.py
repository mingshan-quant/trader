"""只读发现已由外部核准的 main 清单。不决定上线、不更新本机锚点。"""

import base64
from dataclasses import dataclass
import hashlib
from http.client import HTTPSConnection, HTTPException
import json
import re
from pathlib import Path

from ops.review.gate import REPO, REPO_ID
from . import Hold, Manifest
from .declared import _unique, decode


@dataclass(frozen=True)
class Approved:
    main: str
    base: str
    head: str
    tree: str
    blob: str
    digest: str
    release_key: str | None = None
    squash_pr: int | None = None


@dataclass(frozen=True)
class Discovery:
    approved: Approved
    raw: bytes
    release: Manifest | None


def _require(ok):
    if not ok:
        raise Hold("公开清单未核准，保留当前状态")


def _oid(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{40}", value) is not None


def _object(kind, raw):
    # 重建 Git 对象编号。独立登记的 SHA-256 另比对清单原始字节。
    header = f"{kind} {len(raw)}\0".encode()
    return hashlib.sha1(header + raw, usedforsecurity=False).hexdigest()


def _metadata(pairs):
    # 只消费结构与内容寻址字段。剔除提交说明、作者及其他不需要的文本。
    keys = {"number", "user", "head", "base", "repo", "state", "merged", "merged_at",
            "merged_by", "merge_commit_sha", "id", "full_name", "private", "default_branch", "ref", "object", "type",
            "sha", "tree", "parents", "truncated", "path", "mode", "size", "encoding", "content"}
    return {k: v for k, v in _unique(pairs).items() if k in keys}


def _get(endpoint, seen, required, pause=None):
    if pause is not None:
        from ops.dispatch.github_merge import begin_read, _budget

        previous = begin_read(pause, Path(__file__).resolve().parents[2])
    conn = HTTPSConnection("api.github.com", timeout=8)
    try:
        conn.request("GET", "/repos/" + REPO + endpoint, headers={
            "User-Agent": "mingshan-manifest-read", "Accept": "application/vnd.github+json",
            "Cache-Control": "no-cache"})
        response = conn.getresponse()
        if pause is not None:
            _budget(response, pause, previous)
        tag = response.getheader("X-GitHub-Request-Id")
        left = response.getheader("X-RateLimit-Remaining", "")
        _require(response.status == 200 and tag and tag not in seen
                 and not response.getheader("Retry-After") and left.isdecimal()
                 and int(left) >= required - len(seen) - 1)
        seen.add(tag)
        raw = response.read(524289)
        _require(len(raw) <= 524288)
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_metadata)
    finally:
        conn.close()


def _entry(get, tree, segment, wanted):
    data = get("/git/trees/" + tree)
    _require(data["sha"] == tree and data["truncated"] is False and type(data["tree"]) is list)
    entries = {}
    for entry in data["tree"]:
        name, oid, mode = entry["path"], entry["sha"], entry["mode"]
        typ = {"040000":"tree", "100644":"blob", "100755":"blob",
               "120000":"blob", "160000":"commit"}.get(mode)
        _require(typ and entry["type"] == typ and _oid(oid) and type(name) is str
                 and name not in ("", ".", "..") and "/" not in name and "\0" not in name
                 and name not in entries)
        path = name.encode("utf-8")
        sort_key = path + (b"/" if typ == "tree" else b"")
        raw = mode.lstrip("0").encode() + b" " + path + b"\0" + bytes.fromhex(oid)
        entries[name] = (sort_key, raw, mode, oid)
    body = b"".join(item[1] for item in sorted(entries.values()))
    _require(_object("tree", body) == tree and entries[segment][2] == wanted)
    return entries[segment][3]


def discover(approved: Approved, *, accepted_main: str,
             reviewed_between: tuple[str | Approved, ...] = (), pause: Path | None = None) -> Discovery:
    """锚点来自受保护的最后核准记录。跨多次更新时由持有者提供已核准的中间提交。"""
    try:
        _require(type(approved) is Approved and type(reviewed_between) is tuple)
        a = approved
        # 裸 SHA 只能代表原有双父桥。单父落点另需已批准的 PR、头提交及树。
        _require(all(type(v) is str or (type(v) is Approved and v.squash_pr is not None)
                     for v in reviewed_between))
        pins = {}
        for pin in (*reviewed_between, a):
            if type(pin) is Approved and pin.squash_pr is not None:
                _require(type(pin.squash_pr) is int and 0 < pin.squash_pr < 10**9
                         and all(_oid(s) for s in (pin.main, pin.head, pin.base, pin.tree))
                         and len({pin.main, pin.head, pin.base}) == 3)
                pins[pin.main] = pin
        bridge = tuple(v.main if type(v) is Approved else v for v in reviewed_between)
        chain = (accepted_main, *bridge, a.main)
        _require(all(_oid(s) for s in (*chain, a.head, a.base, a.tree, a.blob))
                 and len({a.main, a.head, a.base}) == 3 and re.fullmatch("[0-9a-f]{64}", a.digest))
        _require(a.release_key is None or re.fullmatch("[0-9a-f]{64}", a.release_key))
        if a.main == accepted_main:
            _require(not reviewed_between)
        else:
            _require(len(set(chain)) == len(chain) and chain[-2] == a.base)
        seen = set()

        def get(endpoint):
            required = 8 + len(bridge) + 2 * len(pins)
            if pause is None:
                return _get(endpoint, seen, required)
            return _get(endpoint, seen, required, pause)

        def verify_tip():
            ref = get("/git/ref/heads/main")
            _require(ref["ref"] == "refs/heads/main" and ref["object"]["type"] == "commit"
                     and ref["object"]["sha"] == a.main)

        repo = get("")
        _require(type(repo["id"]) is int and repo["id"] == REPO_ID and repo["full_name"] == REPO
                 and repo["private"] is False and repo["default_branch"] == "main")
        verify_tip()
        # 仅请求事先核准的提交号，不按外部文本、链接或未知父提交扩展查询。
        for prev, current in zip(chain, chain[1:]):
            if current in pins:
                from ops.dispatch.github_merge import merged_commit

                pin = pins[current]
                _require(prev == pin.base or current == accepted_main == a.main)
                commit = merged_commit(get, pin.squash_pr, pin.base, pin.head, expected=current)
                _require(commit["sha"] == current and commit["tree"]["sha"] == pin.tree
                         and [row["sha"] for row in commit["parents"]] == [pin.base])
                continue
            commit = get("/git/commits/" + current)
            parents = [row["sha"] for row in commit["parents"]]
            _require(commit["sha"] == current and len(parents) == 2
                     and all(_oid(s) for s in parents) and len(set([current, *parents])) == 3)
            if current == a.main:
                _require(parents == [a.base, a.head] and commit["tree"]["sha"] == a.tree)
            else:
                _require(parents[0] == prev)
        ops = _entry(get, a.tree, "ops", "040000")
        release = _entry(get, ops, "release", "040000")
        _require(_entry(get, release, "desired.json", "100644") == a.blob)
        obj = get("/git/blobs/" + a.blob)
        _require(obj["sha"] == a.blob and obj["encoding"] == "base64"
                 and type(obj["size"]) is int and 0 < obj["size"] <= 8192)
        content = obj["content"].replace("\n", "").replace("\r", "").encode("ascii")
        raw = base64.b64decode(content, validate=True)
        _require(base64.b64encode(raw) == content and len(raw) == obj["size"]
                 and _object("blob", raw) == a.blob and hashlib.sha256(raw).hexdigest() == a.digest)
        version = decode(raw)
        _require((version.key if version else None) == a.release_key)
        verify_tip()
        return Discovery(a, raw, version)
    except (OSError, HTTPException, KeyError, TypeError, AttributeError, ValueError,
            RecursionError, OverflowError):
        raise Hold("公开清单读取未完成，保留当前状态") from None


def observe(source, *, pause=None):
    """从受信文件读一次核准链。只报告 GitHub 的目标状态，不写入部署状态。"""
    try:
        _require(source is not None)
        data = json.load(source, object_pairs_hook=_unique)
        _require(type(data) is dict and set(data) == {"approved", "accepted_main", "reviewed_between"}
                 and type(data["reviewed_between"]) is list)
        pin = Approved(**data["approved"])
        bridge = tuple(Approved(**item) if isinstance(item, dict) else item
                       for item in data["reviewed_between"])
        result = discover(pin, accepted_main=data["accepted_main"], reviewed_between=bridge, pause=pause)
    except (Hold, OSError, TypeError, ValueError, RecursionError):
        return {"status": "unconfirmed"}
    return {"status": "matched", "main": pin.main, "digest": pin.digest,
            "enabled": result.release is not None, "release_key": pin.release_key}


if __name__ == "__main__":
    import os
    import sys

    state = os.environ.get("STATE_DIRECTORY")
    pause = Path(state) / "github.pause" if state else None
    receipt = observe(sys.stdin.buffer if sys.stdin is not None else None, pause=pause)
    print(json.dumps(receipt, sort_keys=True))
    sys.exit(0 if receipt["status"] == "matched" else 1)
