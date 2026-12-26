#!/bin/sh
# 出题，launchd 常驻，跑新料。一类一个文件，放进 策略库/料/ 就考，写法见 ops/research/screen.py 的 wear。跑完从头再来：考过的跳过，断了接着考，考完了每 10 分钟空转一次。加一类、加信号都不用重装，下一轮自己考。
# 项目根目录和单线程由 org.mingshan.quant.screen.plist 定。占几个核由 screen.py 的 WORKERS 算，核和内存都不超过七成；下面保证全机只有一份在跑，所以合起来也不超过。
# 自己退出、崩了、重启机器，launchd 过 10 分钟会再起，不用管。真停了（launchctl list | grep org.mingshan.quant.screen 没有这一行），AI 在 Mac mini 上起，明山不用动：
#   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/org.mingshan.quant.screen.plist
# 有这一行但不动、要它立刻重来：launchctl kickstart -k gui/$(id -u)/org.mingshan.quant.screen
# 要停：launchctl bootout gui/$(id -u)/org.mingshan.quant.screen 。输出在 ~/Library/Application Support/mingshan-quant/screen.log
P=策略库/screen/env/bin/python; R=策略库/screen-官方宏观
T=策略库/screen/挑.txt  # 备份每分钟到这里看有没有「能送」，换了考场也写回这里
# 已有一份在跑就先不开，10 分钟后再来看。两份会抢写同一个 考.npz，成绩串到别的信号名下，或者整个文件读不出来。
if pgrep -f "[Pp]ython[^ ]* (-[^ ]+ )*[^ ]*跑满\.py [^ ]*策略库/screen[^ ]* (跑|判|挑)"; then
  echo "$(date '+%F %T') 上面的进程还在出题，这次不开"
  exit
fi
for f in 策略库/料/*.py; do
  [ -e "$f" ] || break
  # 台账上停了的、送过检的、没写满 16 个信号的，「跑」退出 1，后面就不做。一类写坏了也只停它自己。送检只看吃单：原生对账和不利价复算都是市价。有策略真用挂单，再加一遍挂单。
  $P ops/research/跑满.py $R 跑 "$f" 吃单 && $P ops/research/跑满.py $R 判 "$f" && { date '+%F %T'; $P ops/research/跑满.py $R 挑 "$f"; } >> $T
done
$P ops/research/跑满.py $R 收
