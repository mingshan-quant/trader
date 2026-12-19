"""已核准本机轮次的部署文件生成器。仅打包本地轻量入口，保留版本和授权登记。"""
from pathlib import Path
import os
import plistlib
import sys

from ops.board import replace_file

LABEL = "org.mingshan.quant.check"
FILES = ("ops/dispatch/junshi.py","ops/dispatch/runtime_check.py",
         "ops/board.py","ops/risk_feed.py","ops/handoff.py","ops/review/instructions.py","ops/dispatch/__init__.py","ops/dispatch/state.sql",
         "ops/dispatch/child.py","ops/dispatch/versions.py","ops/dispatch/subscription.py",
         "ops/dispatch/receipts.py","ops/dispatch/github_merge.py","ops/dispatch/local.py","ops/host.py")


def install_files(project, state, agent_dir, *, python=sys.executable, interval=60):
    """由持锁的施工轮次调用，首次加载和更新后的回读在本机运维环节执行。"""
    import json
    root=Path(project).resolve()
    state=Path(state).resolve()
    config=json.loads((state/"host.json").read_text())
    if (root!=Path(config["root"]).resolve() or root in state.parents or root==state
            or state.stat().st_uid!=os.getuid() or state.stat().st_mode & 0o077):
        raise ValueError("未核准的项目路径或权限")
    if type(interval) is not int or interval<1:
        raise ValueError("检查周期错误")
    stage=state/'host'
    for name in FILES:
        data=(root/name).read_text()
        if name.endswith('.py'):
            compile(data,name,"exec")
        (stage/name).parent.mkdir(parents=True,mode=0o700,exist_ok=True)
        replace_file(stage/name,data)
    target=Path(agent_dir)/(LABEL+'.plist')
    spec=dict(Label=LABEL,ProgramArguments=[python,"-B","-m","ops.host"],
              WorkingDirectory=str(stage),Umask=0o077,ProcessType="Background",
              EnvironmentVariables=dict(PATH=config["path"],LANG="en_US.UTF-8",DISABLE_AUTOUPDATER="1"),
              StandardOutPath="/dev/null",StandardErrorPath="/dev/null",
              RunAtLoad=True,StartInterval=interval)
    if target.exists() and plistlib.loads(target.read_bytes()).get("Label")!=LABEL:
        raise ValueError("拒绝覆盖无关系统任务")
    replace_file(target,plistlib.dumps(spec).decode())
    return target
