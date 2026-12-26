#!/bin/bash
# 丞相自动换版。main 上那四处和现场不同就换，核不过退回上一版。由 mingshan-deploy.timer 起，手动也用 systemctl start mingshan-deploy，同时只会有一个。
# 现场是两个容器正在用的目录，从容器标签读。每一版另建目录 ~/deploy/提交号-开始时间，换版和退回都是换目录起容器，用着的目录一个字不改，
# 所以容器自己重启也跑不上没核过的文件。~/deploy/live 指着现场，对答案的定时器从那里起。交易库、净值、峰值、锁在 ~/runtime/state 和 ~/risk，换版和退回都不动。
# 停住了谁解除：坏版记在 risk/deploy.json 的 bad，合入新改动就接着换，要原样再试由大将军删掉那一条。等平仓、等币安、等镜像、main 读不全的，
# 正在对答案的，还有不怪新版的（正好开仓，守护正好停发，退回旧版也一样停发或断网），下一次定时自己再来。现场和 main 差满 3 小时，Mac mini 上的 ops.backup 叫大将军。现场没在跑就不动，由大将军起。人要手动退回，先停定时器。
set -uo pipefail
umask 022
export LC_ALL=C
# 项目名；读回、模拟盘一轮、和换前不同要站住多久、多久看一次，单位秒。换版时止损正好成交，新版起来到写出平仓记录最多两分钟，所以不同站住三分钟才算。
P=${P:-mingshan} LIMIT=${LIMIT:-900} ROUND=${ROUND:-180} MISS=${MISS:-180} STEP=${STEP:-10}
D=$HOME/deploy R=$HOME/risk
# 限频（429、418）的报错只带币安的 -1003，不带错误类名，也当断网等。
NET='"code":-1003|[^0-9.]4(18|29) +(Too|I)|NetworkError|RequestTimeout|ExchangeNotAvailable|OnMaintenance|DD[oO][sS]Protection|RateLimitExceeded|OperationFailed'
FOUR=(user_data/strategies user_data/config-production.public.json ops/compose.yaml ops/risk)
# 一个路径一个 SHA-256，目录连文件名一起算。现场、main 和容器里都用这一段。
SUM='for p; do if [ -d "$p" ]; then (cd "$p" && find . -type f ! -path "*/__pycache__/*" -exec sha256sum {} + | LC_ALL=C sort -k2) | sha256sum; else sha256sum < "$p"; fi; done | cut -c1-64'

dc() { timeout 300 docker compose -p "$P" -f "$1/ops/compose.yaml" "${@:2}"; }
dr() { timeout 300 docker compose -p "$P-drill" -f "$D/.next/ops/compose.yaml" -f "$D/.next/ops/compose.drill.yaml" -f "$D/.oom.yaml" "$@"; }
four() { sh -c "$SUM" - "${FOUR[@]/#/$1/}"; }
most() { tr -d '[:space:]' < "$1/user_data/config-production.public.json" | grep -o '"max_open_trades"[^,}]*'; }  # 最多仓数，不管空格和换行
guards() { sh -c "$SUM" - "$1/ops/risk" "$1/ops/compose.yaml"; }  # 守护的代码和镜像
stamp() { printf '{"user_data/strategies":"%s","user_data/config-production.public.json":"%s","ops/compose.yaml":"%s","ops/risk":"%s"}' $(four "$1"); }
boxes() { docker ps -q --filter "label=com.docker.compose.project=$1" --filter label=com.docker.compose.oneoff=False ${2:+--filter "label=com.docker.compose.service=$2"}; }
# 守护现在的状态。它只在状态改变时写一行，停发原因和连接报错夹在中间，不算。ready 还要许可没过期，防拿旧的一句放行。
# 直接读容器原文：丞相的 compose logs 关了颜色也带清行符。
state() {
  local id since word risk=$R until=''
  [ "$1" = "$P" ] || risk=$HOME/runtime/drill/risk
  id=$(boxes "$1" guard); since=${2:-$(docker inspect -f '{{.State.StartedAt}}' "$id")} || return
  word=$(timeout 30 docker logs --since "$since" "$id" 2>&1 | grep -xE 'ready|flat|hold|halt' | tail -n 1)
  [ "$word" != ready ] || { read -r until < "$risk/.writer"; [ "${until:-0}" -ge "$(date +%s)" ]; } 2> /dev/null || return
  echo "$word"
}
# 在跑的容器从哪个目录、用哪个镜像起的，一个一行。
from() {
  boxes "$P" "${1-}" |
    xargs -r docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}} {{.Config.Image}}'
}
# 退回时坏版可能还活着，或只换回一只。目录和镜像都要是目标版。
running() {
  local image actual
  image=$(dc "$1" config --images | sort -u) && [ -n "$image" ] &&
    actual=$(from) && [ "$actual" = "$1/ops $image"$'\n'"$1/ops $image" ]
}
# 容器能写 risk，root 不直接往里写，防顺着软链盖掉别的文件。
save() { printf '%s\n' "$1" > "$D/.save" && mv "$D/.save" "$R/deploy.json"; }
event() {  # 异机备份按文件名去重，同名只写一次
  [ -e "$R/events/$1.json" ] || { printf '{"id":"%s","ts":%s,"kind":"deploy","reason":"%s"}\n' "$1" "$(date +%s)" "$2" > "$D/.event" && mv "$D/.event" "$R/events/$1.json"; }
}
later() {
  echo "先不换：$1"
  exit 0
}
broken() {
  echo "坏版：$1"
  save "$(sed "s|\"bad\":\[[^]]*\]|\"bad\":[${bad:+$bad,}$next]|" <<< "$book")"
  event "deploy-$id" "$1"
}

# 看持仓、交易所止损单、没平的单、峰值和锁。用旧版的镜像起一次性容器去看，新版坏成什么样都看得见。
# 给了新配置，先核没平的标签；没给换前的样子就打印现在的样子，给了就比。退出码 2 和换前不同，3 有仓的候选不在新配置的撤下里，10 峰值或锁倒退，75 连不上币安。
look() {
  dc "$old" run --rm -T --no-deps --entrypoint python guard -B - "$1" "$2" "$3" "${4-}" "$(cat "$old/user_data/config-production.public.json")" <<'PY'
import ccxt, fcntl, inspect, json, os, sys
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
before, since, config, rollback, active = sys.argv[1:]
risk = Path("user_data/risk")
damaged = set()

def compare(was, peak, locks):
    floor = Fraction(was["peak"])
    low = Fraction(peak) < floor
    prior = was["locks"]  # 旧版 pending 只记锁名。补写的同名锁不能当成原锁。
    missing = [k for k in prior if k not in locks or isinstance(prior, dict) and locks[k] != prior[k]]
    if not (low or missing): return
    from ops.risk.halt import Guard
    guard = Guard(risk, None, None)
    if missing or "halt" not in prior:
        reason = "换版后净值峰值倒退，请明山处理" if low else "换版后原锁丢失，请明山处理"
        # 断档标记只认第一份。旧镜像只会停发，新守护还能按换前峰值继续盯全停线。
        if low and "peak_floor" in inspect.signature(guard.event).parameters:
            guard.event("continuity", reason, peak_floor=str(floor))
        else:
            guard.event("continuity", reason)
    damaged.update(["峰值"] * low + ["锁 " + k for k in missing])
    if not rollback:
        print("和换前不同：", *damaged)
        sys.exit(10)

def ledger(was):
    # 增险发送前在同一目录取共享锁。从读到退峰到落断档不能插入增险，也不能持锁等网络。
    journal = risk / "journal.ndjson"
    gate = os.open(risk, os.O_RDONLY)
    try:
        if was is not None:
            fcntl.flock(gate, fcntl.LOCK_EX)
        else:  # 只有换前核过账和指纹，才能把这个峰值交给守护盯全停线。
            from ops.risk.nav import snapshot
            _, state, digest, prev = snapshot(journal)
            if (risk / ".tip").read_text() not in (digest, prev or None): raise ValueError
            nav = state["nav"]
        locks = {k: sha256((risk / k).read_bytes()).hexdigest() for k in ("halt", "continuity") if (risk / k).exists()}
        if was is not None:
            # 换前已全停，哪怕新账读不出也要先把锁补回，让守护继续撤平。
            if "halt" not in locks and ("halt" in was["locks"] or "locked" in was["locks"]):
                from ops.risk.halt import Guard
                Guard(risk, None, None).event("halt", "换版后全停锁丢失，请明山处理")
            nav = json.loads(journal.read_bytes())["state"]["nav"]
        if nav["locked"]: locks["locked"] = True
        if was is not None: compare(was, nav["peak"], locks)
        return nav, locks
    finally: os.close(gate)

try:
    was = json.loads(before) if before else None
    if before: ledger(was)  # 断网或交易记录读不出，也要立刻停增险
    key = json.loads(Path(os.getenv("FT_PRIVATE_CONFIG", "/run/secrets/ft.json")).read_bytes())["exchange"]
    ex = ccxt.binanceusdm(dict(apiKey=key["key"], secret=key["secret"]))
    held = {p["symbol"]: [p["symbol"], p["positionAmt"]] for p in ex.fapiPrivateV3GetPositionRisk() if float(p["positionAmt"])}
    algo = ex.fapiPrivateGetOpenAlgoOrders()
    stops = {str(o["algoId"]): [o["symbol"], o["side"], o["quantity"], o["triggerPrice"]] for o in algo}
    with (risk / "trades.json").open("rb") as f:  # 守护整份换文件，时间也从读到的这一份取
        rows, written = json.load(f), os.fstat(f.fileno()).st_mtime_ns // 1_000_000
    nav, locks = ledger(was)  # 读交易所期间也可能退峰或丢锁
except ccxt.OperationFailed:
    print("连不上币安", file=sys.stderr)
    sys.exit(75)
except Exception as e:  # 原文可能带出口地址，日志里只留类别
    sys.exit("看不清：" + type(e).__name__)
if config and not {str(t["enter_tag"]).split(".")[0] for t in rows if t["is_open"]} <= json.loads(config).get("撤下", {}).keys():
    sys.exit(3)
steps = {str(t["trade_id"]): t for t in rows if t["is_open"] and t["enter_tag"] == "ETHBreak" and t["pair"] == "ETH/USDT:USDT" and not t["is_short"]}
now = dict(held=held, stops=stops, peak=nav["peak"], locks=locks,
           written=written, plans=[c["分步"]["ETHBreak"] for c in (json.loads(active), json.loads(config or "{}")) if c.get("position_adjustment_enable") and "ETHBreak" in c.get("分步", {})] if steps else [],
           prior={k: [t["stake_amount"], t["stop_loss_abs"], t["open_rate_requested"]] for k, t in steps.items()},
           steps={k: {o["order_id"]: o["filled"] for o in t["orders"] if o.get("filled")} for k, t in steps.items()},
           trades={str(t["trade_id"]): [t["pair"].split(":")[0].replace("/", ""), t["amount"], t["open_fill_timestamp"], sorted(
               o["order_id"] for o in t["orders"] if o["is_open"] and o["ft_order_side"] == "stoploss")] for t in rows if t["is_open"]})
if not before:
    print(json.dumps(now))
    sys.exit()
stale = written < int(since) * 1000
shut = {str(t["trade_id"]) for t in rows if not t["is_open"]}
gone = {row[0] for key, row in was["trades"].items() if key in shut}  # 交易库里有平仓成交，少了不算不同
# 「减」「收」会撤旧止损换新单。只认换前那份记录写出后成交的卖单，防拿旧成交掩盖丢仓、丢止损。
changed = set()
for key in steps.keys() & was.get("steps", ()):
    from ops.risk.halt import protects
    symbol, amount, at, ids = now["trades"][key]
    _, old, started, previous = was["trades"][key]
    if at != started or symbol not in held or symbol not in was["held"]: continue
    fills = [o for o in steps[key]["orders"] if (o.get("order_filled_timestamp") or 0) > was["written"] and o["filled"]]
    if len(fills) != 1: continue
    sale = fills[0]
    oldfills = was["steps"][key]
    if sale["order_id"] in oldfills or now["steps"][key] != {**oldfills, sale["order_id"]: sale["filled"]}: continue
    if sale["is_open"] or sale["filled"] != sale.get("amount") or sale["ft_order_side"] != "sell" or sale.get("ft_order_tag") not in ("减", "收"): continue
    left, total = Fraction(str(amount)), Fraction(str(old))
    if not 0 < left < total or total - left != Fraction(str(sale["filled"])): continue
    if Fraction(held[symbol][1]) != left or Fraction(was["held"][symbol][1]) not in (total, left): continue
    # 和回放一样，按原生的余仓本钱和数量步长比。只有标签、数量不对的不能算「减」「收」。
    trade = steps[key]
    buys = [o["ft_order_side"] for o in trade["orders"] if o["order_id"] in oldfills and o["ft_order_side"] in ("buy", "sell")]
    trim = sale["ft_order_tag"] == "减"
    if (buys != ["buy"] if trim else buys.count("buy") not in (2, 3) or buys[-1] != "buy"): continue
    if not trade.get("amount_precision") or not trade.get("stake_amount") or not was.get("prior"): continue
    paid, stop, entry = (Fraction(str(n)) for n in was["prior"][key])
    stake = Fraction(str(trade["stake_amount"]))
    if abs(stake - paid * left / total) > Fraction(1, 10**8): continue  # Freqtrade 导出每笔本钱保留八位
    # 升级前后都可能成交，重启后不能用新一轮核验时刻倒推是哪一版。
    shares = 1 if trim else 3
    def matches(plan):
        share = Fraction(str(plan["每份"]))
        return (entry < plan["头"] and paid > (shares + Fraction(1, 2)) * share and stake <= plan["最多"] and
                abs(stake - shares * share) <= shares * share / 100 + Fraction(str(trade["amount_precision"])) * stake / left)
    if not any(map(matches, was["plans"])): continue
    cover = [o for o in algo if o["symbol"] == symbol]
    if len(cover) != 1 or ids != [str(cover[0]["algoId"])] or Fraction(cover[0]["quantity"]) != left or not protects(cover[0], symbol, left): continue
    prior_stop = [Fraction(row[3]) for row in was["stops"].values() if row[0] == symbol]
    if not prior_stop or Fraction(cover[0]["triggerPrice"]) < max(*prior_stop, stop, Fraction(str(trade["stop_loss_abs"]))): continue
    if (prior := was["stops"].get(ids[0])) and Fraction(prior[2]) == left:
        prior[2] = cover[0]["quantity"]  # 换前交易所可能比导出先看到新单，数量只差末尾的零也算相同
    changed.update({("held", symbol), ("trades", key)})
    changed.update(("stops", i) for i in previous if i in was["stops"] and was["stops"][i][0] == symbol and (i not in stops or i in ids))
lost = [f"{name} {key}" for part, name in (("held", "持仓"), ("stops", "止损单"), ("trades", "交易")) for key, row in was[part].items()
        if now[part].get(key) != row and row[0] not in gone and (part, key) not in changed]
if lost:
    print("和换前不同：", *lost)
    sys.exit(1 if rollback and stale else 2)  # 换上时丢止损按 MISS 退，退回后须拿到新导出才能收尾。
if stale:
    sys.exit("还没写出本轮交易记录")
if damaged:  # 退回后补过的锁摘要必然不同，也得先核完交易所和旧版新导出的交易。
    print("和换前不同：", *damaged)
    sys.exit(10)
PY
}

# 重启循环的容器也能在 ps 里看到。只返回这次启动后跑完过一轮的交易容器。
heartbeat() {
  local id since
  id=$(boxes "$P" freqtrade) && since=$(docker inspect -f '{{.State.StartedAt}}' "$id") &&
    [[ $(timeout 30 docker logs --since "$since" "$id" 2>&1) == *"Bot heartbeat"* ]] && echo "$id"
}
# 看新 Freqtrade 自己的日志，防一碰老仓就报错或崩掉的版本：守护和模拟盘都看不出来，平仓却被挡住。停机状态也照发心跳，所以报错也要看。
# 报错连重启前的一起算。策略抛 ValueError、老仓平不掉、断网重试，Freqtrade 只记 WARNING，也算。
# 0 跑完过一轮、没报错。7 是日志里已经有报错，再等也不会好。8 是断网报的错，之后要连着两次心跳（一分钟）没再报才算过。时限照走，防每轮都报断网的坏版一直占着。其余是没好。
ran() {
  local id
  id=$(heartbeat) || { echo "Freqtrade 这次启动还没跑完一轮"; return 1; }
  timeout 30 docker logs "$id" 2>&1 | awk -v net="$NET" '
    function close_record() {  # 报错原文可能带出口地址，只留是谁报的
      if (text ~ /^[^ ]+ - WARNING - Error: .*retrying +in /) { lost = 1; beats = 0 }
      else if (text ~ /^[^ ]+ - (ERROR|CRITICAL) - / || text ~ /^[^ ]+ - WARNING - .*(Strategy +caused +the +following +exception|Unable +to +exit +trade)/) {
        if (text ~ net) { lost = 1; beats = 0 } else bad = head
      }
    }
    { line = $0; sub(/^[0-9-]+ [0-9:,.]+ - /, "", line) }
    match(line, /^[^ ]+ - [A-Z]+ - /) { close_record(); head = substr(line, 1, RLENGTH - 3); text = "" }
    { text = text (text == "" ? "" : " ") line }  # 超过 200 列会折行，报错后面还跟着调用栈，并成一条看
    /Bot heartbeat/ { beats++ }
    END {
      close_record()
      if (bad) { print "Freqtrade 在报错：" bad; exit 7 }
      if (lost && beats < 2) { print "Freqtrade 刚报过断网"; exit 8 }
    }'
}

# 读回一次，最后一行是守护的状态。0 全对，9 只差守护停发，2、10、75 同 look，7、8 同 ran，其余是还没好。先看仓后看日志，币安断着就先算 75。
check() {
  local word rollback=''
  [ "$1" != "$old" ] || rollback=1
  look "$before" "$since" "" "$rollback" || return
  running "$1" || { echo "容器没起齐"; return 1; }
  [ "$(dc "$1" exec -T freqtrade sh -c "$SUM" - /freqtrade/user_data/strategies /opt/config.json < /dev/null
    sh -c "$SUM" - "$1/ops/compose.yaml"
    dc "$1" exec -T guard sh -c "$SUM" - /freqtrade/ops/risk < /dev/null)" = "$(four "$1")" ] || { echo "容器里的摘要不对"; return 1; }
  ran || return
  word=$(state "$P")
  echo "${word:-守护还没报状态}"
  case $word in
    ready) ;;
    flat | halt) [ -e "$R/halt" ] ;;
    hold) return 9 ;;
    *) return 1 ;;
  esac
}
# 容器起好以后连着两次读到全对，到点没好就返回最后一次的退出码。连着两次都是 7 就不等了：一次不算，可能日志正写到一半，断网那句还没出来。两次隔着 STEP，比 Freqtrade 一轮的 5 秒长，防第二轮才去换止损单的版本刚好漏过。
# 交易记录只认这一刻以后写的，防拿旧守护停下前写的当成新版的。
# 连不上币安的时间不算在内。换前守护就停发的（钱在途、断档），退回去也还是停发，别处都对就留新版。
settle() {
  local since=$(($(date +%s) + 1)) end=$((SECONDS + LIMIT)) first='' last='' ok=0 out t rc
  while t=$SECONDS; out=$(check "$1" 2>&1); rc=$?; [ $rc -ne 0 ] || [ $((ok += 1)) -lt 2 ]; do
    [ $rc -eq 0 ] || ok=0
    [ "$rc" = "$last" ] || echo "读回 $rc：$out"
    [ $rc -ne 10 ] || return 2  # 峰值和锁不等成交入库，补上锁也不能放行这次换版
    [ "$rc$last" != 77 ] || return 7
    last=$rc
    [ $rc -eq 2 ] || first=''
    [ $rc -ne 2 ] || [ $((SECONDS - ${first:=$SECONDS})) -lt "$MISS" ] || return 2
    sleep "$STEP"
    [ $rc -ne 75 ] || end=$((end + SECONDS - t))
    [ $rc -eq 0 ] || [ $SECONDS -lt $end ] || { echo "到点 $rc：$out"; [ $rc -eq 9 ] && [ "$was" = hold ] || return $rc; break; }
  done
  guard=${out##*$'\n'}
}

# 模拟盘。账户有仓时守护说 hold、halt。0 过，75 连不上币安，4 正好开了仓，9 正式的守护也正停发，其余算坏。
wait_for() { local end=$((SECONDS + ROUND)); until "$@"; do [ $SECONDS -lt $end ] || return 1; sleep "$STEP"; done; }
said() { [[ $(state "$P-drill" "$t") =~ ^($1)$ ]]; }
round() { [[ $(dr logs freqtrade) == *"Bot heartbeat"* ]] && said "$1"; }
locked() { said "$1" && [ -e "$box/risk/halt" ] && [ ! -s "$box/risk/.writer" ]; }
stage() { sleep 1; t=$(date -u +%FT%TZ); dr "$@"; }  # 只认这一刻以后的日志，重启前那一句不算
drill() {
  local box=$HOME/runtime/drill free=ready lock=flat rc=1 now t=''
  [[ $seen == *'"held": {}'* ]] || { free='ready|hold' lock='flat|halt'; }
  # 内存不够先杀模拟盘，不杀实盘和守护。
  printf 'services:\n  freqtrade: {oom_score_adj: 1000}\n  guard: {oom_score_adj: 1000}\n' > "$D/.oom.yaml"
  dr down
  rm -rf "$box"; mkdir -p "$box/state" "$box/risk"; chown -R 1000:1000 "$box"
  if [ "$(dr run --rm -T guard --init < /dev/null)" = initialized ] && stage up -d && wait_for round "$free" && { [ "$1" != 全走 ] || full; } &&
    [[ $(dr logs freqtrade guard) != *ERROR* ]]; then rc=0
  elif [[ $(dr logs freqtrade) =~ $NET ]]; then rc=75
  else
    now=$(look "" 0 "")
    case $? in
      75) rc=75 ;;
      0)
        if [[ $(dr logs freqtrade guard) == *ERROR* ]]; then :
        elif [[ $seen == *'"held": {}'* && $now != *'"held": {}'* ]]; then rc=4
        elif round hold && [ "$(state "$P")" = hold ]; then rc=9; fi ;;
    esac
  fi
  dr down
  return $rc
}
full() {
  dr stop guard
  dr run --rm -T --entrypoint python guard -B - <<'PY' || return 1
import hashlib, json, pathlib
from ops.risk.nav import encode
r = pathlib.Path("user_data/risk"); j = r / "journal.ndjson"; x = json.loads(j.read_text()); del x["digest"]
x["state"]["nav"]["peak"] = "2"; x["digest"] = hashlib.sha256(encode(x)).hexdigest()
j.write_bytes(encode(x) + b"\n"); (r / ".tip").write_text(x["digest"])
PY
  stage start guard && wait_for locked "$lock" && stage restart guard && wait_for locked "$lock"
}

# 先落盘再改名：断电留下空的 pending，以后每次都读不懂。
mark() { declare -p sha merged start before next id old new was back > "$D/.pending" && sync && mv "$D/.pending" "$D/pending"; }

# 防明山解除后又按换前的旧峰、旧锁补锁。和解除端只锁同一个家目录，不占守护的写锁。
handoff() { exec 9<"$HOME" && flock -n 9 || later "解除中或无法互斥，下次再换"; }

book=$(tr -d ' \n' 2> /dev/null < "$R/deploy.json")
[[ $book == *'"bad":['* ]] || book='{"bad":[]}'
bad=$(sed 's/.*"bad":\[\([^]]*\)\].*/\1/' <<< "$book")
if [ -f "$D/pending" ]; then  # 上次换到一半断电或被停，接着读回；已经判坏的接着退
  handoff
  . "$D/pending"
  force=''
else
  force=--force-recreate back=''
  docker ps -aq --filter "label=com.docker.compose.project=$P-drill" | xargs -r docker rm -f  # 上次没收掉的模拟盘
  # 对答案和模拟盘一起跑，内存不够，先被杀的是模拟盘，好版会记成坏版。换到一半的不等，先收完。
  [ -z "$(docker ps -q --filter "label=com.docker.compose.project=$P" --filter label=com.docker.compose.service=replay)" ] || { echo "对答案在跑，下次再换"; exit 0; }
  old=$(from freqtrade); old=${old%/ops *}
  [ -n "$old" ] || { echo "现场没在跑，不动"; exit 0; }
  old=$(cd -P "$old" && pwd) || exit 1  # 从 live 起的也认真目录，不然 live 一改指向就退不回去
  ln -sfn "$old" "$D/live"
  start=$(date +%s)
  sha='' merged=''; read -r sha merged < <(git -C "$D/main" log -1 --first-parent --format='%H %ct' -- "${FOUR[@]}")
  rm -rf "$D/.next"; mkdir "$D/.next"
  git -C "$D/main" archive HEAD "${FOUR[@]}" ops/compose.drill.yaml | tar -xC "$D/.next" || later "main 读不全"
  next=$(stamp "$D/.next"); id=$(printf %s "$next" | sha256sum | cut -c1-8)
  [ "$next" != "$(stamp "$old")" ] && [[ $bad != *"$next"* ]] || exit 0

  config=$(cat "$D/.next/user_data/config-production.public.json")
  why() { case $1 in 3) echo "没平的仓，候选不在新配置的撤下里";; 4) echo "正好开了仓";; 9) echo "守护正停发";; 75) echo "连不上币安";; *) echo "现状读不出来";; esac; }
  image=$(dc "$D/.next" config --images | sort -u)
  docker image inspect "$image" > /dev/null 2>&1 || timeout 1800 docker pull -q "$image" || later "拉不到镜像"
  seen=$(look "" 0 "$config") || later "$(why $?)"
  was=$(state "$P")
  # 守护代码、它跑的镜像或最多仓数变了，锁和重启都要走一遍，防新版到线锁不住，也防仓位放大前没验过全停。两边的最多仓数有一边读不到，也全走。
  part=全走
  [ "$(guards "$old")" = "$(guards "$D/.next")" ] &&
    most=$(most "$old") && [ "$most" = "$(most "$D/.next")" ] && part=半程
  drill $part; rc=$?
  case $rc in 0) ;; 4 | 9 | 75) later "$(why $rc)" ;; *) broken "模拟盘没过，没换"; exit 1 ;; esac
  handoff
  [ "$was" = ready ] || was=$(state "$P")
  before=$(look "" 0 "$config") || later "$(why $?)"
  dc "$old" run --rm -T --no-deps --entrypoint python freqtrade -c 'import sqlite3
sqlite3.connect("user_data/tradesv3.sqlite").backup(sqlite3.connect("user_data/tradesv3.before.sqlite"))' < /dev/null || later "交易库备份不了"
  new=$D/$sha-$start
  mv "$D/.next" "$new" && mark || later "写不进 $D"
fi

if [[ $bad != *"$next"* ]] && [ -z "$back" ]; then
  if dc "$new" up -d $force; then settle "$new"; rc=$?; else rc=1; fi
  if [ $rc -eq 0 ]; then
    save "{\"commit\":\"$sha\",\"merged\":$merged,\"started\":$start,\"verified\":$(date +%s),\"guard\":\"$guard\",\"image\":\"$(dc "$new" config --images | sort -u)\",\"sha256\":$next,\"bad\":[$bad]}"
    ln -sfn "$new" "$D/live"
    rm "$D/pending"
    for d in "$D"/*-*/; do [ "$d" = "$new/" ] || [ "$d" = "$old/" ] || rm -rf "$d"; done
    echo "换好了：$sha"
    exit 0
  fi
  case $rc in
    8 | 9) back=$rc; mark ;;  # 只差守护停发或断网，先退，看旧版是不是也这样再判。先记下，断电也接着退
    2) broken "持仓、止损单、峰值或锁和换前不同，退回旧版" ;;
    *) broken "没读完，退回旧版" ;;
  esac
fi
retry_back() { event "deploy-$id-retry" "旧版没起齐或还没读完，下次接着退回"; exit 1; }
# 重启中的守护也有容器号和上一次的日志。停发、全停照样算活，不能反复重建打断退出。
guard_up() {
  # 每拍主循环都会清空许可，即使一直停发；独立的交易导出线程不会碰这个文件。
  [ -n "$(state "$P")" ] && [ -n "$(find "$R/.writer" -type f -mmin -2)" ] &&
    dc "$old" exec -T guard sh -c : < /dev/null
}
# 守护 hold 时交易循环也可能已经卡死。心跳要在这次启动后且在最近两分钟内，和守护的存活窗口一致。
bot_up() {
  local id
  id=$(heartbeat) && [[ $(timeout 30 docker logs --since "$(($(date +%s) - 120))" "$id" 2>&1) == *"Bot heartbeat"* ]] &&
    dc "$old" exec -T freqtrade sh -c : < /dev/null
}
back_up() { bot_up && guard_up; }
if running "$old"; then
  # 两轮之间可能已经自己恢复。给旧版等到首拍，只重启还没起来的服务。
  if ! wait_for back_up; then
    guard_up || dc "$old" restart guard || retry_back
    bot_up || dc "$old" restart freqtrade || retry_back
  fi
else
  dc "$old" up -d $force && running "$old" || retry_back  # 混版时不等交易所恢复
fi
settle "$old"; rc=$?
[[ $rc == [02789] ]] && wait_for back_up && running "$old" || retry_back  # 只认已完成的读回，超时等命令故障留待下轮
if [ -n "$back" ] && [[ $bad != *"$next"* ]]; then
  # 换的途中才断档、守护代码又变了的，断档可能就是新守护弄出来的，仍算坏。
  if [[ $rc == [89] ]] && { [ ! -e "$R/continuity" ] || [ "$(guards "$old")" = "$(guards "$new")" ]; }; then
    rm "$D/pending"
    later "换的途中守护停发或断网，退回旧版也一样"
  fi
  broken "没读完，已退回"
fi
[ $rc -eq 0 ] || event "deploy-$id-back" "退回后没读回，或和换前仍不同"
rm "$D/pending"
exit 1
