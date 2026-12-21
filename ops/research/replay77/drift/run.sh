set -e
u="$OUT/replay";d="$X/early/engine/data/binance"
mkdir "$u"
"$P" -B "$OUT/market.py" backtesting -c user_data/config-production.public.json -c "$OUT/data.json" --userdir "$u" --strategy-path "$OUT" --datadir "$d" --timerange 20240401-20240729 --strategy-list VD01 QuietVD01 --timeframe-detail 1m --fee 0.0005 --cache none --export trades > "$OUT/bt.log" 2>&1
for name in VD01 QuietVD01;do
 "$P" -B user_data/adverse.py "$u"/backtest_results/*.zip "$d" "$name" 4320 "$(cat ops/research/transfer/months.json)" 5 >"$OUT/$name.csv" 2>"$OUT/$name.err" &
done
wait
wc -l "$OUT"/*.csv
