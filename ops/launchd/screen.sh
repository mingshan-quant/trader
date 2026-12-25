#!/bin/sh
# 出题，launchd 常驻，跑新料。跑完从头再来：考过的跳过，断了接着考，考完了每 10 分钟空转一次。加了信号不用重装，下一轮自己考。
# 项目根目录和单线程由 org.mingshan.quant.screen.plist 定。占几个核由 screen.py 的 WORKERS 算，核和内存都不超过七成；下面保证全机只有一份在跑，所以合起来也不超过。
# 自己退出、崩了、重启机器，launchd 过 10 分钟会再起，不用管。真停了（launchctl list | grep org.mingshan.quant.screen 没有这一行），AI 在 Mac mini 上起，明山不用动：
#   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/org.mingshan.quant.screen.plist
# 有这一行但不动、要它立刻重来：launchctl kickstart -k gui/$(id -u)/org.mingshan.quant.screen
# 要停：launchctl bootout gui/$(id -u)/org.mingshan.quant.screen 。输出在 ~/Library/Application Support/mingshan-quant/screen.log
P=策略库/screen/env/bin/python; R=策略库/screen-官方宏观
T=策略库/screen  # 备份每分钟到这里看 挑.txt 有没有「能送」、每边*/跑满 有没有新成绩，换了考场也写回这里
# 已有一份在跑就先不开，10 分钟后再来看。两份会抢写同一个 考.npz，成绩串到别的信号名下，或者整个文件读不出来。
if pgrep -f "[Pp]ython[^ ]* (-[^ ]+ )*[^ ]*(跑满|screen)\.py [^ ]*策略库/screen[^ ]* (跑|判|挑|loop)"; then
  echo "$(date '+%F %T') 上面的进程还在出题，这次不开"
  exit
fi
for d in $R/每边*; do
  if [ -d "$d" ] && { [ -L "$T/${d##*/}" ] || [ ! -e "$T/${d##*/}" ]; }; then ln -sfn "../${d#策略库/}" "$T/${d##*/}"; fi
done
$P ops/research/跑满.py $R 跑 吃单 && $P ops/research/跑满.py $R 跑 挂单
$P ops/research/跑满.py $R 判
# 送检看最近一次的每一行「能送 吃单」，一类新料一行。「能送 挂单」不送：原生对账和不利价复算都是市价。
# 单个信号里分得出好坏（真本事占三成以上），才拿这种成交方式去配对；分不出就不配，等新料。
date '+%F %T' >> $T/挑.txt
for m in 挂单 吃单; do
  $P ops/research/跑满.py $R 挑 $m > $R/挑.新 && cat $R/挑.新 >> $T/挑.txt
  if grep -qE '跑满[A-Z]* .*真本事占([3-9][0-9]|100)%' $R/挑.新; then todo="$todo $m"; fi
done
$P ops/research/跑满.py $R 收
for m in $todo; do $P ops/research/screen.py $R loop 60 1500 $m; done
