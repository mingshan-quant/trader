"""公开清单发现的离线反例。仅使用合成响应，不访问外网、交易或部署入口。"""
import base64
from copy import deepcopy
from io import BytesIO
from dataclasses import asdict, replace
import hashlib
import json
import unittest
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ops.release import Hold, Manifest, discovery as d


MAIN, BASE, HEAD, PREV, OTHER = (v * 40 for v in "abcde")
REF = "/git/ref/heads/main"
COMMIT = "/git/commits/" + MAIN
RAW = b'{"schema":1,"enabled":false,"release":null}\n'


def oid(typ, raw):
    header = typ.encode() + b" " + str(len(raw)).encode() + b"\0"
    return hashlib.sha1(header + raw, usedforsecurity=False).hexdigest()


def sample(raw=RAW, mode="100644"):
    blob = oid("blob", raw)
    data = {"":dict(id=1500510868, full_name="mingshan-quant/trader", default_branch="main",
                    private=False, description="忽略外部说明"),
            REF:dict(ref="refs/heads/main", object=dict(type="commit", sha=MAIN)),
            "/git/blobs/"+blob:dict(sha=blob, content=base64.encodebytes(raw).decode(),
                                    size=len(raw), encoding="base64")}
    tree = blob
    for name, bits in (("desired.json", mode), ("release", "040000"), ("ops", "040000")):
        child = tree
        raw_entry = (bits.lstrip("0") + " " + name).encode() + b"\0" + bytes.fromhex(child)
        tree = oid("tree", raw_entry)
        data["/git/trees/"+tree] = dict(sha=tree, truncated=False, tree=[
            dict(mode=bits, path=name, type="tree" if bits=="040000" else "blob", sha=child)])
    data[COMMIT] = dict(sha=MAIN, tree=dict(sha=tree), parents=[dict(sha=BASE), dict(sha=HEAD)])
    data["/git/commits/"+BASE] = dict(sha=BASE, parents=[dict(sha=PREV), dict(sha=OTHER)])
    pin = d.Approved(MAIN, BASE, HEAD, tree, blob, hashlib.sha256(raw).hexdigest())
    return pin, data


class Discovery(unittest.TestCase):
    def setUp(self):
        self.pin, self.data = sample()
        self.routes, self.headers, self.status = [], {}, 200
        self.drift = False
        self.enterContext(patch.object(d, "HTTPSConnection", self.connect))

    def connect(self, host, timeout):
        self.assertEqual(host, "api.github.com")
        self.assertGreater(timeout, 0)
        return self

    def request(self, method, path, headers):
        self.assertEqual(method, "GET")
        self.assertEqual(set(headers), {"User-Agent", "Accept", "Cache-Control"})
        prefix = "/repos/mingshan-quant/trader"
        self.assertTrue(path.startswith(prefix))
        self.routes.append(path[len(prefix):])

    def getresponse(self):
        return self

    def getheader(self, header, default=None):
        return self.headers.get(header, {"X-GitHub-Request-Id":str(len(self.routes)),
                                         "X-RateLimit-Remaining":"45"}.get(header, default))

    def read(self, cap):
        self.assertEqual(cap, 524289)
        endpoint = self.routes[-1]
        if self.drift and endpoint == REF and self.routes.count(REF) > 1:
            return json.dumps(dict(ref="refs/heads/main", object=dict(type="commit", sha=OTHER))).encode()
        obj = self.data[endpoint]
        if isinstance(obj, BaseException):
            raise obj
        return obj if type(obj) is bytes else json.dumps(obj).encode()

    def close(self):
        pass

    def test_fixed_raw_and_repeated_anchor(self):
        self.assertEqual(d.discover(self.pin, accepted_main=BASE), d.Discovery(self.pin, RAW, None))
        self.assertEqual(len(self.routes), 8)
        self.assertEqual(d.discover(self.pin, accepted_main=MAIN).raw, RAW)

    def test_intervening_merge_first_parent_only(self):
        self.assertEqual(d.discover(self.pin, accepted_main=PREV, reviewed_between=(BASE,)).raw, RAW)
        self.data["/git/commits/"+BASE]["parents"].reverse()
        with self.assertRaises(Hold):
            d.discover(self.pin, accepted_main=PREV, reviewed_between=(BASE,))

    def squash(self, pin):
        bot = dict(id=371044700, type="Bot")
        repo = dict(id=1500510868, full_name="mingshan-quant/trader")
        self.data["/pulls/25"] = dict(
            number=25, state="closed", merged=True, merge_commit_sha=pin.main,
            merged_by=bot, user=bot, merged_at="2026-12-20T00:00:00Z",
            base=dict(repo=repo, ref="main", sha=pin.base), head=dict(repo=repo, sha=pin.head))
        self.data["/git/commits/"+pin.main] = dict(
            sha=pin.main, parents=[dict(sha=pin.base)], tree=dict(sha=pin.tree))
        self.data["/git/commits/"+pin.head] = dict(sha=pin.head, tree=dict(sha=pin.tree))
        return replace(pin, squash_pr=25)

    def test_squash_binds_approved_tree_pr_and_main(self):
        pin = self.squash(self.pin)
        for floor in (BASE, MAIN):
            self.assertEqual(d.discover(pin, accepted_main=floor).raw, RAW)
        with self.assertRaises(Hold):
            d.discover(self.pin, accepted_main=BASE)
        self.data["/git/commits/"+HEAD]["tree"]["sha"] = OTHER
        with self.assertRaises(Hold):
            d.discover(pin, accepted_main=BASE)
        self.data["/pulls/25"]["merge_commit_sha"] = OTHER
        with self.assertRaises(Hold):
            d.discover(pin, accepted_main=BASE)
        self.assertNotIn("/git/commits/"+OTHER, self.routes)

    def test_intermediate_squash_requires_approval(self):
        bridge = self.squash(replace(self.pin, main=BASE, base=PREV, head=OTHER))
        with self.assertRaises(Hold):
            d.discover(self.pin, accepted_main=PREV, reviewed_between=(BASE,))
        self.assertEqual(d.discover(self.pin, accepted_main=PREV, reviewed_between=(bridge,)).raw, RAW)
        self.data["/pulls/25"]["merged"] = False
        with self.assertRaises(Hold):
            d.discover(self.pin, accepted_main=PREV, reviewed_between=(bridge,))

    def test_observe_from_reviewed_file(self):
        bridge = self.squash(replace(self.pin, main=BASE, base=PREV, head=OTHER))
        data = dict(approved=asdict(self.pin), accepted_main=PREV, reviewed_between=[asdict(bridge)])
        self.assertEqual(d.observe(BytesIO(json.dumps(data).encode())), dict(
            status="matched", main=MAIN, digest=self.pin.digest, enabled=False, release_key=None))
        self.data[REF]["object"]["sha"] = OTHER
        self.assertEqual(d.observe(BytesIO(json.dumps(data).encode())), {"status": "unconfirmed"})

    def test_observe_no_receipt_for_invalid_local_authority(self):
        data = dict(approved=asdict(self.pin), accepted_main=BASE, reviewed_between=[])
        raw = json.dumps(data).encode()
        for bad in (b"", b"null", raw[:-1], raw[:-1] + b', "approved": {}}',
                    json.dumps(dict(data, reviewed_between="")).encode(),
                    json.dumps(dict(data, approved=dict(data["approved"], extra=1))).encode()):
            self.assertEqual(d.observe(BytesIO(bad)), {"status": "unconfirmed"})
        self.assertEqual(self.routes, [])
        self.status = 429
        self.assertEqual(d.observe(BytesIO(raw)), {"status": "unconfirmed"})
        self.assertEqual(self.routes, [""])

    def test_timer_retains_retry_after_and_rejection_across_calls(self):
        raw = json.dumps(dict(approved=asdict(self.pin), accepted_main=BASE,
                              reviewed_between=[])).encode()
        for code, headers in ((429, {"Retry-After": "3600"}), (401, {})):
            with self.subTest(code=code), TemporaryDirectory() as folder:
                marker = Path(folder).resolve() / "github.pause"
                self.status, self.headers = code, headers
                self.routes.clear()
                self.assertEqual(d.observe(BytesIO(raw), pause=marker), {"status": "unconfirmed"})
                self.status, self.headers = 200, {"X-RateLimit-Reset": "4102444800"}
                self.assertEqual(d.observe(BytesIO(raw), pause=marker), {"status": "unconfirmed"})
                self.assertEqual(self.routes, [""])
                if code == 429:
                    self.assertTrue(marker.read_text().isdigit())
                    with patch("ops.dispatch.github_merge.time.time", return_value=int(marker.read_text())+1):
                        self.assertEqual(d.observe(BytesIO(raw), pause=marker)["status"], "matched")
                else:
                    self.assertEqual(marker.read_text(), "blocked")

    def test_command_empty_input_returns_failure(self):
        result = subprocess.run([sys.executable, "-B", "-m", "ops.release.discovery"],
                                input=b"", capture_output=True, check=False)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout), {"status": "unconfirmed"})
        self.assertFalse(result.stderr)

    def test_rollback_gaps_and_cycles_rejected_before_reading(self):
        for floor, bridge in ((OTHER, ()), (PREV, ()), (MAIN, (BASE,)), (BASE, (BASE,))):
            with self.subTest(floor=floor), self.assertRaises(Hold):
                d.discover(self.pin, accepted_main=floor, reviewed_between=bridge)
        self.assertEqual(self.routes, [])

    def test_repository_tip_and_reviewed_commit_must_all_match(self):
        for route, key, val in [
                ("", "id", 2), ("", "private", 0), ("", "full_name", "other/source"),
                ("", "default_branch", "other"), (REF, "ref", "refs/tags/main"),
                (REF, "object", dict(type="commit", sha=OTHER)), (COMMIT, "sha", OTHER),
                (COMMIT, "parents", [dict(sha=HEAD),dict(sha=BASE)]),
                (COMMIT, "parents", [dict(sha=BASE),dict(sha=OTHER)]),
                (COMMIT, "tree", dict(sha=OTHER))]:
            with self.subTest(route=route, key=key), self.assertRaises(Hold):
                self.pin, self.data = sample()
                self.data[route][key] = val
                d.discover(self.pin, accepted_main=BASE)
        self.assertFalse(any("blobs" in s for s in self.routes))

    def test_main_changed_during_read(self):
        self.drift = True
        with self.assertRaises(Hold):
            d.discover(self.pin, accepted_main=MAIN)
        self.assertEqual(self.routes[-1], REF)

    def test_tree_must_be_complete_recomputed_and_regular(self):
        for change in ("duplicate", "truncated", "path", "child", "mode", "target"):
            with self.subTest(change=change), self.assertRaises(Hold):
                self.pin, self.data = sample(mode="120000" if change=="target" else "100644")
                root = self.data["/git/trees/"+self.pin.tree]
                row = root["tree"][0]
                if change=="duplicate":
                    root["tree"].append(deepcopy(row))
                elif change=="truncated":
                    root["truncated"] = True
                elif change=="child":
                    row["sha"] = OTHER
                elif change=="path":
                    row["path"] = "../ops"
                elif change=="mode":
                    row["mode"] = "100644"
                d.discover(self.pin, accepted_main=BASE)
        self.assertFalse(any("blobs" in s for s in self.routes))

    def test_blob_identifiers_and_raw_bytes_are_independent_checks(self):
        for field, value in (("sha",OTHER), ("size",True), ("encoding","text"),
                             ("content","!"), ("content",base64.b64encode(RAW[:-1]+b" ").decode())):
            with self.subTest(field=field), self.assertRaises(Hold):
                self.pin, self.data = sample()
                self.data["/git/blobs/"+self.pin.blob][field] = value
                d.discover(self.pin, accepted_main=BASE)
        with self.assertRaises(Hold):
            d.discover(replace(self.pin,digest="0"*64), accepted_main=BASE)
        with self.assertRaises(Hold):
            d.discover(replace(self.pin,blob=HEAD), accepted_main=BASE)

    def test_duplicate_or_disabled_with_payload_rejected_even_when_hashes_match(self):
        for raw in [RAW.replace(b'"schema":1', b'"schema":1,"schema":1'), RAW.replace(b'null',b'{}')]:
            self.pin, self.data = sample(raw)
            with self.assertRaises(Hold):
                d.discover(self.pin, accepted_main=BASE)

    def test_release_needs_independent_exact_approval(self):
        release = Manifest(OTHER, "sha256:"+"1"*64, *("2"*64 for _ in range(6)))
        self.pin, self.data = sample(json.dumps(
            dict(schema=1, enabled=True, release=asdict(release))).encode())
        with self.assertRaises(Hold):
            d.discover(self.pin, accepted_main=BASE)
        with self.assertRaises(Hold):
            d.discover(replace(self.pin,release_key="0"*64), accepted_main=BASE)
        result = d.discover(replace(self.pin,release_key=release.key), accepted_main=BASE)
        self.assertEqual(result.release, release)
        data = dict(approved=asdict(replace(self.pin, release_key=release.key)),
                    accepted_main=BASE, reviewed_between=[])
        self.assertEqual(d.observe(BytesIO(json.dumps(data).encode())), dict(
            status="matched", main=MAIN, digest=self.pin.digest, enabled=True, release_key=release.key))

    def test_denial_bad_budget_and_untrusted_message_never_retry(self):
        for status, headers in ((301,{}), (403,{}), (404,{}), (429,{}), (500,{}),
                                (200,{"X-RateLimit-Remaining":"1"}), (200,{"Retry-After":"90"})):
            self.routes.clear()
            self.status, self.headers = status, headers
            with self.assertRaises(Hold):
                d.discover(self.pin, accepted_main=BASE)
            self.assertEqual(self.routes, [""])

    def test_loss_of_connection_or_repeated_request_id(self):
        self.data[COMMIT] = TimeoutError("不得传播")
        with self.assertRaises(Hold) as error:
            d.discover(self.pin, accepted_main=MAIN)
        self.assertNotIn("不得传播", str(error.exception))
        self.headers["X-GitHub-Request-Id"] = "same"
        self.routes.clear()
        with self.assertRaises(Hold):
            d.discover(self.pin, accepted_main=BASE)
        self.assertEqual(len(self.routes), 2)
