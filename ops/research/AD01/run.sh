set -eu
window() {
 w="$U/$1-$2";mkdir "$w"
 "$P" -B "$M/market.py" backtesting -c user_data/config-production.public.json -c ops/research/R-FB01/research.json -c ops/research/transfer/coins.json --userdir "$w" --strategy-path "$D" --datadir "$X" --timerange "$1" --strategy "$2" --timeframe-detail 1m --fee 0.0005 --cache none --export trades > "$w/bt.log" 2>&1 || { tail -7 "$w/bt.log"|cut -c1-136;return 1; }
 echo "$w"
}
pids=()
for segment in 20240504-1723341600 20240915-1730253600; do
 for key in AD01;do
  window "$segment" "$key" & pids+=($!)
 done
done
failed=0
for proc in "${pids[@]}";do wait "$proc"||failed=1;done
exit "$failed"
