set -e
mkdir "$D/tail/replay"
"$P" -B "$D/market.py" backtesting -c user_data/config-production.public.json -c "$D/data.json" --userdir "$D/tail/replay" --strategy-path "$D" --datadir "$X" --timerange 20240401-1722222000 --strategy-list MX01 TotalMX01 --timeframe-detail 1m --fee 0.0005 --cache none --export trades >"$D/tail/bt.log" 2>&1
for name in MX01 TotalMX01; do
 "$P" -B user_data/adverse.py "$D"/tail/replay/backtest_results/*.zip "$X" "$name" 2880 "$(cat ops/research/transfer/months.json)" 5 >"$D/tail/$name.csv" 2>"$D/tail/$name.err" &
done
wait
wc -l "$D/tail"/*.csv
