# 明山量化

[施工令](Dajiangjun.md) · [手册](AGENTS.md) · [研究结果](ops/research/README.md)

## 从 main 到运行版本

1. 只用通过 ci 和军师独审后合入 main 的提交。在两机核对提交和文件。研究、CI 和配置提交本身不会启动实盘。
2. Mac mini 按 [launchd 定义](ops/launchd/) 替换 `@HOME@`，用该提交的 ops 运行派工与独立备份。用户登录后，定时任务读取原状态目录的 next.json 和 wake，继承写锁调用订阅 CLI。新事项写入原记录并更新 wake 的修改时间。备份独立读取 risk 快照和事件。
3. 丞相从 main 取同一提交，用 [Docker Compose](ops/compose.yaml) 的固定官方镜像。私有配置只在本机，交易库、净值和锁独立持久化。私有配置只提供交易所凭据与同机 REST，禁止覆盖交易规则。先用 show-config 和 list-strategies 核实最终配置和策略。只有首次起算才显式初始化份额，重启不重建。
4. 核完五项适用证据才使用这份 Compose 启动唯一交易进程及同机守护。换版前以 SQLite .backup 留存交易库并核查持仓、止损和锁。启动后对照 main 读回镜像摘要、策略、配置、进程及交易所状态。运行时无需 Mac 连通。

## 持续研究与接续

按明山最新持续令，交接后研究继续。每次 launchd 检查持有原写锁后，先读本机 next.json 中的 research 数组。按原题号保留能做的题，等待样本的条件和复查时间仍记在阶段验收。没有现成题时从全成本结果出下一题并验证。next 为零或未来复查时间都不能单独停调。

只有明确的 stop 原因允许暂停。只有 Codex 客户端明确返回额度用尽与未来重置时间才暂停到该时刻，军师单方受限时其余工作继续。有可做题时本人验证只影响相关项。整轮等待本人验证必须有未来复查时间，否则下一次检查照常续做。20% 全停等待明山。只有明山本人明确下令解除且持锁的大将军完成并核实解除后，该轮才更新原 wake 唤醒复查。轮中有新 wake 事件时优先唤起核验。恢复施工不会解除全停。暂停原因写明山看板，旧版只有 next 的记录按持续施工接续。每次完成保留 checkpoint 和未结研究，不因合并或移交结束。原生 launchd 提供定时，codex exec 提供结构化回执，两者都不判断哪些题可做。旧入口在有题但 next 为零或远期时，两例均未调用客户端。

## 三个缺口

- Freqtrade 2026.11 的 MaxDrawdown 只看已平仓，原生全局锁会到期。守护按含浮动盈亏的权益、划转和峰值永久锁定。全停时一个合约失败不能阻断其他合约，逐笔调用唯一进程的公开退出接口，由交易所确认。
- 桌面定时依赖应用运行。launchd 管时钟，派工只补跨轮写锁、唤醒和接续。独立复制全停状态，避免模型长任务阻断备份。
- 交易客户端没有跨机写入本机看板的功能。这里只保留事件导入、去重和写入，日归档由当轮处理。

## 部署与自动读回

只从两机各自的 `main` 工作树发布。运行入口是下面对应的整组 Bash 原生命令，禁止单独运行其中的启动行，部署和读回一起执行。失败时把失败的机器、提交和差异记入明山看板，不能把提交相同记成运行一致。维护期间保留研究原始数据、复核回执、凭据、交易库、净值和锁。未在下列范围的项目服务、定时项或安装脚本须逐项核清再退役。Mac 的研究环境用 Freqtrade 2026.11、CCXT 4.5.98，客户端版本及路径见 launchd 定义。

Mac 在已快进到获准 main 的工作树中持轮次写锁操作。由正在运行的派工进程持锁时不卸载它，涉及启动项变化的部署留给该进程交接后的轮次。启动项无需更换时只更新主线文件，不重启任务。

```bash
(
set -euo pipefail
trap 'echo "Mac 部署或读回失败" >&2' ERR
test "$(git branch --show-current)" = main
test "$(git rev-parse HEAD)" = "$(git ls-remote --exit-code origin refs/heads/main | cut -f1)"
test -z "$(git status --porcelain --untracked-files=all -- AGENTS.md Dajiangjun.md ops)"
dst="$HOME/Library/Application Support/mingshan-quant/host"
test -f "$dst/../next.json"
if ! sed "s|@HOME@|$HOME|g" ops/launchd/org.mingshan.quant.check.plist | cmp -s - "$HOME/Library/LaunchAgents/org.mingshan.quant.check.plist"; then
  job=$(launchctl print "gui/$(id -u)/org.mingshan.quant.check" 2>/dev/null || true)
  if grep -Eq '^[[:space:]]*pid = [0-9]+' <<<"$job"; then echo "本轮仍在运行，交接后更换启动定义" >&2; exit 1; fi
fi
for f in AGENTS.md Dajiangjun.md ops/board.py ops/backup.py ops/dispatch/__main__.py; do
  cmp -s "$f" "$dst/$f" || install -m 600 "$f" "$dst/$f"
  cmp "$f" "$dst/$f"
done
domain=gui/$(id -u)
for label in org.mingshan.quant.check org.mingshan.quant.backup; do
  p="$HOME/Library/LaunchAgents/$label.plist"
  if ! sed "s|@HOME@|$HOME|g" "ops/launchd/$label.plist" | cmp -s - "$p"; then
    if launchctl print "$domain/$label" >/dev/null 2>&1; then launchctl bootout "$domain" "$p"; fi
    sed "s|@HOME@|$HOME|g" "ops/launchd/$label.plist" >"$p"
  fi
  launchctl print "$domain/$label" >/dev/null 2>&1 || launchctl bootstrap "$domain" "$p"
  sed "s|@HOME@|$HOME|g" "ops/launchd/$label.plist" | cmp - "$p"
  launchctl print "$domain/$label" | grep -F "working directory = $dst"
  launchctl print "$domain/$label" | grep -F "run interval = 60 seconds"
  module=ops.dispatch
  if [ "$label" = org.mingshan.quant.backup ]; then module=ops.backup; fi
  launchctl print "$domain/$label" | grep -F "$module"
done
git rev-parse HEAD
shasum -a 256 "$dst"/{Dajiangjun,AGENTS}.md
)
```

丞相仅在符合施工令、持仓和委托能接续、已备份、现场全停验收完成后运行整组。先在未挂载运行目录的独立检出中核准提交，避免拉取动作修改运行中的挂载。只有实际换版才执行这组命令，研究和文档更新不重启。只改挂载文件时 Compose 不一定重建旧进程，实际换版必须用 --force-recreate 重新载入两项服务，不删卷。服务配置哈希、镜像引用和镜像 ID 各自比对。凭据文件只在本机核查，不打印。以下命令在已更新到获准提交的部署目录执行。

```bash
(
set -euo pipefail
trap 'echo "丞相部署或读回失败" >&2' ERR
test "$(git rev-parse HEAD)" = "$(git ls-remote --exit-code origin refs/heads/main | cut -f1)"
test -z "$(git status --porcelain --untracked-files=all)"
test -f "$HOME/exchange/ft.json"
# 先以部署用户准备挂载目录，避免由 Docker 创建为 root 属主。已有状态原样保留。
mkdir -p -m 700 "$HOME/runtime/state" "$HOME/risk"
test -w "$HOME/runtime/state" && test -w "$HOME/risk" || exit 1
sudo -n systemctl start docker.service
compose=(sudo -n HOME="$HOME" docker compose -f ops/compose.yaml)
image=$("${compose[@]}" config --images | sort -u)
check_effective_config() {
  sed '1d' | python3 -I -c '
import json, subprocess, sys
expected = json.loads(subprocess.check_output(["git","show","HEAD:user_data/config-production.public.json"]))
actual = json.load(sys.stdin)
for key in ("api_server", "config_files", "internals"):
    actual.pop(key, None)
for key in ("key", "secret"):
    actual["exchange"].pop(key, None)
if actual != expected:
    sys.exit("有效配置偏离 main")'
}
sudo -n docker image inspect -f '{{.Id}}' "$image"
# 同一镜像的默认用户运行两个服务。启动前按各自可写挂载实测，不碰已有账、锁或交易库。
for dir in "$HOME/runtime/state" "$HOME/risk"; do
  sudo -n docker run --rm --pull never --network none --entrypoint sh \
    --mount "type=bind,src=$dir,dst=/probe" "$image" -ec \
    'probe=$(mktemp /probe/.write.XXXXXXXX); echo ok > "$probe"; test "$(cat "$probe")" = ok; unlink "$probe"; id -u'
done
"${compose[@]}" run --rm -T --no-deps freqtrade show-config --config /opt/config.json --config /run/secrets/ft.json | check_effective_config
"${compose[@]}" up -d --wait --pull never --no-build --force-recreate
"${compose[@]}" exec -T freqtrade freqtrade show-config --config /opt/config.json --config /run/secrets/ft.json | check_effective_config
for service in freqtrade guard; do
  id=$("${compose[@]}" ps -q "$service")
  test "$(sudo -n docker inspect -f '{{.State.Running}}' "$id")" = true
  test "$(sudo -n docker inspect -f '{{.Config.Image}}' "$id")" = "$image"
  test "$(sudo -n docker inspect -f '{{.Image}}' "$id")" = "$(sudo -n docker image inspect -f '{{.Id}}' "$image")"
  test "$(sudo -n docker inspect -f '{{index .Config.Labels "com.docker.compose.config-hash"}}' "$id")" = "$("${compose[@]}" config --hash "$service" | awk '{print $2}')"
done
"${compose[@]}" exec -T freqtrade cat /opt/config.json | cmp - <(git show HEAD:user_data/config-production.public.json)
"${compose[@]}" exec -T freqtrade cat /freqtrade/user_data/strategies/FailedBounce.py | cmp - <(git show HEAD:user_data/strategies/FailedBounce.py)
for f in halt.py nav.py; do "${compose[@]}" exec -T guard cat "/freqtrade/ops/risk/$f" | cmp - <(git show "HEAD:ops/risk/$f"); done
git rev-parse HEAD
"${compose[@]}" ps
)
```

启动前后各核一次脱敏合并配置，和 Git 提交原文对照，未启动时不执行上面的实盘命令。容器存在只说明进程状态。再用本机 Freqtrade 的 `/show_config` 和交易所读回核对有效策略、配置、持仓及保护。未读回就记未核，不把文件一致写成成交或全停联验通过。
