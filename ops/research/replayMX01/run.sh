set -e
mkdir "$D/replay"
"$P" -B "$D/market.py" backtesting -c user_data/config-production.public.json -c "$D/data.json" --userdir "$D/replay" --strategy-path "$D" --datadir "$X" --timerange 20240401-20240729 --strategy-list MX01 TotalMX01 --timeframe-detail 1m --fee 0.0005 --cache none --export trades >"$D/bt.log" 2>&1
for name in MX01 TotalMX01; do
 "$P" -B user_data/adverse.py "$D"/replay/backtest_results/*.zip "$X" "$name" 2880 "$(cat ops/research/transfer/months.json)" 5 >"$D/$name.csv" 2>"$D/$name.err" &
done
wait
wc -l "$D"/*.csv
