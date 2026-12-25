#!/bin/bash
# 自动换版的五条验收，丞相上用 root 跑这个分支的，约 35 分钟，放后台免得断线就停：
#   HOME=放 risk 和 exchange 的目录 nohup bash ops/deploy/accept.sh > /tmp/accept.log 2>&1 &
# 最后一行是「五条都过」才算过。哪条不过就停在哪条，退出非 0。避开 UTC 00:20 到 00:50，那时在对答案，内存不够。正式的仓正好这时进出，会判成不同，重跑一遍。
# 另起项目 accept，main、交易库、净值账都在 ~/runtime/accept，配置和 compose 写死模拟。正式的容器、库、账不碰，真账户只读，和演练一样。
# 仓是直接写进模拟库的，不经下单接口。模拟的仓不在交易所，有仓以后守护只会说 hold，换版要等满 LIMIT 秒。
set -euo pipefail
here=$(cd "$(dirname "$0")/../.." && pwd)
export DOCKER_CONFIG=${DOCKER_CONFIG:-$HOME/.docker} P=accept LIMIT=${LIMIT:-240} MISS=${MISS:-90}
keys=$HOME/exchange
export HOME=$HOME/runtime/accept
strategy=user_data/strategies/BouncePair.py main=$HOME/deploy/main

# 正式两个容器加这里四个，内存不够会把实盘挤掉。
free=$(sed -n 's/^MemAvailable: *\([0-9]*\) kB$/\1/p' /proc/meminfo 2> /dev/null || true)
[ "${free:-9999999}" -gt 1200000 ] || { echo "空闲内存不到 1.2 GB，不跑"; exit 1; }

box() { docker ps -q --filter "label=com.docker.compose.project=$P" --filter label=com.docker.compose.oneoff=False ${1:+--filter "label=com.docker.compose.service=$1"}; }
when() { docker inspect -f '{{.State.StartedAt}}' "$(box freqtrade)" "$(box guard)"; }
live() { docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' $(box) | sort -u; }  # 两个容器该是同一个目录
dc() { docker compose -p "$P" -f "$(live)/compose.yaml" "$@"; }
edit() { sed "$1" "$2" > "$HOME/edit" && cat "$HOME/edit" > "$2"; }
merge() { git -C "$main" commit -qam "$1"; }  # 当作合进 main
tick() { bash "$here/ops/deploy/deploy.sh"; }
on_main() { [[ $(live) == "$HOME/deploy/$(git -C "$main" log -1 --format=%H)-"* ]]; }
until_ok() { local i; for i in $(seq 60); do "$@" && return; sleep 5; done; echo "等不到：$*"; return 1; }
speaks() { [[ $(docker logs "$(box guard)" 2>&1 | grep -xE 'ready|flat|hold|halt' | tail -n 1) =~ ^($1)$ ]]; }
trade() {  # 老仓：止损单编号，成交时刻，按 20 小时该平的时刻
  docker exec "$(box guard)" python -c 'import json
for t in json.load(open("user_data/risk/trades.json")):
    if t["is_open"]: print(*[o["order_id"] for o in t["orders"] if o["is_open"]], t["open_fill_timestamp"], t["open_fill_timestamp"] + 72000000)'
}
clean() { for p in accept-drill accept; do docker ps -aq --filter "label=com.docker.compose.project=$p" | xargs -r docker rm -f > /dev/null; docker network rm "${p}_default" > /dev/null 2>&1 || true; done; }

trap 'code=$?; clean; if [ $code -eq 0 ]; then rm -rf "$HOME"; echo "五条都过"; else echo "没过，停在上面这条，文件留在 $HOME"; fi; exit $code' EXIT
clean
rm -rf "$HOME"
mkdir -p "$HOME/deploy/first-0" "$HOME/risk" "$HOME/runtime/state"
ln -s "$keys" "$HOME/exchange"
git clone -q "$here" "$main"
git -C "$main" config user.name accept
git -C "$main" config user.email accept
cd "$main"
edit 's/"dry_run": false/"dry_run": true/' user_data/config-production.public.json
edit 's/environment: {FREQTRADE__API/environment: {FREQTRADE__DRY_RUN: "true", FREQTRADE__API/; s/LIVE_GUARD: "1"/LIVE_GUARD: "0", GUARD_SECONDS: "30"/' ops/compose.yaml
merge 隔离
git archive HEAD user_data/strategies user_data/config-production.public.json ops/compose.yaml ops/risk | tar -xC "$HOME/deploy/first-0"
first() { docker compose -p "$P" -f "$HOME/deploy/first-0/ops/compose.yaml" "$@"; }
grep -q '"dry_run": true' user_data/config-production.public.json  # 三处都写死了模拟才往下，守护也就一张单不发
grep -q 'FREQTRADE__DRY_RUN: "true"' <<< "$(first config)"
grep -q 'LIVE_GUARD: "0"' <<< "$(first config)"
chown -R 1000:1000 "$HOME/risk" "$HOME/runtime"
[ "$(first run --rm -T guard --init < /dev/null)" = initialized ]
first up -d
until_ok speaks 'ready|hold'
until_ok test -s "$HOME/risk/trades.json"

echo "一、没变化，容器启动时间不变"
was=$(when)
tick
echo '# accept' >> README.md; git add README.md; merge 无关
tick
[ "$(when)" = "$was" ]

echo "二、换了文件，容器里读到的策略摘要等于 main"
echo '# accept 2' >> $strategy; merge 二
tick
on_main
[ "$(docker exec "$(box freqtrade)" sha256sum "/freqtrade/$strategy" | cut -c1-64)" = "$(git show "HEAD:$strategy" | sha256sum | cut -c1-64)" ]

echo "三、带仓换，止损单编号和平仓时间不变，守护代码也换"
f=$(box freqtrade)
docker stop "$f" > /dev/null
# 止损单编号别用 dry 开头：Freqtrade 每次启动都把那样的作废重挂，编号就变了。
dc run --rm -T --no-deps --entrypoint python freqtrade -B - <<'PY'
import ccxt
from datetime import UTC, datetime, timedelta
from freqtrade.persistence import Order, Trade, init_db
init_db("sqlite:///user_data/tradesv3.sqlite")
pair, now, rate = "AAVE/USDT:USDT", datetime.now(UTC), float(ccxt.binanceusdm().fetch_ticker("AAVE/USDT:USDT")["last"])
common = dict(ft_pair=pair, symbol=pair, ft_amount=0.1, amount=0.1, ft_price=rate, price=rate, average=rate, cost=0.1 * rate, order_type="market")
trade = Trade(pair=pair, base_currency="AAVE", stake_currency="USDT", exchange="binance", strategy="BouncePair", enter_tag="FailedBounce", timeframe=60,
              is_open=True, is_short=True, trading_mode="futures", leverage=1, amount=0.1, amount_requested=0.1, stake_amount=0.1 * rate, max_stake_amount=0.1 * rate,
              open_rate=rate, open_date=now, fee_open=0.0005, fee_close=0.0005, amount_precision=0.1, price_precision=0.01, precision_mode=4, precision_mode_price=4,
              contract_size=1, orders=[
    Order(**common, ft_order_side="sell", side="sell", ft_is_open=False, status="closed", order_id="accept-entry", filled=0.1, remaining=0, order_date=now, order_filled_date=now),
    Order(**dict(common, average=None), ft_order_side="stoploss", side="buy", ft_is_open=True, status="open", order_id="accept-stop", filled=0, remaining=0.1,
          order_date=now - timedelta(hours=1))])
trade.recalc_open_trade_value()
trade.adjust_stop_loss(rate, -0.05, initial=True)
trade.orders[1].stop_price = trade.stop_loss  # 照抄它取整后的价，差一个最小价位，Freqtrade 一启动就换掉止损单
Trade.session.add(trade)
Trade.commit()
PY
docker start "$f" > /dev/null
until_ok grep -q accept-stop "$HOME/risk/trades.json"
row=$(trade); echo "$row"
echo '# accept 3' >> ops/risk/halt.py; echo '# accept 3' >> $strategy; merge 三
tick
on_main
[ "$(trade)" = "$row" ]

echo "四、带仓换坏版（给老仓换止损单，一碰老仓就报错），自动退回，之后不再试"
good=$(live)
back() {  # 参数是第几个坏版
  if tick; then false; fi
  [ "$(live)" = "$good" ]
  [ "$(ls "$HOME"/risk/events/deploy-????????.json | wc -l)" -eq "$1" ]
  [ "$(grep -o '"user_data/strategies"' "$HOME/risk/deploy.json" | wc -l)" -eq $(($1 + 1)) ]  # 现版自己占一条
}
printf '%s\n' '    def custom_exit(self, **kwargs): raise KeyError("bad")  # 坏：有仓就报错 # bad' >> $strategy; merge 四甲
back 1
edit '/# bad$/d' $strategy
printf '%s\n' '    use_custom_stoploss = True  # bad' '    def custom_stoploss(self, **kwargs): return -0.02  # 坏：换止损 # bad' >> $strategy; merge 四乙
back 2
was=$(when)
tick
[ "$(when)" = "$was" ]

echo "五、锁着换，halt 还在，峰值不退"
g=$(box guard)
docker stop "$g" > /dev/null
dc run --rm -T --no-deps --entrypoint python guard -B - <<'PY'
import hashlib, json, pathlib
from ops.risk.nav import encode
r = pathlib.Path("user_data/risk"); j = r / "journal.ndjson"; x = json.loads(j.read_text()); del x["digest"]
x["state"]["nav"]["peak"] = "2"; x["digest"] = hashlib.sha256(encode(x)).hexdigest()
j.write_bytes(encode(x) + b"\n"); (r / ".tip").write_text(x["digest"])
PY
docker start "$g" > /dev/null
until_ok test -e "$HOME/risk/halt"
until_ok speaks 'flat|halt'
lock=$(cat "$HOME/risk/halt")
edit '/# bad$/d' $strategy; echo '# accept 5' >> $strategy; merge 五
tick
on_main
[ "$(cat "$HOME/risk/halt")" = "$lock" ]
grep -q '"peak":"2"' "$HOME/risk/journal.ndjson"
[ ! -s "$HOME/risk/.writer" ]
