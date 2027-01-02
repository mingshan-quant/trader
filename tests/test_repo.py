"""原生缺口：用隔离样例确认规则冲突和越界引用确实被拒绝。"""
import ast, json, re, subprocess, sys
from pathlib import Path
import runpy

import pytest

repo = runpy.run_path(".github/check_repo.py")


@pytest.mark.parametrize("file,content", [
    ("extra", ""), ("a/AGENTS.md", ""), ("a/CLAUDE.local.md", ""),
    ("a/CLAUDE.md", ""), ("a/AGENTS.override.md", ""),
    ("CLAUDE.md", ""), ("AGENTS.override.md", ""), ("README.md", "[依据](missing.md)"),
    ("user_data/strategies/A.py", "from ops.board import add"),
    ("user_data/strategies/A.py", "import B as other"),
    ("user_data/strategies/A.py", "x._exchange"),
    ("user_data/strategies/A.py", "x._api"),
    ("user_data/lead_signal.py", "x._api"),
    ("user_data/lead_future.py", "from ops.risk.halt import Guard"),
    ("user_data/lead_callbacks.py", "from user_data.strategies.lead import unrelated"),
    ("user_data/strategies/A.py", "fapiCall()"),
])
def test_reject(tmp_path, monkeypatch, file, content):
    monkeypatch.chdir(tmp_path)
    path = Path(file)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    assert list(repo["check"](path, set(), {"ops", "strategies", "B"}))


def test_private(tmp_path):
    def flagged(text):
        path = tmp_path / "a.py"
        path.write_text(text.replace("：", ":" * 2))
        return any("像 IP 地址" in message for _, message in repo["check"](path, set(), set()))
    for secret in ("-----BEGIN " + "OPENSSH PRIVATE KEY-----", ".".join(["192","0","2","1"]), ":".join(["2001", "db8", "", "1"])):
        assert repo["sensitive"](secret)
    for address in ("2001:db8：1", "：a"):
        for text in (f'x["{address}"]', f'x["{address}", ：3]', f'x["a, {address}, b"]', f"""df.loc[：2, '''host's IP={address}, port''']"""):
            assert flagged(text)
    for text in ('"0.0.0.0"', '"127.0.0.1"', "x[：8]", "x[0][384：96]", "paid[0, 8：24]", "\ufeffx=0\rpaid[0, 8：24]", "hot[..., ：3]", 'df.loc[：2, "close"]', "x[1:5, i + 3：24]"):
        assert not flagged(text)
    assert not list(repo["strategy"](Path("a.py"), ast.parse('"_exchange"'), set()))


def test_mainline_is_where_the_branch_left(tmp_path):
    # 照 ci.yml 那一行真取一次主线。别人刚合入的新测试，没追平的分支不拿来跑；追平以后要跑到。
    line, = re.findall(r'git worktree add --detach "\$RUNNER_TEMP/mainline" .+', Path(".github/workflows/ci.yml").read_text())
    assert '"$(git merge-base "$BASE" HEAD)"' in line
    script = f"""export GIT_AUTHOR_NAME=x GIT_AUTHOR_EMAIL=x GIT_COMMITTER_NAME=x GIT_COMMITTER_EMAIL=x GIT_CONFIG_GLOBAL=/dev/null
git init -q -b main; echo 旧 > 旧测试; git add .; git commit -qm 旧; git checkout -q -b pr; git commit -q --allow-empty -m 改
git checkout -q main; echo 新 > 新测试; git add .; git commit -qm 新; BASE=$(git rev-parse HEAD); git checkout -q pr
RUNNER_TEMP=$PWD/没追平; {line} >&2; git merge -q -m 追平 main; RUNNER_TEMP=$PWD/追平; {line} >&2"""
    subprocess.run(["/bin/sh", "-ec", script], cwd=tmp_path, check=True, capture_output=True)
    assert [{file.name for file in (tmp_path/name/"mainline").iterdir()} - {".git"} for name in ("没追平", "追平")] == [{"旧测试"}, {"旧测试", "新测试"}]


CI, RECHECK = (Path(".github/workflows", f).read_text() for f in ("ci.yml", "recheck.yml"))


def test_deploy_shards():
    parts = re.search(r"part: \[(.+)\]", CI)[1].split(", ")
    selector, = re.findall(r"mapfile -t cases < <\((.+)\)", CI)
    cases = [f"tests/test_deploy.py::test_{i}" for i in range(44)]
    got = []
    for i, part in enumerate(parts):
        if part.startswith("部署"):
            got += subprocess.check_output(["bash", "-ec", selector.replace('"$RUNNER_TEMP/cases.txt"', '-')],
                input="\n".join(cases) + "\n", text=True, env=dict(PATH="/usr/bin:/bin", NTH=str(i), DEPLOYS=str(len(parts)))).splitlines()
    assert sorted(got) == sorted(cases)


def test_deploy_skip(tmp_path):
    # 没碰部署的 PR，部署那几台一上来就退出。用例抄进假主机的文件，除 README.md 外都要在名单里，不然改了它也不跑。
    lines = re.search(r'          touched=.+?\n          fi\n', CI, re.S)[0]
    def skipped(part, *paths):
        script = f'BASE=x PART={part}\ngit() {{ cat <<< "$PATHS"; }}\n{lines}echo 照跑\n'
        said = subprocess.run(["bash", "-e", "-c", script], env=dict(PATHS="\n".join(paths), PATH="/usr/bin:/bin"), check=True, capture_output=True, text=True).stdout
        assert ("不跑" in said) != ("照跑" in said)
        return "不跑" in said
    host = Path("tests/test_deploy.py").read_text()
    copied = [f for line in re.findall(r'^cp (?:-R )?(.+?) "\$T/src', host, re.M) for f in line.split()]
    assert len(copied) >= 7 and "README.md" in copied
    for path in {*copied, "tests/test_deploy.py", ".github/workflows/ci.yml"} - {"README.md"}:
        inside = [str(f) for f in Path(path).rglob("*") if f.is_file()] or [path]
        assert not any(skipped("部署1", "README.md", f) for f in inside), path
    for part in ("原生", "回放"):
        if part in re.search(r"part: \[(.+)\]", CI)[1].split(", "):
            assert not skipped(part, "tests/test_step.py")
            assert not skipped(part, "tests/test_replay.py")
    assert skipped("部署3", "README.md", "ops/board.py", "tests/test_board.py", "ops/research/登记.json") and not skipped("其余", "README.md")
    # 查改动的命令失败，要红，不能当成没碰。
    assert subprocess.run(["bash", "-e", "-c", f"BASE=x PART=部署1\ngit() {{ return 1; }}\n{lines}"], env=dict(PATH="/usr/bin:/bin")).returncode
    # 搬走也算碰了。git 默认只列改名后的新路径，deploy.sh 搬出名单就会被当成没碰。
    assert "diff --no-renames --name-only" in lines
    script = f"""export GIT_AUTHOR_NAME=x GIT_AUTHOR_EMAIL=x GIT_COMMITTER_NAME=x GIT_COMMITTER_EMAIL=x GIT_CONFIG_GLOBAL=/dev/null
git init -q -b main; mkdir -p ops/deploy; echo 换版 > ops/deploy/deploy.sh; git add .; git commit -qm 旧
BASE=$(git rev-parse HEAD) PART=部署1; git mv ops/deploy/deploy.sh ops/deploy.sh; git commit -qm 搬走
{lines}echo 照跑"""
    assert "照跑" in subprocess.run(["bash", "-e", "-c", script], cwd=tmp_path, check=True, capture_output=True, text=True).stdout


def test_text_change_runs_ledger_and_host(tmp_path):
    steps = re.search(r'          suite\(\) \{.+?\n            exit \$r\n          fi\n', CI, re.S)[0]
    (tmp_path / "mainline/tests").mkdir(parents=True)
    for paths, short in [("README.md\nops/research/登记.json", True), ("README.md\ntests/t.py", False), ("other/登记.json", False), ("tests/fb/futures/AAVE.md", False)]:
        script = """PART=其余 IMAGE=test GITHUB_WORKSPACE=$PWD RUNNER_TEMP=$PWD
docker() { echo "容器 $*"; [[ "$FAIL" != 1 ]]; }
python3() { echo "主机 $*"; }""" + "\n" + steps
        run = subprocess.run(["bash", "-e", "-c", script], cwd=tmp_path, text=True, capture_output=True,
                             env=dict(PATH="/usr/bin:/bin", touched=paths, FAIL=str(int(short))))
        assert run.returncode == int(short) and ("-k the_ledger" in run.stdout) == short
        assert "主机" in run.stdout and "tests/test_daily.py" in run.stdout


@pytest.mark.parametrize("change,ran", [
    ({}, []),  # 一字不差，主线版一份不跑
    ({"halt": "改", "book": None}, ["容器 book halt"]),  # 改了的、删了的，主线版照跑
    ({"新的": "改", "recheck": "改"}, ["容器 recheck 新的"]),  # 主线新加的自动算在内
    ({name: "改" for name in "halt risk_nav unlock replay adverse book recheck governance repo".split()}, ["容器 adverse book halt recheck replay risk_nav unlock", "主机 governance repo"]),
    ({"governance": "改", "repo": None}, ["主机 governance repo"]), ({"replay": "改", "repo": "改"}, ["容器 replay", "主机 repo"]),
    ({"board": "改", "daily": None, "dispatch": "改", "pending": "改", "native": "改", "deploy": "改", "research/test_screen": "改"}, [])])
def test_which_suites_run(tmp_path, change, ran):
    # 照 ci.yml 那一段真跑，docker 和 python3 换成只记参数的。先后跑，一套红了别的照跑，最后要红。
    lines = re.search(r'          suite\(\) \{.+?\n            exit \$r\n          fi\n', CI, re.S)[0]
    names = [f.stem[5:] for f in Path("tests").glob("test_*.py")] + ["新的", "research/test_screen"]
    for home, texts in (tmp_path/"mainline", dict.fromkeys(names, "旧")), (tmp_path, dict.fromkeys(names, "旧") | change):
        (home/"tests/research").mkdir(parents=True)
        for name, text in texts.items():
            if text: (home/"tests"/(name + ".py" if "/" in name else f"test_{name}.py")).write_text(text)
    def go(red, part="其余"):
        script = f"""PART={part} IMAGE=镜像 GITHUB_WORKSPACE=$PWD RUNNER_TEMP=$PWD; : > 跑过
note() {{ echo "$@" >> 跑过; [ "$(grep -c "" 跑过)" != "{red}" ]; }}
docker() {{ note 容器 "$@"; }}
python3() {{ note 主机 "$@"; }}
{lines}"""
        code = subprocess.run(["bash", "-e", "-c", script], cwd=tmp_path, env=dict(PATH="/usr/bin:/bin"), capture_output=True).returncode
        return code, (tmp_path/"跑过").read_text().splitlines()
    code, calls = go(None)
    assert go(1) == (1, calls)
    assert go(len(calls)) == (1, calls)
    workers = " -n 4 --dist worksteal "
    assert code == 0 and all(workers in call for call in calls)
    main, ours = ([call for call in calls if ("mainline/tests/" in call) == old] for old in (True, False))
    assert [" ".join([call[:2], *re.findall(r"mainline/tests/(?:test_)?(\S+)\.py", call)]) for call in main] == ran
    # PR 版：日报在主机跑，容器都只排除主机和独立分片实际接走的文件，每份一次。
    inside, outside = ours
    host_tests = [f"tests/test_{name}.py" for name in ("dispatch", "pending", "governance", "repo", "daily")]
    prefix, args = outside.split(workers, 1)
    assert prefix.startswith("主机 ") and "tests/" not in prefix and "--ignore" not in outside
    host = sorted(args.split())
    assert host == sorted(host_tests)
    ignored = [*host, "tests/test_deploy.py"]
    parts = re.search(r"part: \[(.+)\]", CI)[1].split(", ")
    if "原生" in parts or "回放" in parts:
        for part, paths in (("原生", ["native"]), ("回放", ["replay", "step"])):
            rc, calls = go(1, part)
            assert part in parts and rc == 1 and len(calls) == 1
            files = [f"tests/test_{name}.py" for name in paths]
            assert calls[0].split(workers, 1)[1].split() == files
            ignored.extend(files)
    prefix, args = inside.split(workers, 1)
    assert prefix.startswith("容器 ") and "--ignore" not in prefix
    root, *excluded = args.split()
    assert root == "tests" and sorted(excluded) == sorted(f"--ignore={path}" for path in ignored)


def test_equity_handover_cross_checks(tmp_path):
    # 仅换金额口径那一版在原提交复验旧的金额和改价断言。其余主线用例仍跑候选。
    steps = re.search(r'          suite\(\) \{.+?\n            exit \$r\n          fi\n', CI, re.S)[0]
    old = tmp_path/"mainline"
    paths = ["lead_limit", "halt", "step", "risk_nav", "unlock", "governance"]
    for root in (old, tmp_path):
        (root/"user_data").mkdir(parents=True)
        (root/CONFIG).write_text(json.dumps({"按权益定金额": root == tmp_path}, ensure_ascii=False))
        (root/"tests").mkdir()
        for name in paths:
            (root/f"tests/test_{name}.py").write_text(root.name)
    script = r"""
PART=其余 IMAGE=镜像 GITHUB_WORKSPACE=$PWD RUNNER_TEMP=$PWD baseline=$PWD/mainline
docker() { echo "$*"; [[ "$*" != *"$FAIL"* ]]; }
python3() { echo "$PWD $*"; [[ "$*" != *"$FAIL"* ]]; }
""" + steps
    def run(fail="无"):
        return subprocess.run(["bash", "-ec", script], cwd=tmp_path, text=True, capture_output=True,
                              env=dict(PATH="/usr/bin:/bin", FAIL=fail))
    result = run()
    assert result.returncode == 0, result.stderr
    def on(root):
        return " ".join(s for s in result.stdout.splitlines() if f"-v {root}:/src:ro" in s)
    for name in paths[:-1]:
        assert f"/mainline/tests/test_{name}.py" in on(tmp_path)
    assert "test_full_minimum" in on(old) and "test_guard_says_no" not in on(old)
    assert "test_requote_uses_current_minute" in on(old)
    assert run("/mainline/tests/test_lead_limit.py::test_requote_uses_current_minute").returncode == 1
    fixture, = [s for s in result.stdout.splitlines() if f"-v {old/CONFIG}:/src/{CONFIG}:ro" in s]
    assert f"-v {tmp_path}:/src:ro" in fixture
    for name in ("test_guard_says_no", "test_one_send_per_decision", "test_order_sequence"):
        assert f"/mainline/tests/test_step.py::{name}" in fixture
    assert "test_exam_rule_reads_the_same_everywhere" in result.stdout
    assert run("/mainline/tests/test_step.py::test_full_minimum").returncode == 1
    assert run("/mainline/tests/test_step.py::test_guard_says_no").returncode == 1
    assert run("/mainline/tests/test_risk_nav.py").returncode == 1
    assert run("test_exam_rule_reads_the_same_everywhere").returncode == 1
    (old/CONFIG).write_text((tmp_path/CONFIG).read_text())
    assert "test_full_minimum" not in run().stdout
    assert "test_requote_uses_current_minute" not in run().stdout


def test_vulture_covers_lead_modules():
    assert "user_data/lead_*.py" in next(line for line in CI.splitlines() if " -m vulture " in line)


LEDGER, CONFIG = "ops/research/登记.json", "user_data/config-production.public.json"
SAFE = {"strategy": "A", "margin_mode": "isolated", "position_adjustment_enable": False, "dry_run": False, "force_entry_enable": False, "order_types": {"stoploss_on_exchange": True, "emergency_exit": "market"}}


# 每行是分支上改的文件和该说的那几句，None 是删掉。没有该说的就要退 0。
@pytest.mark.parametrize("change,said", [
    ({"README.md": "[依据](ops/research/)"}, []),
    ({"user_data/strategies/lead/level.py": "def price(b): return b",
      "user_data/strategies/lead/features.py": "def score(obs): return obs"}, []),
    ({"user_data/strategies/lead/level.py": "class Candidate: pass"}, [
        "user_data/strategies/lead/level.py:1 入场标签 缺失或不是字面量，查不到",
        "user_data/strategies/lead/level.py:1 入场标签 缺失或不是字面量，独验没有"]),
    ({"user_data/strategies/lead/features.py": "d['enter_tag'] = 'X'"}, [
        "user_data/strategies/lead/features.py:1 入场标签 X，查不到",
        "user_data/strategies/lead/features.py:1 入场标签 X，独验没有"]),
    ({"README.md": "一\n[依据](missing.md)"}, ["README.md:2 文档链接失效"]),
    ({"extra": ""}, ["extra:1 规则入口不唯一"]),
    ({"user_data/strategies/A.py": "import B", "user_data/strategies/B.py": "x = 1"}, [
        "user_data/strategies/A.py:1 策略依赖仓内模块", *(f"user_data/strategies/{name}.py:1 {word}" for name in "AB" for word in ("入场标签 缺失或不是字面量，查不到", "入场标签 缺失或不是字面量，独验没有"))]),
    ({CONFIG: json.dumps(SAFE | {"margin_mode": "cross"})}, [CONFIG + ":1 生产配置"]),
    *(({CONFIG: json.dumps(SAFE | {"exchange": {key: {group: {"setMarginMode": False}}}})}, [CONFIG + ":1 生产配置"])
      for key, group in (("ccxt_config", "has"), ("ccxt_sync_config", "has"), ("ccxt_async_config", "has"), ("_ft_has_params", "exchange_has_overrides"))),
    ({CONFIG: json.dumps(SAFE | {"exchange": {"ccxt_config": {"has": {"setMarginMode": True, "fetchTickers": False}}}})}, []),
    ({"ops/compose.yaml": 'environment: {FREQTRADE__MARGIN_MODE: "cross"}'}, ["ops/compose.yaml:1 逐仓"]),
    ({"ops/compose.yaml": "environment:\n  - FREQTRADE__EXCHANGE__CCXT_CONFIG__HAS__SETMARGINMODE=false"}, ["ops/compose.yaml:2 逐仓"]),
    ({"ops/compose.yaml": 'environment: {FREQTRADE__POSITION_ADJUSTMENT_ENABLE: "t"}'}, ["ops/compose.yaml:1 逐仓"]),
    ({"ops/compose.yaml": "environment:\n  - FREQTRADE__POSITION_ADJUSTMENT_ENABLE=false"}, ["ops/compose.yaml:2 逐仓"]),
    ({"ops/compose.yaml": 'environment: {FREQTRADE__FORCE_ENTRY_ENABLE: "t"}'}, ["ops/compose.yaml:1 逐仓"]),
    ({"ops/compose.yaml": "# FREQTRADE__MARGIN_MODE 不从环境读取\nenvironment: {LIVE_GUARD: 1}"}, []),
    ({CONFIG: json.dumps(SAFE | {"order_types": SAFE["order_types"] | {"stoploss_on_exchange": False}})}, [CONFIG + ":1 生产配置"]),
    # 仓位调整只认配置中明确的 false，旧配置即使为空也不能留下。
    ({CONFIG: json.dumps({k: v for k, v in SAFE.items() if k != "position_adjustment_enable"})}, [CONFIG + ":1 生产配置"]),
    *(({CONFIG: json.dumps(SAFE | {"position_adjustment_enable": value})}, [CONFIG + ":1 生产配置"])
      for value in (True, 0, 1, None, "false", "true")),
    *(({CONFIG: json.dumps(SAFE | {"position_adjustment_enable": on, "分步": old})}, [CONFIG + ":1 生产配置"])
      for on, old in ((False, None), (False, {}), (False, {"甲": {}}), (True, {"甲": {}}))),
    ({LEDGER: '{"独验": {}, "真钱": []}'}, [LEDGER + ":1 真钱的旧记录被改、删或去重"]),
    ({"user_data/lead_signal.py": "from ops.risk.notional import quantity",
      "user_data/lead_callbacks.py": "from user_data.strategies.lead import level\nfrom user_data.strategies.lead.features import enrich"}, []),
    ({"ops/risk/guard.py": "", "user_data/lead_future.py": ""}, [
        "ops/risk/guard.py:1 通用检查、不利价复算或全停，与策略或研究代码同在一个 PR"]),
    ({"ops/risk/halt.py": "", "user_data/strategies/Feed.py": ""}, [
        "ops/risk/halt.py:1 通用检查、不利价复算或全停，与策略或研究代码同在一个 PR",
        "user_data/strategies/Feed.py:1 入场标签 缺失或不是字面量，查不到", "user_data/strategies/Feed.py:1 入场标签 缺失或不是字面量，独验没有"]),
    # 有效信号不能掩盖接管回执时另写的未登记标签。
    ({"user_data/strategies/Trial.py": "d['enter_tag']='A'\nTrade(enter_tag='X')",
      LEDGER: json.dumps({"独验": {}, "真钱": [1], "策略索引": {"A": {"加仓线": "无", "撤下线": "满1天"}}, "规则基线": {"A": "#1"}})}, [
        "user_data/strategies/Trial.py:2 入场标签 X，查不到", "user_data/strategies/Trial.py:2 入场标签 X，独验没有"]),
    ({"user_data/strategies/Trial.py": "d['enter_tag']='X'"}, [
        "user_data/strategies/Trial.py:1 入场标签 X，查不到", "user_data/strategies/Trial.py:1 入场标签 X，独验没有"]),
    ({"ops/risk/halt.py": "", "ops/research/a.py": ""}, ["ops/risk/halt.py:1 通用检查、不利价复算或全停，与策略或研究代码同在一个 PR"]),
    # 敏感内容只说在哪一行，不印出来。
    ({"ops/a.txt": "一\n" + "-----BEGIN " + "PRIVATE KEY-----"}, ["ops/a.txt:2 这一行像私钥"]),
])
@pytest.mark.parametrize("base", [None, "main"])
def test_main_program(tmp_path, change, said, base):
    # 主程序在临时 git 仓库里整个跑。主线在分支分出去以后又加了一条真钱，没追平的分支不算删了它。没给 BASE 就用 origin/main。
    def write(files):
        for name, text in files.items():
            path = tmp_path/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.unlink() if text is None else path.write_text(text)
    def sh(script): subprocess.run(["/bin/sh", "-ec", f"""export GIT_AUTHOR_NAME=x GIT_AUTHOR_EMAIL=x GIT_COMMITTER_NAME=x GIT_COMMITTER_EMAIL=x GIT_CONFIG_GLOBAL=/dev/null
{script}"""], cwd=tmp_path, check=True, capture_output=True)
    write({".github/check_repo.py": Path(".github/check_repo.py").read_text(), ".github/workflows/ci.yml": "", "tests/test_native.py": "", "tests/test_gate.py": "", "README.md": "",
           LEDGER: '{"独验": {}, "真钱": [1], "策略索引": {}, "规则基线": {}}', CONFIG: json.dumps(SAFE)})
    sh("git init -q -b main; git add .; git commit -qm 旧; git checkout -q -b pr; git checkout -q main")
    write({LEDGER: '{"独验": {}, "真钱": [1, 2]}'})
    sh("git commit -qam 别人; git checkout -q pr" + ("" if base else "; git update-ref refs/remotes/origin/main main; git branch -qD main"))
    write(change)
    sh("git add -A; git commit -qm 改")
    done = subprocess.run([sys.executable, "-B", ".github/check_repo.py"], cwd=tmp_path, env={"PATH": "/usr/bin:/bin", "PYTHONUTF8": "1"} | ({"BASE": base} if base else {}), capture_output=True, encoding="utf-8")
    out = sorted(done.stdout.splitlines())
    assert (done.returncode, len(out), done.stderr) == (bool(said), len(said), "") and all(map(str.startswith, out, sorted(said))), out
    assert "PRIVATE" not in done.stdout


@pytest.mark.parametrize("part,again,code", [("success", "success", 0), ("success", "failure", 1), ("failure", "success", 1), ("success", "cancelled", 1), ("success", "skipped", 1)])
def test_recheck_blocks_merge(part, again, code):
    # 规则集只认 ci。独验重算红了、被取消、没跑，ci 都要红。重算由 ci.yml 调用，自己不带触发和并发，免得把自己取消。
    assert "\non:\n  workflow_call:\n" in RECHECK and "\nconcurrency:" not in RECHECK and "  recheck:\n    uses: ./.github/workflows/recheck.yml\n" in CI
    job = CI.split("\n  ci:\n")[1]
    assert "    needs: [part, recheck]\n    if: always()\n" in job
    assert subprocess.run(["bash", "-e", "-c", job.split("run: |\n")[1]], env=dict(RESULT=part, RECHECK=again, PATH="/usr/bin:/bin")).returncode == code


@pytest.mark.parametrize("tags,code", [("{0}\trefs/tags/独验-TEST-01", 0), ("{1}\trefs/tags/甲\n{0}\trefs/tags/独验-TEST-01^{{}}", 0), ("{1}\trefs/tags/独验-TEST-01", 1), ("", 1)])
def test_exam_needs_tag(tmp_path, tags, code):
    # 考卷那个提交没有标签就红。没人指着的提交，GitHub 过一阵就取不到，以后再也重算不了。
    ours, other = "a" * 40, "b" * 40
    lines = re.search(r'          commit=.+?\n          fi\n', RECHECK, re.S)[0]
    assert RECHECK.index("recheck.py\" 备") < RECHECK.index(lines) < RECHECK.index("docker build")
    script = f'KEY=TEST-01 OUT={tmp_path}\njq() {{ echo {ours}; }}\ngit() {{ cat <<< "$TAGS"; }}\n{lines}'
    done = subprocess.run(["bash", "-e", "-c", script], env=dict(TAGS=tags.format(ours, other), PATH="/usr/bin:/bin"), capture_output=True, text=True)
    assert done.returncode == code and ("打标签 独验-TEST-01" in done.stdout) == bool(code)


def test_merge_queue_runs_the_same_checks():
    # 合并队列里没有 PR 号，也没有 PR 的头：每处都有替补，漏一处就拿空的比主线，或检出别的提交。队列里那次不许被取消。
    assert "  merge_group:\n    types: [checks_requested]\n" in CI and "cancel-in-progress: ${{ github.event_name == 'pull_request' }}" in CI
    for text in CI, RECHECK:
        assert not re.search(r"github\.event\.pull_request\.(base\.sha|head\.sha|number) }}", text)
        assert text.count("github.event.pull_request.base.sha || github.event.merge_group.base_sha") == 1
        assert text.count("github.event.pull_request.head.sha || github.sha") == text.count("actions/checkout@")
    assert "github.event.pull_request.number || github.ref" in CI and CI.count(': "${BASE:?}"') == 2 and RECHECK.count(': "${BASE:?}"') == 1
    assert "github.event_name != 'merge_group'" in RECHECK


PROGRAM = (".github/recheck.py", ".github/workflows/recheck.yml", "user_data/adverse.py", "ops/compose.yaml", "ops/research/screen.py", "ops/research/料/旧的.py")
BOOK, NEW = "ops/research/登记.json", "ops/research/料/新的.py"


def recheck_step(name, when):
    text = RECHECK.split(f"- name: {name}")[1]
    assert text.split("\n")[1].strip() == f"if: github.event_name == '{when}' && steps.find.outputs.keys != '[]'"
    return re.match(r"(?: {10}.*\n)+", text.split("run: |\n")[1])[0]


@pytest.fixture
def real(tmp_path):
    # 真 git。主线先放好重算用的几样，再从这里分出「题」，只动登记。
    class Real:
        env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_GLOBAL": "/dev/null"}
        def git(self, *args): return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t", *args], cwd=tmp_path, env=self.env, check=True, capture_output=True, text=True).stdout.strip()
        def commit(self, files):
            for name, body in files.items():
                (tmp_path/name).parent.mkdir(parents=True, exist_ok=True)
                (tmp_path/name).unlink(missing_ok=True) if body is None else (tmp_path/name).write_text(body)
            self.git("add", "-A")
            self.git("commit", "-qm", "动", "--allow-empty")
            return self.git("rev-parse", "HEAD")
        def branch(self, name, files, start="main"):
            self.git("checkout", "-q", "-b", name, start)
            self.commit(files)
            self.git("checkout", "-q", "main")
        def join(self, name):
            self.git("merge", "-q", "--no-ff", "-m", "合", name)
            return self.git("rev-parse", "HEAD")
        def run(self, step, base): return subprocess.run(["bash", "-e", "-c", step], cwd=tmp_path, env=self.env | {"BASE": base}, capture_output=True).returncode
    it = Real()
    it.git("init", "-q", "-b", "main")
    it.start = it.commit({name: "1" for name in PROGRAM})
    it.branch("题", {BOOK: "1"})
    return it


QUEUE = "排队时，重算用的程序在算过以后变了，判红"


@pytest.mark.parametrize("steps,code", [
    ([{}], 0), ([{"README.md": "2"}], 0), ([{NEW: "1"}], 0),
    *(([{name: "2"}], 1) for name in PROGRAM),
    # 中间任何一版都可能是算的时候用的：新加又改、改过又退回、删掉又加回。
    ([{NEW: "1"}, {NEW: "2"}], 1), ([{".github/recheck.py": "2"}, {".github/recheck.py": "1"}], 1), ([{PROGRAM[-1]: None}, {PROGRAM[-1]: "1"}], 1),
])
def test_queue_wants_the_same_program(real, steps, code):
    # 「题」算过以后，主线走了 steps 这几步，再排队。已经进了主线的，和同一组里排在前面的，都算。
    for n, files in enumerate(steps):
        real.branch(f"别的{n}", files)
        ahead = real.join(f"别的{n}")
    real.join("题")
    assert real.run(recheck_step(QUEUE, "merge_group"), ahead) == real.run(recheck_step(QUEUE, "merge_group"), real.start) == code


def test_queue_caught_up_and_stacked(real):
    step = recheck_step(QUEUE, "merge_group")
    real.branch("改程序", {".github/recheck.py": "2"})
    real.branch("叠着的", {BOOK: "2"}, "改程序")  # 分支里有新程序，可算的时候主线还是旧的
    real.branch("没登记", {"README.md": "2"})
    real.branch("自己改", {".github/recheck.py": "3", BOOK: "3"})
    real.join("自己改")
    assert real.run(step, real.start) == 0
    real.git("reset", "-q", "--hard", real.start)
    base = real.join("改程序")
    real.join("没登记")  # 没动登记的，没有重算可言，不连累一组
    assert real.run(step, base) == 0
    real.git("reset", "-q", "--hard", base)
    real.join("叠着的")
    assert real.run(step, base) == 1
    real.git("reset", "-q", "--hard", base)
    real.git("checkout", "-q", "题")
    real.join("main")  # 追平，重算过
    real.git("checkout", "-q", "main")
    real.join("题")
    assert real.run(step, base) == 0


def test_recheck_not_older_than_the_branch(real):
    # 触发时的主线比分支里的旧，队列就认不出用的是哪一版，PR 上先红。没追平的不拦，队列那步管。
    step = recheck_step("重算用的主线比分支里的还旧，判红", "pull_request")
    real.branch("改程序", {".github/recheck.py": "2"})
    new = real.join("改程序")
    real.git("update-ref", "refs/remotes/origin/main", new)
    real.git("checkout", "-q", "题")
    assert real.run(step, real.start) == real.run(step, new) == 0
    real.join("main")
    assert (real.run(step, real.start), real.run(step, new)) == (1, 0)


HISTORY = [f"tests/test_{name}.py" for name in ("guard_history", "gap_history", "gap_legacy", "notice_history", "lock_history", "lock_legacy")]


@pytest.mark.parametrize("event,path,limited", [
    *(("pull_request", test, True) for test in HISTORY),
    ("pull_request", "tests/test_guard_history.py\nREADME.md", False),
    ("pull_request", "tests/test_notice_history.py\ntests/conftest.py", False),
    ("pull_request", "tests/test_other_history.py", False),
    ("merge_group", "tests/test_guard_history.py", False),
    ("pull_request", "ops/dispatch/pending.py\ntests/test_pending.py", True),
    ("pull_request", "ops/research/screen.py\ntests/research/test_screen.py", True),
    ("pull_request", "ops/board.py\ntests/test_board.py", True),
    ("pull_request", "ops/risk/nav.py", False),
    ("pull_request", "ops/dispatch/new.py", False),
    ("pull_request", "ops/dispatch/pending.py\ntests/conftest.py", False),
    ("merge_group", "ops/research/登记.json", False),
    ("merge_group", "ops/dispatch/pending.py", False),
])
def test_pr_selection(tmp_path, event, path, limited):
    # 执行流水线里的测试选择，不接触令牌和真实镜像。改过的主线用例仍要跑，任一组红都不能放行。
    steps = re.search(r'          touched=.+?\n            exit \$r\n          fi\n', CI, re.S)[0]
    (tmp_path/"mainline/tests").mkdir(parents=True)
    (tmp_path/"mainline/tests/test_halt.py").write_text("旧")
    if path in HISTORY:
        (tmp_path/"tests").mkdir()
        (tmp_path/path).write_text("新")
        (tmp_path/"mainline"/path).write_text("旧")
    script = r"""
RUNNER_TEMP=$PWD GITHUB_WORKSPACE=$PWD BASE=x
git() { printf '%s\n' "$FILES"; }
docker() {
  if [[ "$1" == compose ]]; then printf 'freqtradeorg/freqtrade@sha256:%064d\n' 1
  else echo "容器 $*"; [[ "$*" != *"$FAIL"* ]]; fi
}
python3() { echo "主机 $*"; }
""" + steps + '\necho 部署测试'
    def run(part, fail="不会失败"):
        return subprocess.run(["bash", "-ec", script], cwd=tmp_path, text=True, capture_output=True,
                              env=dict(PATH="/usr/bin:/bin", GITHUB_EVENT_NAME=event, FILES=path, PART=part, FAIL=fail))
    for part in ("原生", "回放", "部署1"):
        result = run(part)
        assert result.returncode == 0
        assert ("容器 " in result.stdout or "部署测试" in result.stdout) != limited
    result = run("其余")
    assert result.returncode == 0 and "tests/test_pending.py" in result.stdout and "/mainline/tests/test_halt.py" in result.stdout
    assert (" --ignore=" in result.stdout) != limited
    if limited and "screen.py" in path: assert "tests/research" in result.stdout and "tests/test_recheck.py" in result.stdout
    if limited and "board.py" in path: assert "tests/test_board.py" in result.stdout
    if limited and "pending.py" in path: assert "tests/test_recheck.py" not in result.stdout
    assert run("其余", "/mainline/tests/test_halt.py").returncode == 1
    if limited and path in HISTORY:
        assert set(HISTORY) <= set(result.stdout.split())
        for prefix in (" /mainline/", " "):
            assert run("其余", prefix + path).returncode == 1
        (tmp_path/path).unlink()
        assert "部署测试" in run("部署1").stdout


@pytest.mark.parametrize("started", [True, False])
def test_insufficient_development_can_close_without_second_score(started):
    # 跑满首次可能已计算成绩但因成交不足不披露。再开时题数增加，识别率仍不足就结案。
    proof = {"谁付钱": "到期持仓者，合同义务", "为何还付": "合约每季照样到期", "原始凭据": "https://exchange.example/rules",
             "当时可见": "事前公布到期日", "独立日数": 600, "按量成交": "每次 10 张"}
    first = {"题": "结算顺_1_0_1_2_0_0", "理": "到期必须结算", "开考": started, "结论": "没看清",
             "差": "成交天数不足" if started else "识别率不足", "再开": 650, "成绩": None, "净t": None}
    if started:
        first.update(proof)
    def check(before, after):
        return list(repo["development"](before, {"到期": after}))
    assert not check({}, first)
    second = dict(first, 开考=False, 差="及格线提高后识别率不足", 有数天数=650)
    del second["再开"]
    old = {"到期": first}
    assert not check(old, second)
    assert check({}, second)
    for change in ({"题": "另题"}, {"理": "另一个理由"}, {"有数天数": 649}, {"成绩": 0}, {"差": ""}, {"再开": 900}, {"结论": "停"}):
        assert check(old, second | change)
    assert check({}, first | {"净t": 0})
    if started:
        for key in proof:
            assert check({}, first | {key: None})
            assert check(old, second | {key: None})
