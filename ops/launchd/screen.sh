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
# 先挂单、后吃单，次序不能换：送检只看 挑.txt 最后一行。
(date '+%F %T'; $P ops/research/跑满.py $R 挑 挂单; $P ops/research/跑满.py $R 挑 吃单) >> $R/挑.txt
$P ops/research/screen.py $R loop 750 1500 吃单
exec $P ops/research/screen.py $R loop 750 1500 挂单
