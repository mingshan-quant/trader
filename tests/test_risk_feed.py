"""原生定时入口的离线收取演练。拦截 SSH，只对临时目录执行导出和补记。"""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from ops import risk_feed as feed
from ops.board import ingest


def event(letter="a", **changes):
    return dict(id=letter * 32, ts=100, kind="halt", symbol="", side="", quantity="",
                reason="单位净值回撤达到触发线，已全停") | changes


class RiskFeed(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state, self.root, self.remote = home / "state", home / "project", home / "remote"
        self.source = self.remote / "risk" / "events"
        self.source.mkdir(mode=0o700, parents=True)
        self.root.mkdir()
        self.state.mkdir(mode=0o700)
        self.board = self.root / "明山看板.md"
        self.inbox = self.state / "inbox"
        self.configure("production")
        self.run_local = subprocess.run
        self.ssh = self.enterContext(patch("ops.risk_feed.subprocess.run",
                                           side_effect=AssertionError("禁止真实连接")))

    def configure(self, source, **extra):
        p = self.state / "board-source.json"
        p.write_text(json.dumps(dict(source=source, **extra)))
        p.chmod(0o600)

    def save(self, record):
        p = self.source / (record["id"] + ".json")
        p.write_text(json.dumps(record))
        return p

    def collect(self, now=100):
        run = {"at": now}
        feed.collect(self.state, self.root, run)
        return run["risk_read"]

    def export(self, state, source, run_id, known):
        self.assertEqual((state, source), (self.state, "production"))
        return feed._export(self.source, run_id, feed.REASONS, known)

    def run_export_locally(self, argv, **kwargs):
        self.assertEqual(argv[:3], ["/usr/bin/ssh", "-T", "-F"])
        self.assertEqual(argv[3], str(self.state / "private/ssh/config"))
        for option in ("-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
                       "-oClearAllForwardings=yes", "-oForwardAgent=no"):
            self.assertIn(option, argv)
        self.assertEqual(argv[-6:], ["chengxiang", "/usr/bin/python3", "-I", "-B", "-S", "-"])
        self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
        self.assertTrue(kwargs["check"])
        self.assertGreater(kwargs["timeout"], 0)
        code = kwargs["input"]
        self.assertIn(b"Path.home()", code)
        self.assertNotIn(b"/var/tmp", code)
        return self.run_local([sys.executable, "-I", "-B", "-S", "-"], input=code,
                              cwd=self.remote, env={"HOME": str(self.remote)}, check=True,
                              timeout=10, capture_output=True)

    def test_fixed_reader_is_self_contained_read_only_and_skips_known_content(self):
        self.ssh.side_effect = self.run_export_locally
        src = self.save(event())
        before = src.stat()
        first = self.collect()
        self.assertEqual((first["status"], first["copied"]), ("verified", 1))
        self.assertEqual(ingest(self.inbox, root=self.root), 1)
        second = self.collect()
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual((second["status"], second["copied"]), ("verified", 0))
        self.assertEqual(ingest(self.inbox, root=self.root), 0)
        self.assertEqual(self.board.read_text().count("账户全停"), 1)
        self.assertEqual(list(self.source.iterdir()), [src])
        self.assertEqual((before.st_ino, before.st_mtime_ns), (src.stat().st_ino, src.stat().st_mtime_ns))
        self.assertEqual(json.loads(src.read_bytes()), event())
        self.assertEqual((self.inbox / src.name).stat().st_mode & 0o077, 0)

    def test_id_conflict_preserves_original_and_other_item_arrives(self):
        src = self.save(event())
        with patch.object(feed, "_request", side_effect=self.export):
            self.assertEqual(self.collect()["copied"], 1)
            saved = self.inbox / src.name
            old = saved.read_bytes()
            self.save(event(ts=101, reason="留存显示全停已锁定"))
            self.save(event("b", kind="unresolved", symbol="DEMOUSDT", side="short",
                            quantity="0.2", reason="持仓仍未平，继续核查"))
            info = self.collect()
        self.assertEqual((info["status"], info["rejected"], info["copied"]), ("partial", 1, 1))
        self.assertEqual(saved.read_bytes(), old)
        self.assertEqual(ingest(self.inbox, root=self.root), 2)
        text = self.board.read_text()
        self.assertIn("DEMOUSDT short 0.2", text)
        self.assertIn("单位净值回撤达到触发线", text)
        self.assertNotIn("留存显示全停已锁定", text)

    def test_malformed_records_and_unapproved_text_never_leave_source(self):
        self.ssh.side_effect = self.run_export_locally
        marker = "未登记的自由文字"
        self.save(event("a", reason=marker))
        self.save(event("b", kind="continuity"))
        self.save(event("c", ts=True))
        self.save(event("d", extra=marker))
        self.save(event("e")).write_bytes(b"{")
        self.save(event("f")).write_bytes(b"x" * 4097)
        valid = self.save(event("9"))
        (self.source / ("1" * 32 + ".json")).symlink_to(valid)
        exported = feed._export(self.source, "check", feed.REASONS, {})
        self.assertEqual(exported["records"], {"9" * 32: event("9")})
        self.assertNotIn(marker, json.dumps(exported, ensure_ascii=False))
        info = self.collect()
        self.assertEqual((info["status"], info["rejected"], info["copied"]), ("partial", 7, 1))
        self.assertEqual([p.name for p in self.inbox.iterdir()], [valid.name])
        self.assertEqual(ingest(self.inbox, root=self.root), 1)
        self.assertNotIn(marker, self.board.read_text())
        self.assertEqual(len(list(self.source.iterdir())), 8)

    def test_trial_isolated_even_with_same_id_and_expiry_disables_reads(self):
        name = "bootstrap-10-drill"
        self.configure(name, until=101)
        self.save(event())
        def receive(state, source, run_id, known):
            self.assertEqual((source, known), (name, {}))
            return feed._export(self.source, run_id, feed.REASONS, known)
        with patch.object(feed, "_request", side_effect=receive) as request:
            self.assertEqual(self.collect()["replayed"], 1)
            self.assertEqual(self.collect(now=101)["status"], "expired")
            request.assert_called_once()
        self.assertFalse(self.inbox.exists())
        self.assertFalse(self.board.exists())
        self.assertFalse((self.state / "board-read-failure").exists())
        self.configure("production")
        self.save(event(kind="continuity", reason="持久状态连续性未证实，停止新增风险"))
        with patch.object(feed, "_request", side_effect=self.export):
            self.assertEqual(self.collect()["copied"], 1)
        self.assertEqual(ingest(self.inbox, root=self.root), 1)
        self.assertNotIn("账户全停", self.board.read_text())
        self.assertIn("持久状态连续性未证实", self.board.read_text())
        trial = (self.state / name / "明山看板.md").read_text()
        self.assertIn("账户全停", trial)
        self.assertNotIn("持久状态连续性未证实", trial)

    def test_trial_export_program_never_selects_production_path(self):
        self.configure("bootstrap-10-drill", until=101)
        self.ssh.side_effect = subprocess.TimeoutExpired("隔离模拟", 20)
        self.assertEqual(self.collect()["status"], "unconfirmed")
        self.ssh.assert_called_once()
        code = self.ssh.call_args.kwargs["input"]
        self.assertIn(b"/var/tmp/quant-bootstrap-10-drill/events", code)
        self.assertNotIn(b"Path.home()", code)
        self.assertFalse(self.board.exists())
        self.assertFalse(self.inbox.exists())
        self.assertFalse((self.state / "board-read-failure").exists())

    def test_disconnect_keeps_local_replay_and_deduplicates_one_failure_period(self):
        self.save(event())
        with patch.object(feed, "_request", side_effect=self.export):
            self.assertEqual(self.collect()["copied"], 1)
        self.assertFalse(self.board.exists())
        self.ssh.side_effect = subprocess.TimeoutExpired("不应转述", 20)
        self.assertEqual(self.collect()["status"], "unconfirmed")
        self.assertEqual(ingest(self.inbox, root=self.root), 1)
        self.assertEqual(self.collect()["status"], "unconfirmed")
        self.assertEqual(ingest(self.inbox, root=self.root), 0)
        self.assertEqual(self.board.read_text().count("未完整取回"), 1)
        self.assertNotIn("不应转述", self.board.read_text())
        self.assertEqual(self.board.read_text().count("账户全停"), 1)
        self.save(event("b", kind="first_fill", reason="首笔成交已读回，逐项核对证据"))
        with patch.object(feed, "_request", side_effect=self.export):
            self.assertEqual(self.collect()["copied"], 1)
        self.assertEqual(ingest(self.inbox, root=self.root), 1)
        self.assertIn("首笔成交核验", self.board.read_text())
        self.assertEqual(self.collect()["status"], "unconfirmed")
        self.assertEqual(self.board.read_text().count("未完整取回"), 2)

    def test_receiver_rejects_stale_batch_and_checks_each_event_again(self):
        records = {"a" * 32: event(reason="非固定原因"), "b" * 32: event("b")}
        with patch.object(feed, "_request", return_value=dict(run="stale", invalid=0, records=records)):
            self.assertEqual(self.collect()["status"], "unconfirmed")
        self.assertEqual(list(self.inbox.iterdir()), [])
        def fresh(state, source, run_id, known):
            return dict(run=run_id, invalid=0, records=records)
        with patch.object(feed, "_request", side_effect=fresh):
            info = self.collect()
        self.assertEqual((info["copied"], info["rejected"]), (1, 1))
        self.assertEqual(ingest(self.inbox, root=self.root), 1)
        self.assertNotIn("非固定原因", self.board.read_text())

    def test_one_unreadable_local_copy_never_blocks_new_halt(self):
        old = self.save(event(kind="first_fill", reason="首笔成交已读回，逐项核对证据"))
        with patch.object(feed, "_request", side_effect=self.export):
            self.assertEqual(self.collect()["copied"], 1)
            saved = self.inbox / old.name
            original = saved.read_bytes()
            self.save(event("b"))
            original_open = Path.open
            def fail_one(path, *args, **kwargs):
                if path == saved:
                    raise OSError("隔离模拟旧项暂时不可读")
                return original_open(path, *args, **kwargs)
            with patch.object(Path, "open", fail_one):
                info = self.collect()
            self.assertEqual(info["status"], "partial")
            self.assertEqual(info["copied"], 1)
            self.assertEqual(saved.read_bytes(), original)
            self.assertEqual(ingest(self.inbox, root=self.root), 2)
            self.assertIn("账户全停", self.board.read_text())
            self.assertEqual(self.collect()["status"], "verified")

    def test_single_copy_failure_recovers_next_tick_without_repeating_other_entries(self):
        old = self.save(event())
        self.save(event("b", kind="first_fill", reason="首笔成交已读回，逐项核对证据"))
        write = feed.replace_file
        def fail_one(path, text):
            if path == self.inbox / old.name:
                raise OSError("隔离模拟单项写入失败")
            write(path, text)
        with patch.object(feed, "_request", side_effect=self.export):
            with patch.object(feed, "replace_file", side_effect=fail_one):
                info = self.collect()
            self.assertEqual((info["status"], info["copied"], info["rejected"]), ("partial", 1, 1))
            self.assertFalse((self.inbox / old.name).exists())
            self.assertEqual(ingest(self.inbox, root=self.root), 1)
            self.assertIn("首笔成交核验", self.board.read_text())
            self.assertEqual(self.collect()["copied"], 1)
            self.assertEqual(ingest(self.inbox, root=self.root), 1)
            self.assertEqual(self.collect()["copied"], 0)
            self.assertEqual(ingest(self.inbox, root=self.root), 0)
        self.assertEqual(self.board.read_text().count("首笔成交核验"), 1)
        self.assertEqual(self.board.read_text().count("账户全停"), 1)

    def test_invalid_source_or_loose_plan_never_opens_connection(self):
        self.configure("../invalid", until=120)
        self.assertEqual(self.collect()["status"], "unconfirmed")
        self.configure("production")
        (self.state / "board-source.json").chmod(0o644)
        self.assertEqual(self.collect()["status"], "unconfirmed")
        self.ssh.assert_not_called()

    def test_unknown_source_alerts_once_and_never_starts_a_trial(self):
        self.configure("prod")
        for _ in range(2):
            self.assertEqual(self.collect()["status"], "unconfirmed")
        self.ssh.assert_not_called()
        self.assertFalse((self.state / "prod").exists())
        self.assertTrue(self.board.is_file())
        self.assertEqual(self.board.read_text().count("来源配置"), 1)
        self.assertNotIn("prod", self.board.read_text())
        self.configure("production")
        with patch.object(feed, "_request", side_effect=self.export):
            self.assertEqual(self.collect()["status"], "verified")
        self.configure("unknown")
        self.assertEqual(self.collect()["status"], "unconfirmed")
        self.assertEqual(self.board.read_text().count("来源配置"), 2)

    def test_connection_and_bad_records_have_separate_alert_periods(self):
        bad = self.save(event(reason="未登记内容"))
        self.ssh.side_effect = subprocess.TimeoutExpired("隔离模拟", 10)
        for period in range(1, 3):
            with patch.object(feed, "_request", side_effect=self.export):
                for _ in range(2):
                    self.assertEqual(self.collect()["status"], "partial")
            for _ in range(2):
                self.assertEqual(self.collect()["status"], "unconfirmed")
            text = self.board.read_text()
            self.assertEqual(text.count("未完整取回"), period)
            self.assertEqual(text.count("未通过核验"), 1)
            self.assertNotIn("未登记内容", text)
        bad.unlink()
        with patch.object(feed, "_request", side_effect=self.export):
            self.assertEqual(self.collect()["status"], "verified")
            self.save(event(reason="未登记内容"))
            self.assertEqual(self.collect()["status"], "partial")
        self.assertEqual(self.board.read_text().count("未通过核验"), 2)
