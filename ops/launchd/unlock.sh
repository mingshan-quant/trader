#!/bin/sh
# 解除全停的网页，只给明山本人点。AI 的会话不许请求这个地址，也不许连着真丞相跑这个文件，测试只用假件。
# launchd 替它听本机 8420（org.mingshan.quant.unlock.plist），来一个连接起一次，标准输入输出就是那个连接。
# 要确认两次：先点网页上的按钮，再过系统自带的管理员验证框，那里要明山的开机密码。
# 本机别的程序为什么解不了：
#   口令是拿签名钥匙给丞相上眼下这把锁签的名，丞相用公钥验，对不上不解。所以绕开网页、直接叫丞相上的 unlock.py 也没用。
#   钥匙归 root，别的用户和程序读不到，本机的 sudo 也要密码。签名只能由验证框起的那一条命令做，密码框是系统画的，每点一次重新要。
#   网页上没有口令，抓网页、替他发请求，只会弹出那个框。口令只走管道，不进命令行、不落盘，锁一解就作废。
# 挡不住的：拿到丞相管理员权限的人能直接改账删锁，那里没有锁能防住管理员；改了这个文件、骗明山输密码的也挡不住。这两样靠硬线和审查。
# 装一次，大将军跑：sh ops/launchd/unlock.sh 装 > ops/risk/unlock.pub，明山在框里输一次密码，公钥走 PR 合进 main、上丞相。没装之前点了不解。重跑只再印一遍公钥，不换钥匙。
URL=http://127.0.0.1:8420 D="$HOME/Library/Application Support/mingshan-quant" K='/Library/Application Support/mingshan-quant'

root() {  # 第一项是拿管理员身份跑的命令，不能带双引号；第二项是框里的话
  osascript -e "do shell script \"$1\" with prompt \"$2\" with administrator privileges" < /dev/null 2> /dev/null
}
if [ "$1" = 装 ]; then
  root "umask 077; mkdir -p '$K' && cd '$K' && { [ -s unlock.key ] || /usr/bin/openssl ecparam -name prime256v1 -genkey -noout -out unlock.key; } && /usr/bin/openssl ec -in unlock.key -pubout -outform DER 2> /dev/null | /usr/bin/openssl base64 -A" \
    "明山本人确认：装解除全停用的签名钥匙。只装这一次。"
  exit
fi

far() {
  ssh -F "$D/private/ssh/config" -oBatchMode=yes -oStrictHostKeyChecking=yes -oConnectTimeout=10 \
    -oClearAllForwardings=yes -oForwardAgent=no -oServerAliveInterval=15 chengxiang "$1" 2> /dev/null
}
LOCK='cd risk && cat halt continuity 2> /dev/null | sha256sum'
NONE=e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855  # 什么都没有时的摘要
# 全停的仓没清完，不能停守护：重起的守护不认得自己是正式的，Freqtrade 再失联，就没人平仓了。所以看它日志末行，清完写的是 flat。
# 锁的标记丢了、它照旧在清的，末行是 halt，一样不停。断档时守护不清仓，末行是 hold，照常解。守护要是没在跑，不管解不解都起回来，不然永远清不完。
# 状态只写在标准输出。连不上 Freqtrade 的报错走另一路，docker 自己的 --tail 会把它也数进去，所以先丢掉那一路，再取末行。
# 守护一直占着写锁，解的时候先停它，改完再起。镜像、挂载、网络、环境都从守护容器上抄，换版换了目录也对得上，也不用猜管理员的家目录。
# 断线也要把守护起回来，所以不理挂断，进度也不往连接里写：写不出去，docker 会当场被系统杀掉。
FAR='trap "" HUP; exec 2> /dev/null
# 防换版读到一半停守护。进程退出后互斥已释放，pending 仍代表上一轮没有收尾。
exec 9<.
if ! flock -n 9 || [ -e deploy/pending ] || { [ -d deploy ] && [ ! -x deploy ]; }; then
  echo 换版还没结束或状态不明，没解除。换完再点，一直这样等大将军处理。
  exit
fi
d() { sudo -n docker "$@"; }
g=$(d ps -aq --filter label=com.docker.compose.project=mingshan --filter label=com.docker.compose.service=guard --filter label=com.docker.compose.oneoff=False < /dev/null)
of() { d inspect -f "$1" "$g" < /dev/null; }
last=$(d logs "$g" < /dev/null | tail -n 1)
if [ "$last" != flat ] && { [ -e risk/halt ] || [ "$last" = halt ]; }; then
  echo 还没清完，守护在清，锁还在。过几分钟再点，一直这样就等大将军处理。
else
  d stop "$g" < /dev/null > /dev/null
  d run --rm -i --volumes-from "$g" --network "$(of "{{.HostConfig.NetworkMode}}")" $(of "{{range .Config.Env}}-e {{.}} {{end}}") --entrypoint python "$(of "{{.Image}}")" -B -m ops.risk.unlock
fi
d start "$g" < /dev/null > /dev/null || echo 守护没起来，等大将军处理'

cr=$(printf '\r') origin='' lock=''
read -r method _
while read -r name value && [ -n "${name%"$cr"}" ]; do
  case $name in [Oo]rigin:) origin=${value%"$cr"} ;; esac
done
[ "$origin" != http://localhost:8420 ] || origin=$URL  # 他手打 localhost 打开的，是同一页
for name in halt:全停 continuity:净值断档; do
  [ ! -e "$D/halt-backup-v5/${name%%:*}" ] || lock="${lock:+${lock}、}${name#*:}"
done

say() { printf '<p>%s</p>\n' "$1"; }
printf 'HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n'
echo '<!doctype html><title>解除全停</title><style>body{font:20px/1.8 system-ui;max-width:30em;margin:15vh auto}button{font:inherit;padding:.5em 2em}</style>'
if [ -z "$lock" ]; then
  say 没有锁，不用解除。
elif [ "$method $origin" != "POST $URL" ]; then  # 别的网页替他提交的，来源对不上，只给看不给办
  say "丞相锁着：${lock}。只有明山能点，AI 不许点。"
  say 点了以后系统会弹框要开机密码，输了才算数。全停解除后，峰值从当时净值重算。断档接得上原账，峰值不变。
  echo '<form method=post><button>解除全停</button></form>'
elif ! id=$(far "$LOCK" < /dev/null) || ! id=$(printf %.64s "$id" | grep -xE '[0-9a-f]{64}'); then  # 这串要进管理员的命令，只认十六进制
  say 没读到丞相上的锁，没解除。过一会儿再点。
elif [ "$id" = $NONE ]; then
  say "丞相上已经没有锁，不用解除。这一页看的是 Mac mini 的副本，过几分钟还显示锁着，大将军来对。"
elif ! token=$(root "printf %s $id | /usr/bin/openssl dgst -sha256 -sign '$K/unlock.key' | /usr/bin/openssl base64 -A" \
    "明山本人确认：解除全停。不是你刚点的，就按取消。"); then
  say 没确认，锁还在。
elif [ -z "$token" ]; then
  say 没解除，锁还在。解锁的钥匙还没装，等大将军装好再点。
else
  say 已确认，正在解除，约半分钟，先别关。
  copy="$D/halt-backup-v5/journal.ndjson"
  # 最后的空行表示传完了。副本在却读不出来，或半路断线，就没有这一行，丞相不解，免得当成没有副本去重算峰值。
  said=$({ printf '%s\n' "$token"; { [ ! -e "$copy" ] || /bin/cat "$copy" 2> /dev/null; } && echo; } | far "$FAR")
  say "${said:-丞相没回话，解没解不知道，还锁着就再点一次。}"
  say "这一页看的是 Mac mini 的副本，晚一分钟，过一分钟再刷新。"
fi
