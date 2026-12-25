"""原生缺口：用隔离样例确认规则冲突和越界引用确实被拒绝。"""
import ast, re, shutil, subprocess
from pathlib import Path
import runpy

import pytest

repo = runpy.run_path(".github/check_repo.py")


@pytest.mark.parametrize("file,content", [
    ("extra", ""), ("a/AGENTS.md", ""), ("a/CLAUDE.local.md", ""),
    ("CLAUDE.md", ""), ("AGENTS.override.md", ""), ("README.md", "[依据](missing.md)"),
    ("user_data/strategies/A.py", "from ops.board import add"),
    ("user_data/strategies/A.py", "import B as other"),
    ("user_data/strategies/A.py", "x._exchange"),
    ("user_data/strategies/A.py", "x._api"),
    ("user_data/strategies/A.py", "fapiCall()"),
])
def test_reject(tmp_path, monkeypatch, file, content):
    monkeypatch.chdir(tmp_path)
    path = Path(file)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    assert list(repo["check"](path, set(), {"ops", "B"}))


def test_private():
    for secret in ("-----BEGIN " + "OPENSSH PRIVATE KEY-----", ".".join(["192","0","2","1"]), ":".join(["2001", "db8", "", "1"])):
        assert repo["sensitive"](secret)
    for text in ("0.0.0.0", "127.0.0.1", "x[::8]", "x[0][384::96]"):
        assert not repo["sensitive"](text, True)
    assert not list(repo["strategy"](Path("a.py"), ast.parse('"_exchange"'), set()))


def test_mainline_is_where_the_branch_left(tmp_path):
    # 照 ci.yml 那一行真取一次主线。别人刚合入的新测试，没追平的分支不拿来跑；追平以后要跑到。
    line, = re.findall(r'git worktree add --detach "\$RUNNER_TEMP/mainline" .+', Path(".github/workflows/ci.yml").read_text())
    assert '"$(git merge-base "$BASE" HEAD)"' in line
    if not shutil.which("git"): return  # 官方镜像里没有 git，只核到上面这句；有 git 的机器往下真跑
    script = f"""export GIT_AUTHOR_NAME=x GIT_AUTHOR_EMAIL=x GIT_COMMITTER_NAME=x GIT_COMMITTER_EMAIL=x GIT_CONFIG_GLOBAL=/dev/null
git init -q -b main; echo 旧 > 旧测试; git add .; git commit -qm 旧; git checkout -q -b pr; git commit -q --allow-empty -m 改
git checkout -q main; echo 新 > 新测试; git add .; git commit -qm 新; BASE=$(git rev-parse HEAD); git checkout -q pr
RUNNER_TEMP=$PWD/没追平; {line} >&2; git merge -q -m 追平 main; RUNNER_TEMP=$PWD/追平; {line} >&2"""
    subprocess.run(["/bin/sh", "-ec", script], cwd=tmp_path, check=True, capture_output=True)
    assert [{file.name for file in (tmp_path/name/"mainline").iterdir()} - {".git"} for name in ("没追平", "追平")] == [{"旧测试"}, {"旧测试", "新测试"}]


CI, RECHECK = (Path(".github/workflows", f).read_text() for f in ("ci.yml", "recheck.yml"))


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
    assert skipped("部署3", "README.md", "ops/board.py", "tests/test_board.py", "ops/research/登记.json") and not skipped("其余", "README.md")
    # 查改动的命令失败，要红，不能当成没碰。
    assert subprocess.run(["bash", "-e", "-c", f"BASE=x PART=部署1\ngit() {{ return 1; }}\n{lines}"], env=dict(PATH="/usr/bin:/bin")).returncode
    # 搬走也算碰了。git 默认只列改名后的新路径，deploy.sh 搬出名单就会被当成没碰。
    assert "diff --no-renames --name-only" in lines
    if not shutil.which("git"): return  # 官方镜像里没有 git，只核到上面这句；有 git 的机器往下真跑
    script = f"""export GIT_AUTHOR_NAME=x GIT_AUTHOR_EMAIL=x GIT_COMMITTER_NAME=x GIT_COMMITTER_EMAIL=x GIT_CONFIG_GLOBAL=/dev/null
git init -q -b main; mkdir -p ops/deploy; echo 换版 > ops/deploy/deploy.sh; git add .; git commit -qm 旧
BASE=$(git rev-parse HEAD) PART=部署1; git mv ops/deploy/deploy.sh ops/deploy.sh; git commit -qm 搬走
{lines}echo 照跑"""
    assert "照跑" in subprocess.run(["bash", "-e", "-c", script], cwd=tmp_path, check=True, capture_output=True, text=True).stdout


@pytest.mark.parametrize("part,again,code", [("success", "success", 0), ("success", "failure", 1), ("failure", "success", 1), ("success", "cancelled", 1), ("success", "skipped", 1)])
def test_recheck_blocks_merge(part, again, code):
    # 规则集只认 ci。独验重算红了、被取消、没跑，ci 都要红。重算由 ci.yml 调用，自己不带触发和并发，免得把自己取消。
    assert "\non:\n  workflow_call:\n" in RECHECK and "\nconcurrency:" not in RECHECK and "  recheck:\n    uses: ./.github/workflows/recheck.yml\n" in CI
    job = CI.split("\n  ci:\n")[1]
    assert "    needs: [part, recheck]\n    if: always()\n" in job
    assert subprocess.run(["bash", "-e", "-c", job.split("run: |\n")[1]], env=dict(RESULT=part, RECHECK=again, PATH="/usr/bin:/bin")).returncode == code


@pytest.mark.parametrize("tags,code", [("{0}\trefs/tags/独验-D-01", 0), ("{1}\trefs/tags/甲\n{0}\trefs/tags/独验-D-01^{{}}", 0), ("{1}\trefs/tags/独验-D-01", 1), ("", 1)])
def test_exam_needs_tag(tmp_path, tags, code):
    # 考卷那个提交没有标签就红。没人指着的提交，GitHub 过一阵就取不到，以后再也重算不了。
    ours, other = "a" * 40, "b" * 40
    lines = re.search(r'          commit=.+?\n          fi\n', RECHECK, re.S)[0]
    assert RECHECK.index("recheck.py\" 备") < RECHECK.index(lines) < RECHECK.index("docker pull")
    script = f'KEY=D-01 OUT={tmp_path}\njq() {{ echo {ours}; }}\ngit() {{ cat <<< "$TAGS"; }}\n{lines}'
    done = subprocess.run(["bash", "-e", "-c", script], env=dict(TAGS=tags.format(ours, other), PATH="/usr/bin:/bin"), capture_output=True, text=True)
    assert done.returncode == code and ("打标签 独验-D-01" in done.stdout) == bool(code)
