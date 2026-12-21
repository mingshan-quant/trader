# MX01 已停止的开发实验

用 Freqtrade 2026.11 和 transfer/data.sha256 核对过的 25 币开发资料。market.py 只冻结交易所公开规格，行情、资金费与回测用原生实现。根目录运行，P 为对应 Python，X 为含 futures 子目录的 binance 数据目录。run.sh 原窗最后一笔止于 47 小时，固定持时复算按预期拒算。补证只追同一笔至 48 小时。逐笔为补证模拟，未实测成交。已有 ZIP 时用新目录，勿覆盖。

```sh
export P X
S=ops/research/replayMX01
export D=$(mktemp -d)
mkdir "$D/tail"
cp "$S"/{MX01.py,market.py,data.json} "$D/"
bash "$S/run.sh"
bash "$S/tail/run.sh"
D="$D/tail" bash "$S/maxCheck.txt"
(cd "$D" && "$P" -B - "$X" < "$OLDPWD/$S/volume-check.txt")
```

lag.txt 和 signal.txt 是已有数据的诊断命令记录。前者需 FB 指向 FailedBounce_20250501-20250901 的原生用户目录，核对 R-FB01 原导出与五个行情摘要。后者需将 A 指到 #77 固定快照目录，数据目录指向上述 X，核对 VD01 机会计数。两者均不参与策略执行。
