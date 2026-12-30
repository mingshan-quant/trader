#!/bin/bash
# 丞相自动换版。main 上那四处和现场不同就换，核不过退回上一版。由 mingshan-deploy.timer 起，手动也用 systemctl start mingshan-deploy，同时只会有一个。
# 现场是两个容器正在用的目录，从容器标签读。每一版另建目录 ~/deploy/提交号-开始时间，换版和退回都是换目录起容器，用着的目录一个字不改，
# 所以容器自己重启也跑不上没核过的文件。~/deploy/live 指着现场，对答案的定时器从那里起。交易库、净值、峰值、锁在 ~/runtime/state 和 ~/risk，换版和退回都不倒账，只有新版写低了峰值，才在最新账上补回。
# 停住了谁解除：坏版记在 risk/deploy.json 的 bad，合入新改动就接着换，要原样再试由大将军删掉那一条。等平仓、等币安、等镜像、main 读不全的，
# 交接未核清，在本次换版时限内复读，超时先退回，不记坏版；下轮定时用最新主线重试。
# 正在对答案的，还有不怪新版的（正好开仓，守护正好停发，退回旧版也一样停发或断网），下一次定时自己再来。现场和 main 差满 3 小时，Mac mini 上的 ops.backup 叫大将军。现场没在跑就不动，由大将军起。人要手动退回，先停定时器。
set -uo pipefail
[[ $# == 0 || $# == 1 && ${1-} == --deepbid ]] || exit 64
umask 022
export LC_ALL=C
# 项目名；读回、模拟盘一轮、和换前不同要站住多久、多久看一次，单位秒。换版时止损正好成交，新版起来到写出平仓记录最多两分钟，所以不同站住三分钟才算。
P=${P:-mingshan} LIMIT=${LIMIT:-900} ROUND=${ROUND:-180} MISS=${MISS:-180} STEP=${STEP:-10}
D=$HOME/deploy R=$HOME/risk
# 限频（429、418）的报错只带币安的 -1003，不带错误类名，也当断网等。
NET='"code":-1003|[^0-9.]4(18|29) +(Too|I)|NetworkError|RequestTimeout|ExchangeNotAvailable|OnMaintenance|DD[oO][sS]Protection|RateLimitExceeded|OperationFailed'
FOUR=(user_data/strategies user_data/config-production.public.json ops/compose.yaml ops/risk)
ADAPTERS=(user_data/deepbid_live.py user_data/deepbid_feed.py user_data/deepbid_review.py user_data/deepbid_public.py user_data/deepbid_budget.py user_data/deepbid_sent.py user_data/deepbid_exclude.json)
SOURCES=("${FOUR[@]}" user_data/DeepBid.py "${ADAPTERS[@]}")
# 一个路径一个 SHA-256，目录连文件名一起算。现场、main 和容器里都用这一段。
SUM='for p; do if [ -d "$p" ]; then (cd "$p" && find . -type f ! -path "*/__pycache__/*" -exec sha256sum {} + | LC_ALL=C sort -k2) | sha256sum; else sha256sum < "$p"; fi; done | cut -c1-64'

dc() { timeout 300 docker compose -p "$P" -f "$1/ops/compose.yaml" "${@:2}"; }
dr() { timeout 300 docker compose -p "$P-drill" -f "$D/.next/ops/compose.yaml" -f "$D/.next/ops/compose.drill.yaml" -f "$D/.oom.yaml" "$@"; }
four() { sh -c "$SUM" - "${FOUR[@]/#/$1/}"; }
most() { tr -d '[:space:]' < "$1/user_data/config-production.public.json" | grep -o '"max_open_trades"[^,}]*'; }  # 最多仓数，不管空格和换行
plays() { sh -c "$SUM" - "$1/user_data/strategies" "$1/user_data/config-production.public.json"; dc "$1" config --images | sort -u; }  # 决定怎么开平的：策略、配置、镜像
guards() { sh -c "$SUM" - "$1/ops/risk" "$1/ops/compose.yaml"; }  # 守护的代码和镜像
stamp() { printf '{"user_data/strategies":"%s","user_data/config-production.public.json":"%s","ops/compose.yaml":"%s","ops/risk":"%s"}' $(four "$1"); }
boxes() { docker ps -q --filter "label=com.docker.compose.project=$1" --filter label=com.docker.compose.oneoff=False ${2:+--filter "label=com.docker.compose.service=$2"}; }
# 守护状态改变时写一行，margin 每轮写一行。ready 还要许可没过期，防拿旧的一句放行。
# 直接读容器原文：丞相的 compose logs 关了颜色也带清行符。
state() {
  local id since word risk=$R until=''
  [ "$1" = "$P" ] || risk=$HOME/runtime/drill/risk
  id=$(boxes "$1" guard); since=${2:-$(docker inspect -f '{{.State.StartedAt}}' "$id")} || return
  word=$(timeout 30 docker logs --since "$since" "$id" 2>&1 | grep -xE 'ready|flat|hold|halt|margin( [0-9a-f]{64})?' | tail -n 1)
  [ "$1" = "$P" ] || word=${word%% *}
  [ "$word" != ready ] || { read -r until < "$risk/.writer"; [ "${until:-0}" -ge "$(date +%s)" ]; } 2> /dev/null || {
    [[ ${3-} == check && -z $until && -r $risk/.writer && -f $risk/.writer && ! -s $risk/.writer ]] && echo 守护许可为空
    return 1
  }
  echo "$word"
}
# 在跑的容器从哪个目录、用哪个镜像起的，一个一行。
from() {
  boxes "$P" "${1-}" |
    xargs -r docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}} {{.Config.Image}}'
}
# 容器能写 risk，root 不直接往里写，防顺着软链盖掉别的文件。
# 先落盘再改名：断电留下空的 deploy.json，坏版名单就没了，坏版会再上一次实盘。
save() { printf '%s\n' "$1" > "$D/.save" && sync "$D/.save" && mv "$D/.save" "$R/deploy.json"; }
event() {  # 异机备份按文件名去重，一回换版同名只写一次。上一回留下的同名不算，带上这回的时刻另写，不然同一份第二次判坏没人知道
  local id=$1
  [ ! -e "$R/events/$id.json" ] || [ "$(stat -c %Y "$R/events/$id.json")" -ge "$start" ] || id+=-$start
  [ -e "$R/events/$id.json" ] || { printf '{"id":"%s","ts":%s,"kind":"deploy","reason":"%s"}\n' "$id" "$(date +%s)" "$2" > "$D/.event" && sync "$D/.event" && mv "$D/.event" "$R/events/$id.json"; }
}
later() {
  echo "先不换：$1"
  exit 0
}
publish() {
  # mv 和 ln 遇到目录会往里面放。目录占位由大将军核实移开，live 指向目录的软链照常换。
  [ ! -d "$R/deploy.json" ] && save "$2" || return 1
  [ -f "$R/deploy.json" ] && [ "$(cat "$R/deploy.json")" = "$2" ] || return 1
  [ -L "$D/live" ] || [ ! -d "$D/live" ] || return 1
  ln -sfn "$1" "$D/live" && [ "$D/live" -ef "$1" ] || return 1
}
restore() {
  # 新回执或 live 已经落盘，复核才判退。旧版接管后才恢复这两处，坏版名单随本轮更新。
  [ -z "$verified" ] || publish "$old" "$(sed "s|\"bad\":\[[^]]*\]|\"bad\":[$bad]|" <<< "$book")" || exit 1
}
broken() {
  echo "坏版：$1"
  [[ $bad == *"$next"* ]] || bad=${bad:+$bad,}$next
  save "$(sed "s|\"bad\":\[[^]]*\]|\"bad\":[$bad]|" <<< "$disk")"
  event "deploy-$id" "$1"
}

# 看持仓、交易所止损单、没平的单、峰值和锁。用旧版的镜像起一次性容器去看，新版坏成什么样都看得见。
# 给了新配置，先核没平的标签；没给换前的样子就打印现在的样子，给了就比。退出码 2 和换前不同，3 有仓的候选不在新配置的撤下里，75 留在本轮重读，76 长退避留待办，78 交接待核。
look() {
  dc "$old" run --rm -T --no-deps --entrypoint python guard -B - "$@" <<'PY'
import ccxt, json, os, sys, time
from pathlib import Path
from ops.risk.halt import F as Fraction, Guard, encode, put, sha256, snapshot
before, since, config = sys.argv[1:4]
g = Guard("user_data/risk", None, None)
risk, was = g.root, json.loads(before) if before else {}
def account(repair=False, refreshed=False):
    checked, tip = time.time_ns(), g.tip.read_text() if g.tip.exists() else None
    _, state, digest, prev = snapshot(g.journal); nav = state["nav"]
    if tip not in (digest, prev) and g.tip.exists(): tip = g.tip.read_text()
    now = dict(peak=nav["peak"], locks=[k for k in ("halt", "continuity") if (risk / k).exists()] + ["locked"] * nav["locked"],
               checked=checked, seq=state["sequence"], ms=nav["ms"], count=len(nav["ledger"]), ledger=sha256(encode(nav["ledger"])).hexdigest())
    if not was: return now
    def remember(lost=False, **keep):
        if not repair: print(json.dumps(was | now | keep)); sys.exit(5 if lost else 6)
    locks, released = set(was["locks"]), False
    for f in (risk / "events").glob("*.json"):
        if f.stat().st_mtime_ns <= was.get("checked", checked): continue
        e = json.loads(f.read_bytes())
        if e.get("id") == f.stem and e.get("kind") == "unlock":
            if not refreshed and f.stat().st_mtime_ns >= checked: return account(repair, True)
            if e["reason"].startswith("全停已解除") or "重新起算" in e["reason"]: return remember(checked=was["checked"] if any((risk/key).stat().st_mtime_ns <= f.stat().st_mtime_ns for key in locks & set(now["locks"]) - {"locked"}) else checked)
            locks.discard("continuity"); released = True
    locked = "halt" in now["locks"] or nav["locked"] or bool(locks & {"halt", "locked"})
    if locked and "halt" not in now["locks"]: g.lock(); locks.add("halt")
    if repair and "continuity" in locks: g.event("continuity", "换前净值断档尚未解除")
    if not tip or tip not in (digest, prev) or not released and ("ledger" not in was or now["seq"] < was["seq"] or now["ms"] < was["ms"] or
            sha256(encode(nav["ledger"][:was["count"]])).hexdigest() != was["ledger"]):
        g.event("continuity", "净值记录无法证明连续，请明山处理")
        if repair: sys.exit(1)
        return now
    peak = max(Fraction(was["peak"]), Fraction(nav["peak"]))
    if not repair and peak == Fraction(nav["peak"]) == Fraction(was["peak"]) and was.get("ledger") == now["ledger"] and locks <= set(now["locks"]) <= locks | {"continuity"}: return now
    if not locked and 5 * Fraction(nav["value"]) <= 4 * peak: g.lock(); locks.add("halt"); locked = True
    remember(peak > Fraction(nav["peak"]) or locks.difference(now["locks"]), lost_lock=was.get("lost_lock") or bool(locks.difference(now["locks"])), peak=str(peak), locks=sorted(locks.union(now["locks"])))
    if Fraction(nav["peak"]) < peak or nav["locked"] != locked:
        if tip != digest: put(g.tip, digest)
        nav.update(peak=str(peak), locked=locked)
        row = dict(state=dict(state, sequence=state["sequence"] + 1), ts=int(time.time()), prev=digest)
        row["digest"] = sha256(encode(row)).hexdigest()
        put(g.journal, encode(row) + b"\n")
        put(g.tip, row["digest"])
def handover():
    def quantities(o):
        done = Fraction(str(o["executedQty"]))
        left = Fraction(str(o["origQty"])) - done
        if done < 0 or left < 0: raise ValueError
        return done, left
    live = ex.fapiPrivateGetOpenOrders()
    if not isinstance(live, list): raise ValueError
    pending = {(o["symbol"], str(o["orderId"])): o for o in live}
    if len(pending) != len(live): raise ValueError
    trades = {str(t["trade_id"]): t for t in rows}
    active, retired, delta = {}, set(), {}
    for tid, t in trades.items():
        if not t["is_open"]: continue
        for o in t["orders"]:
            if not o["is_open"] or o["ft_order_side"] == "stoploss": continue
            uid = str(o["order_id"])
            symbol = t["pair"].split(":")[0].replace("/", "")
            record = pending.pop((symbol, uid))
            done, left = quantities(record)
            if not uid.isdigit() or not left or (done, left) != (Fraction(str(o["filled"])), Fraction(str(o["remaining"]))):
                raise ValueError
            side = o["ft_order_side"]
            if side not in ("buy", "sell") or record["side"] != side.upper(): raise ValueError
            active[symbol, uid] = [tid, side, str(done), str(left)]
    if pending: raise ValueError
    for symbol, uid, tid, side, prior, remaining in was.get("orders", []):
        previous = Fraction(prior)
        if (symbol, uid) in active:
            owner, direction, done, left = active[symbol, uid]
            if owner != tid or direction != side: raise ValueError
            done, left = Fraction(done), Fraction(left)
        else:
            receipt = ex.fapiPrivateGetOrder(dict(symbol=symbol, orderId=uid))
            if receipt["symbol"] != symbol or str(receipt["orderId"]) != uid or receipt["side"] != side.upper(): raise ValueError
            done, left = quantities(receipt)
            if receipt["status"] not in ("FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"): raise ValueError
            if (receipt["status"] == "FILLED") != (left == 0): raise ValueError
            if tid in trades and trades[tid]["pair"].split(":")[0].replace("/", "") == symbol:
                # Freqtrade 的交易导出不含零成交的已撤委托。
                found = [o for o in trades[tid]["orders"] if o["ft_order_side"] != "stoploss" and str(o["order_id"]) == uid]
                if done or found:
                    order, = found
                    if order["is_open"] or order["ft_order_side"] != side: raise ValueError
                    if (Fraction(str(order["filled"])), Fraction(str(order["remaining"]))) != (done, left): raise ValueError
            elif done or symbol in was["held"] or symbol in held or was["trades"][tid][3]: raise ValueError
            else: retired.add(tid)
        if done < previous or done + left != previous + Fraction(remaining): raise ValueError
        if done > previous:
            change = done - previous if side == "buy" else previous - done
            delta[symbol, tid] = delta.get((symbol, tid), 0) + change
    for (symbol, tid), change in delta.items():
        expected = Fraction(was["held"].get(symbol, [symbol, "0"])[1]) + change
        if not trades[tid]["is_open"]:
            if symbol in held: raise ValueError
            continue
        if Fraction(held[symbol][1]) != expected or Fraction(str(trades[tid]["amount"])) != abs(expected): raise ValueError
        if symbol in was["held"]:
            was["held"][symbol][1] = held[symbol][1]
            was["trades"][tid][1] = trades[tid]["amount"]
        else: retired.add(tid)
    return [[*key, *row] for key, row in active.items()], retired

def wait_to_read():
    # 只等换后的临时读回，不持锁。下一拍重新核本地线和两个截止时刻，守护照常撤平。
    delay = g.read_after - time.time()
    if before and 0 < delay <= 120: time.sleep(delay)
    sys.exit(76 if before and time.time() < g.read_after else 75)

if since == "峰值":  # 停妥后只读本地账，拿到单写锁才补峰值
    with g: account(True); sys.exit()
try:
    if before: account()  # 先核本地触线，不等交易所
    key = json.loads(Path(os.getenv("FT_PRIVATE_CONFIG", "/run/secrets/ft.json")).read_bytes())["exchange"]
    # 临时读回容器不占守护的单写锁。沿用普通读的退避，换版自己的回执跨容器保留。
    g.retry = risk / ".look-after"
    for path in (risk / ".read-after", g.retry):
        try: g.read_after = max(g.read_after, float(path.read_text()))
        except FileNotFoundError: pass
    if time.time() < g.read_after: wait_to_read()
    ex = ccxt.binanceusdm(dict(apiKey=key["key"], secret=key["secret"]))
    if (session := vars(ex).get("session")) is not None:
        g.request, session.request = session.request, g.request_with_backoff
    held = {}
    for p in ex.fapiPrivateV3GetPositionRisk():
        symbol, amount = p["symbol"], Fraction(p["positionAmt"])
        if symbol in held and Fraction(held[symbol][1]) != amount:
            print("同一合约持仓数量冲突")
            sys.exit(2)
        held[symbol] = [symbol, p["positionAmt"]]
    held = {s: row for s, row in held.items() if Fraction(row[1])}
    algo = ex.fapiPrivateGetOpenAlgoOrders()
    stops = {str(o["algoId"]): [o["symbol"], o["side"], o["quantity"], o["triggerPrice"]] for o in algo}
    with (risk / "trades.json").open("rb") as f:  # 守护整份换文件，时间也从读到的这一份取
        rows, written = json.load(f), os.fstat(f.fileno()).st_mtime_ns // 1_000_000
    account_state = account()
    if before and written < int(since) * 1000: sys.exit("新版还没写出交易记录")
    try: orders, retired = handover()
    except ccxt.OperationFailed:
        if time.time() < g.read_after: wait_to_read()
        sys.exit(78)
    except Exception: sys.exit(78)
except ccxt.OperationFailed:
    print("连不上币安", file=sys.stderr)
    wait_to_read()
except Exception as e:  # 原文可能带出口地址，日志里只留类别
    sys.exit("看不清：" + type(e).__name__)
if config and not {str(t["enter_tag"]).split(".")[0] for t in rows if t["is_open"]} <= json.loads(config).get("撤下", {}).keys():
    sys.exit(3)
now = dict(account_state, held=held, stops=stops, orders=orders, written=written,
           trades={str(t["trade_id"]): [t["pair"].split(":")[0].replace("/", ""), t["amount"], t["open_fill_timestamp"], sorted(
               o["order_id"] for o in t["orders"] if o["is_open"] and o["ft_order_side"] == "stoploss")] for t in rows if t["is_open"]})
if not before:
    print(json.dumps(now))
    sys.exit()
shut = {str(t["trade_id"]) for t in rows if not t["is_open"]}
gone = {row[0] for key, row in was["trades"].items() if key in shut}  # 交易库里有平仓成交，少了不算不同
# 整笔进出，未平的仓和原止损都要原样接住，撤下只拦新仓。
lost = [f"{name} {key}" for part, name in (("held", "持仓"), ("stops", "止损单"), ("trades", "交易")) for key, row in was[part].items()
        if now[part].get(key) != row and row[0] not in gone and not (part == "trades" and key in retired)]

if Fraction(now["peak"]) < Fraction(was["peak"]): lost.append("峰值")
lost += ["锁 " + k for k in was["locks"] if k not in now["locks"]]
if lost:
    print("和换前不同：", *lost)
    sys.exit(2)
PY
}

# 看新 Freqtrade 自己的日志，防一碰老仓就报错或崩掉的版本：守护和模拟盘都看不出来，平仓却被挡住。停机状态也照发心跳，所以报错也要看。
# 心跳只认这次启动以后的，报错连重启前的一起算。策略抛 ValueError、老仓平不掉、断网重试，Freqtrade 只记 WARNING，也算。
# 0 跑完过一轮、没报错。7 是日志里已经有报错，再等也不会好。8 是断网报的错，之后要连着两次心跳（一分钟）没再报才算过。时限照走，防每轮都报断网的坏版一直占着。其余是没好。
ran() {
  local id since
  id=$(boxes "$P" freqtrade) && since=$(docker inspect -f '{{.State.StartedAt}}' "$id") || return 1
  [[ $(timeout 30 docker logs --since "$since" "$id" 2>&1) == *"Bot heartbeat"* ]] || { echo "Freqtrade 这次启动还没跑完一轮"; return 1; }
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

on_version() {
  local image running
  image=$(dc "$1" config --images | sort -u) && running=$(from) &&
    [ "$running" = "$1/ops $image"$'\n'"$1/ops $image" ]
}
# 读回一次，最后一行是守护的状态。0 全对，9 只差守护停发，2、75、76 同 look，7、8 同 ran，其余是还没好。先看仓后看日志，币安断着就先算 75。
check() {
  local word receipt=0
  look "$before" "$since" "" || receipt=$?
  [[ $receipt == 0 || $receipt == 78 ]] || return "$receipt"
  on_version "$1" || { echo "容器没起齐"; return 1; }
  [ "$(dc "$1" exec -T freqtrade sh -c "$SUM" - /freqtrade/user_data/strategies /opt/config.json < /dev/null
    sh -c "$SUM" - "$1/ops/compose.yaml"
    dc "$1" exec -T guard sh -c "$SUM" - /freqtrade/ops/risk < /dev/null)" = "$(four "$1")" ] || { echo "容器里的摘要不对"; return 1; }
  ran || return
  word=$(state "$P" "" check); word=${word:-守护还没报状态}
  echo "${word%% *}"
  case $word in
    ready) return "$receipt" ;;
    'margin '*)  # 账先写，持仓和止损后查；不能拿前一拍的回执验新账。
      [ -f "$R/.writer" ] && [ ! -s "$R/.writer" ] && dc "$1" exec -T guard python -B -c '
import sys, time
from ops.risk.halt import Guard, snapshot
_, data, digest, _ = snapshot(Guard("user_data/risk", None, None).journal)
at = data["nav"]["at"]
sys.exit(not (digest == sys.argv[2] and int(sys.argv[1]) <= at <= time.time() <= at + 2 * Guard.interval))' "${margin_since:-$since}" "${word#* }" || return 1
      return "$receipt" ;;
    flat | halt) [ -e "$R/halt" ] || return 1; return "$receipt" ;;
    hold) [ "$receipt" = 0 ] || return "$receipt"; return 9 ;;
    *) return 1 ;;
  esac
}
# 容器起好以后连着两次读到全对，到点没好就返回最后一次的退出码。连着两次都是 7 就不等了：一次不算，可能日志正写到一半，断网那句还没出来。两次隔着 STEP，比 Freqtrade 一轮的 5 秒长，防第二轮才去换止损单的版本刚好漏过。
# 交易记录只认这一刻以后写的，防拿旧守护停下前写的当成新版的。
# 连不上币安的时间不算在内。换前守护就停发的（钱在途、断档），退回去也还是停发，别处都对就留新版。
settle() {
  local since=$(($(date +%s) + 1)) end=$((SECONDS + ${remaining:-$LIMIT})) first='' last='' ok=0 t rc margin_since='' blanks=0 offset=4 delay
  remaining=''  # 只续当前版本。判坏退回后，旧版另起时限。
  while t=$SECONDS; out=$(check "$1"); rc=$?; [ $rc -ne 0 ] || [ $((ok += 1)) -lt 2 ]; do
    if [[ $rc == 1 && $out == 守护许可为空 ]]; then ((++blanks)); else blanks=0; fi
    if [ "$rc" = 76 ]; then
      # 到 settle 说明本轮补峰已经完成。续办仍核峰值和锁，不要再停一次正在管仓的守护。
      if [ "$back" = 峰值 ]; then back=已补; fi
      # 只扣已经能查的时间，限频和等定时的时间都不扣。不能每次续办都重新给坏版 900 秒。
      remaining=$((end > t ? end - t : 1))
      mark || exit 1
      echo "读回退避，保留待办，下次定时接着核"
      exit 1
    fi
    if [[ $rc == [56] ]]; then before=$out; mark || exit 1; if [ $rc -eq 6 ]; then [ $SECONDS -lt $end ] || return 1; continue; fi; out=峰值; return 2; fi  # 本地已确认回退，不等交易所
    if [ $rc -eq 0 ] && [ "$out" = margin ]; then margin_since=$(($(date +%s) + 1)); fi  # 两次不能是同一拍
    [ $rc -eq 0 ] || ok=0
    [ "$rc" = "$last" ] || echo "读回 $rc：$out"
    [ "$rc$last" != 77 ] || return 7
    last=$rc
    [ $rc -eq 2 ] || first=''
    [ $rc -ne 2 ] || { [[ $out != *峰值* ]] && [ $((SECONDS - ${first:=$SECONDS})) -lt "$MISS" ]; } || return 2
    # 连续三次撞上空许可，下一拍错开一次（实测守护约 8 秒一拍）。到点仍为空就退，不再采样。
    delay=$STEP
    if (( blanks == 3 && SECONDS + STEP + offset < end )); then delay=$((STEP + offset)); offset=0; fi
    if (( blanks && !offset && SECONDS + STEP >= end )); then delay=$((end > SECONDS ? end - SECONDS : 0)); fi
    sleep "$delay"
    [ $rc -ne 75 ] || end=$((end + SECONDS - t))
    [ $rc -eq 0 ] || [ $SECONDS -lt $end ] || { echo "到点 $rc：$out"; [ $rc -eq 9 ] && [ "$was" = hold ] || return $rc; break; }
  done
  guard=${out##*$'\n'}
}

# 模拟盘，照 ops/compose.drill.yaml 开头那几行，sleep 换成轮询。账户有仓时守护说 hold、halt。0 过，75 连不上币安，4 正好开了仓，9 正式的守护也正停发，其余算坏。
wait_for() { local end=$((SECONDS + ROUND)); until "$@"; do [ $SECONDS -lt $end ] || return 1; sleep "$STEP"; done; }
said() { [[ $(state "$P-drill" "$t") =~ ^($1)$ ]]; }
round() { [[ $(dr logs freqtrade) == *"Bot heartbeat"* ]] && said "$1"; }
locked() { said "$1" && [ -e "$box/risk/halt" ] && [ ! -s "$box/risk/.writer" ]; }
stage() { sleep 1; t=$(date -u +%FT%TZ); dr "$@"; }  # 只认这一刻以后的日志，重启前那一句不算
verify_margin() {
  [ -f "$box/risk/.writer" ] && [ ! -s "$box/risk/.writer" ] || return 1
  # 初读有仓而演练已空仓，复核后只认撤平完成，锁住本身还不够。
  [ "$lock" != flat ] || return 0
  now=$(look "" 0 "") || { rc=$?; return 1; }
  [[ $now == *'"held": {}'* ]] && lock=flat
}
drill() {
  local box=$HOME/runtime/drill free='ready|margin' lock=flat rc=1 now t=''
  [[ $seen == *'"held": {}'* && $seen == *'"orders": []'* ]] || { free+='|hold' lock='flat|halt'; }
  # 内存不够先杀模拟盘，不杀实盘和守护。
  printf 'services:\n  freqtrade: {oom_score_adj: 1000}\n  guard: {oom_score_adj: 1000}\n' > "$D/.oom.yaml"
  dr down
  rm -rf "$box"; mkdir -p "$box/state" "$box/risk"; chown -R 1000:1000 "$box"
  if [ "$(dr run --rm -T guard --init < /dev/null)" = initialized ] && stage up -d && wait_for round "$free" &&
    # 只认 said 刚核到的那句。空仓逐仓不符时必须停发，照常演练全停和重启。
    { [ "${BASH_REMATCH[0]}" != margin ] || verify_margin; } &&
    { [ "$1" != 全走 ] || full; } &&
    [[ $(dr logs freqtrade guard) != *ERROR* ]]; then rc=0
  elif [[ $rc == 2 || $rc == 75 || $rc == 78 ]]; then :  # 逐仓复核暂不可用，清演练后下一轮重试。
  elif [[ $(dr logs freqtrade) =~ $NET ]]; then rc=75
  else
    now=$(look "" 0 "")
    case $? in
      2 | 75 | 78) rc=$? ;;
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
from ops.risk.nav import encode, F
r = pathlib.Path("user_data/risk"); j = r / "journal.ndjson"; x = json.loads(j.read_text()); del x["digest"]
nav = x["state"]["nav"]
nav.update(peak="4", shares=str(F(nav["shares"]) / 2), value=str(F(nav["value"]) * 2))
x["digest"] = hashlib.sha256(encode(x)).hexdigest()
j.write_bytes(encode(x) + b"\n"); (r / ".tip").write_text(x["digest"])
PY
  stage start guard && wait_for locked "$lock" && stage restart guard && wait_for locked "$lock"
}

# 由单独的定时器进来。用已读回的目录，取数项目出错不进入交易和守护的换版或退回流程。
if [ "${1-}" = --deepbid ]; then
  data=$HOME/runtime/state
  stop_sources() {
    local ids
    ids=$(timeout 5 docker ps -q --filter "label=com.docker.compose.project=$P-data") || return 1
    [ -z "$ids" ] || timeout 10 docker stop --time 3 $ids
  }
  has_sources() {
    local item
    site=$(cd -P "$D/live" && pwd) || return 1
    [ ! -e "$D/pending" ] && [ ! -e "$R/halt" ] && [ ! -e "$R/continuity" ] || return 1
    for item in deepbid deepbid-account deepbid-sent; do
      [ -d "$data/$item" ] && [ ! -L "$data/$item" ] || return 1
    done
    [ -s "$site/ops/risk/bidproof.py" ] || return 1
    for item in deepbid_public.py deepbid_budget.py deepbid_sent.py deepbid_exclude.json; do
      [ -s "$site/user_data/strategies/user_data/$item" ] || return 1
    done
    cmp -s "$site/user_data/strategies/user_data/deepbid_sent.py" "$site/ops/risk/deepbid_sent.py" || return 1
    python3 -IB - "$site" "$R/deploy.json" "$(stamp "$site")" <<'PY' || return 1
import json, sys
from pathlib import Path
site = Path(sys.argv[1])
state = json.loads(Path(sys.argv[2]).read_bytes())
config = json.loads((site / "user_data/config-production.public.json").read_bytes())
ok = (site.name.startswith(state["commit"] + "-") and state["verified"] > 0
      and state["sha256"] == json.loads(sys.argv[3]) and state["guard"] in ("ready", "hold")
      and not config["dry_run"] and config.get("deepbid", {}).get("enabled") is True
      and config["deepbid"].get("start") == "next_utc_hour" and config.get("撤下", {}).get("DeepBid"))
sys.exit(0 if ok else 1)
PY
    on_version "$site"
  }
  if has_sources; then
    timeout 25 docker compose -p "$P-data" -f "$site/ops/compose.yaml" --profile deepbid \
      up -d --no-deps --no-build --pull never pulse bars proof && exit 0
    stop_sources
    exit 1
  fi
  stop_sources
  exit $?
fi

# 先落盘再改名：断电留下空的 pending，以后每次都读不懂。
mark() { declare -p sha merged start before next id old new was back verified book remaining > "$D/.pending" && sync && mv "$D/.pending" "$D/pending"; }
verified='' remaining=''  # 兼容旧版 pending

book=$(tr -d ' \n' 2> /dev/null < "$R/deploy.json")
[[ $book == *'"bad":['* ]] || book='{"bad":[]}'
blocked() { sed 's/.*"bad":\[\([^]]*\)\].*/\1/' <<< "$1"; }
disk=$book bad=$(blocked "$book")
if [ -f "$D/pending" ]; then  # 上次换到一半断电或被停，接着读回；已经判坏的接着退
  . "$D/pending"  # 还原换前回执。换后那份可能已写了一半，不能拿来当旧版。
  [[ $bad == *"$next"* ]] || bad=$(blocked "$book")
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
  sha='' merged=''; read -r sha merged < <(git -C "$D/main" log -1 --first-parent --format='%H %ct' -- "${SOURCES[@]}")
  [[ $merged =~ ^[0-9]+$ ]] || later "main 读不全"
  rm -rf "$D/.next"; mkdir "$D/.next"
  # 兼容增量上线或回退时只有共用规则的提交。装入的每个适配模块都纳入策略摘要。
  adapters=$(git -C "$D/main" ls-tree -r --name-only HEAD -- "${ADAPTERS[@]}") || later "适配程序读不全"
  files=(user_data/DeepBid.py)
  for adapter in $adapters; do files+=("$adapter"); done
  git -C "$D/main" archive HEAD "${FOUR[@]}" "${files[@]}" ops/compose.drill.yaml | tar -xC "$D/.next" || later "main 读不全"
  # Freqtrade 加载时只把策略目录放到搜索路径开头。原包名不动，交易、回放和四项摘要都含同一份。
  mkdir "$D/.next/user_data/strategies/user_data" || later "共用规则目录冲突"
  for file in "${files[@]}"; do
    mv "$D/.next/$file" "$D/.next/user_data/strategies/user_data/" || later "共用规则未装入策略目录"
  done
  # 只跟踪一份发送计数代码。守护的构建副本和策略包同时计入四项摘要。
  sent=$D/.next/user_data/strategies/user_data/deepbid_sent.py
  if [ -f "$sent" ]; then
    [ ! -e "$D/.next/ops/risk/deepbid_sent.py" ] && cp "$sent" "$D/.next/ops/risk/deepbid_sent.py" &&
      cmp -s "$sent" "$D/.next/ops/risk/deepbid_sent.py" || later "发送计数程序未装入守护"
  fi
  next=$(stamp "$D/.next"); id=$(printf %s "$next" | sha256sum | cut -c1-8)
  [ "$next" != "$(stamp "$old")" ] && [[ $bad != *"$next"* ]] || exit 0

  config=$(cat "$D/.next/user_data/config-production.public.json")
  why() { case $1 in 2) echo "持仓读数不一致";; 3) echo "没平的仓，候选不在新配置的撤下里";; 4) echo "正好开了仓";; 9) echo "守护正停发";; 75) echo "连不上币安";; *) echo "现状读不出来";; esac; }
  image=$(dc "$D/.next" config --images | sort -u)
  docker image inspect "$image" > /dev/null 2>&1 || timeout 1800 docker pull -q "$image" || later "拉不到镜像"
  seen=$(look "" 0 "$config") || later "$(why $?)"
  was=$(state "$P")
  # 守护代码、它跑的镜像或最多仓数变了，锁和重启都要走一遍，防新版到线锁不住，也防仓位放大前没验过全停。两边的最多仓数有一边读不到，也全走。
  part=全走
  [ "$(guards "$old")" = "$(guards "$D/.next")" ] &&
    most=$(most "$old") && [ "$most" = "$(most "$D/.next")" ] && part=半程
  drill $part; rc=$?
  case $rc in 0) ;; 2 | 4 | 9 | 75 | 78) later "$(why $rc)" ;; *) broken "模拟盘没过，没换"; exit 1 ;; esac
  [ "$was" = ready ] || was=$(state "$P")
  dc "$old" run --rm -T --no-deps --entrypoint python freqtrade -c 'import sqlite3
sqlite3.connect("user_data/tradesv3.sqlite").backup(sqlite3.connect("user_data/tradesv3.before.sqlite"))' < /dev/null || later "交易库备份不了"
  before=$(look "" 0 "$config") || later "$(why $?)"
  new=$D/$sha-$start
  mv "$D/.next" "$new" && mark || later "写不进 $D"
fi

if [[ $bad != *"$next"* ]] && [ -z "$back" ]; then
  # 续办时已在跑的新版只重读，不重复 up。缺服务时仍由 Compose 补齐。
  if { [ -z "$force" ] && on_version "$new"; } || dc "$new" up -d $force; then
    settle "$new"; rc=$?
  else rc=1; fi
  if [ $rc -eq 0 ]; then
    same=''
    # 只换守护、怎么开平没变的，接着算同一版。对答案从 same 起判，不然每换一次守护就少判大半天。
    [ "$(plays "$old")" != "$(plays "$new")" ] || same=$(grep -oE '"(same|verified)":[0-9]+' <<< "$book" | sort | head -n 1 | cut -d: -f2)
    # 留住首次核验时间。收尾没做完就留待办，下次定时续读，防同摘要跳过后回执和现场不符。
    if [ -z "$verified" ]; then verified=$(date +%s) && mark || exit 1; fi
    image=$(dc "$new" config --images | sort -u) && [ -n "$image" ] || exit 1
    receipt="{\"commit\":\"$sha\",\"merged\":$merged,\"started\":$start,\"verified\":$verified,\"guard\":\"$guard\",\"image\":\"$image\",\"sha256\":$next,\"same\":${same:-$verified},\"bad\":[$bad]}"
    publish "$new" "$receipt" || exit 1
    rm "$D/pending" || exit 1
    for d in "$D"/*-*/; do [ "$d" = "$new/" ] || [ "$d" = "$old/" ] || rm -rf "$d"; done
    echo "换好了：$sha"
    exit 0
  fi
  case $rc in
    78) back=$rc; mark || exit 1 ;;
    8 | 9) back=$rc; mark ;;  # 只差守护停发或断网，先退，看旧版是不是也这样再判。先记下，断电也接着退
    2) [[ $out != *峰值* ]] || back=峰值
       broken "持仓、止损单、峰值或锁和换前不同，正在退回" ;;
    *) broken "没读完，正在退回" ;;
  esac
fi
while :; do
  if [ "$back" = 峰值 ]; then mark || exit 1  # 退回时才发现的也补，先记再停守护
    if [ -e "$R/halt" ] && [ -n "$(boxes "$P" guard)" ] && { word=$(state "$P"); [[ $word == halt || ( $word != flat && $word != hold && $(date +%s) -lt $((start+LIMIT)) ) ]]; }; then
      dc "$old" exec -T freqtrade python -c 'import urllib.request as u; u.urlopen("http://127.0.0.1:8080/api/v1/ping", timeout=5)' || dc "$old" up -d --no-deps freqtrade
      exit 1  # 还在撤平，留着原守护，下轮接着退
    fi
    dc "$old" stop guard && look "$before" 峰值 "" || { [ -e "$R/continuity" ] || ln "$R/.tip" "$R/continuity"; dc "$old" up -d; exit 1; }
  fi
  # 退避或断电续办，旧版两容器已在跑时只复读。缺服务、目录或镜像不符仍要换回去。
  on_version "$old" || dc "$old" up -d --force-recreate
  settle "$old"; rc=$?
  [[ $rc == 2 && $out == *峰值* ]] || break; [ "$back" != 峰值 ] || { event "deploy-$id-back" "退回后没读回，或和换前仍不同"; exit 1; }
  [[ $back != [89] ]] || broken "峰值和换前不同，正在退回"
  back=峰值
done
# 两容器可能还在跑被退的版本。收口前再核旧版，没接管就留待办，下轮接着退。
if ! on_version "$old"; then
  event "deploy-$id-back" "退回后没读回，或和换前仍不同"
  exit 1
fi
if [[ $back == [89] && $bad != *"$next"* ]]; then
  # 换的途中才断档、守护代码又变了的，断档可能就是新守护弄出来的，仍算坏。
  if [[ $rc == [89] ]] && { [ ! -e "$R/continuity" ] || [ "$(guards "$old")" = "$(guards "$new")" ]; }; then
    restore
    rm "$D/pending" || exit 1
    later "换的途中守护停发或断网，退回旧版也一样"
  fi
  broken "没读完，正在退回"
fi
if [ $rc -ne 0 ]; then event "deploy-$id-back" "退回后没读回，或和换前仍不同"
elif [[ $before == *'"lost_lock": true'* ]]; then event "deploy-$id-back" "换版中发现锁不在，已按换前的锁退回"; fi
restore
rm "$D/pending" || exit 1
[ "$rc" != 0 ] || echo "已退回旧版"
exit 1
