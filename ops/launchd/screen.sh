#!/bin/sh
# 出题，launchd 常驻。跑完从头再来：考过的跳过，断了接着考，考完了每 10 分钟空转一次。
# 项目根目录和单线程由 org.mingshan.quant.screen.plist 定，占几个核由 screen.py 的 WORKERS 算。
P=策略库/screen/env/bin/python; R=策略库/screen
# 已有一份在跑就先不开，10 分钟后再来看。两份会抢写同一个 考.npz，成绩串到别的信号名下，或者整个文件读不出来。
if pgrep -f "[Pp]ython[^ ]* (-[^ ]+ )*[^ ]*(跑满|screen)\.py [^ ]*$R/? (跑|判|挑|loop)"; then
  echo "$(date '+%F %T') 上面的进程还在出题，这次不开"
  exit
fi
$P ops/research/跑满.py $R 跑 吃单 && $P ops/research/跑满.py $R 跑 挂单
$P ops/research/跑满.py $R 判
# 送检看最近一次的每一行「能送 吃单」，一类新料一行。「能送 挂单」不送：原生对账和不利价复算都是市价。
# 单个信号里分得出好坏（真本事占三成以上），才拿这种成交方式去配对；分不出就不配，等新料。
date '+%F %T' >> $R/挑.txt
for m in 挂单 吃单; do
  $P ops/research/跑满.py $R 挑 $m > $R/挑.新 && cat $R/挑.新 >> $R/挑.txt
  if grep -qE '跑满[A-Z]* .*真本事占([3-9][0-9]|100)%' $R/挑.新; then todo="$todo $m"; fi
done
$P ops/research/跑满.py $R 收
for m in $todo; do $P ops/research/screen.py $R loop 60 1500 $m; done
