"""周报只读本地快照和 GitHub 的可信 PR。"""
import json
from datetime import datetime
from ops import state


def test_week(tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz): return cls(2027, 1, 3, 8, tzinfo=tz)
    checked = state.runpy.run_path(".github/check_repo.py")
    monkeypatch.setattr(state.runpy, "run_path", lambda _: checked)
    monkeypatch.setattr(state, "datetime", Clock)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(state, "STATE", tmp_path)
    sha = "a"*40
    start = "2026-12-26T15:00:00Z"
    book = {"真钱":{"甲":{"退出JST":"2026-12-27", "净额":"-0.05"}}, "开发":{},
            "独验":{"甲":["2026-12-27", "", True], "乙":["2027-01-03", "", True], "丙":["2027-01-01", "", False]}}
    pr = dict(number=7, user={"login":state.pending.OURS[0]}, state="open", draft=True,
              base={"ref":"main", "repo":{"id":1}}, head={"repo":{"id":1}, "sha":sha})
    def get(route):
        if "check-runs" in route: return {"check_runs":[]}
        if "page=2" in route: return []
        if "state=open" in route: return [pr, dict(pr, number=8, user={"login":"other"})]
        assert "state=closed" in route
        return [dict(pr, state="closed", updated_at=start, created_at="2026-12-26T14:50:00Z", merged_at=start)]
    def output(*args):
        if args[1] == "show": return json.dumps(book)
        if args[1] == "grep": return f"{sha}:tests/t.py:12\n{sha}:ops/p.py:18"
        if args[0] == "du": return "42"
        return sha
    monkeypatch.setattr(state, "get", get)
    monkeypatch.setattr(state, "output", output)
    cash = tmp_path/"策略库/真钱"
    cash.mkdir(parents=True)
    ts = int(datetime.fromisoformat(start).timestamp()*1000)
    (cash/"trades.json").write_text(json.dumps([dict(is_open=False, open_fill_timestamp=ts, close_timestamp=ts+1)]))
    (tmp_path/"明山看板.md").write_text("# 明山看板 ｜ 甲 ｜ 乙\n现在的故障　见首行，丙\n")
    (tmp_path/"online").mkdir()
    (tmp_path/"online/额度.json").write_text('{"week":{"utilization":0.2,"resetsAt":1799000000}}')
    (tmp_path/"online/额度-大将军.json").write_text('{"used":0.1,"resetsAt":1799000000}')
    (tmp_path/"online/额度-御史.txt").write_text("一周剩 70%，01-04 11:00 刷新")
    folder = tmp_path/"周报"
    folder.mkdir()
    (folder/"2026-12-27.md").write_text("- 代码行数　17\n- 未修故障　秘密\n")
    state.week(folder)
    report = (folder/"2027-01-03.md").read_text()
    for expected in ("在办 PR（含草稿）　#7", "本周开仓成交 1 笔", "实付净收益（USDT）　-0.05000000", "独立检验通过数　1",
                     "未修故障　3", "代码行数　18（上周 17）", "测试行数　12", "开到合中位分钟　10",
                     "大将军周用量　10%", "军师周用量　20%", "御史周用量　30%"):
        assert expected in report
    assert "#8" not in report and "秘密" not in report
