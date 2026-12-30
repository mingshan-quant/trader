"""独审的克隆和会话在两个目录。"""
from ops import backup
import os


def test_review_in_progress(tmp_path, monkeypatch):
    head = "a"*40
    clone = tmp_path/"复审"/f"7-{head}"
    clone.mkdir(parents=True)
    log = tmp_path/"甲"
    log.mkdir()
    (log/"prompt.txt").write_text(f"军师，这个会话只做：审 PR #7，头提交 {head}。")
    times = [clone.stat().st_mtime + 7400]
    monkeypatch.setattr(backup.time, "time", lambda: times[0])
    assert backup.undone(tmp_path) == ["派出去没交的活 120 分钟没动"]
    (log/"session.jsonl").touch()
    os.utime(log/"session.jsonl", (times[0], times[0]))
    assert backup.undone(tmp_path) == []
    times[0] += 7300
    (tmp_path/"审查.csv").write_text(f"军师,7,{head},success,过\n")
    assert backup.undone(tmp_path) == []
