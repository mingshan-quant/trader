import asyncio
import re
from pathlib import Path

import ccxt.pro
from freqtrade.configuration.load_config import load_from_files


def test_drill_throttles_only_public_history(tmp_path):
    live, drill = (Path('ops', name).read_text() for name in ('compose.yaml', 'compose.drill.yaml'))
    trade = re.search(r'command: (trade .*)', live)[1]
    assert '/drill-rate' not in trade
    assert 'configs: [drill-rate]' in drill and f'command: {trade} --config /drill-rate\n' in drill
    overlay = tmp_path / 'drill-rate'
    overlay.write_text(re.search(r"drill-rate:\s+content: '(.+)'", live)[1])
    base = 'user_data/config-production.public.json'
    before, after = load_from_files([base]), load_from_files([base, str(overlay)])
    async_settings = after['exchange'].pop('ccxt_async_config')
    after['config_files'] = before['config_files']
    assert after == before

    async def check():
        api = ccxt.pro.binance(async_settings)
        try:
            assert api.enableRateLimit and api.throttler.config['refillRate'] * 60000 <= 50
        finally:
            await api.close()
    asyncio.run(check())


def test_history_refresh_fits_startup():
    # 37 币历史过旧时，首轮补齐的请求权重为 1486。还须容得下首次分析和守护读回。
    deploy = Path('ops/deploy/deploy.sh').read_text()
    boot = int(re.search(r'BOOT=\$\{ROUND:-(\d+)\}', deploy)[1])
    assert 'ROUND="$BOOT" wait_for round "$free"' in deploy
    delay = int(re.search(r'"rateLimit":(\d+)', Path('ops/compose.yaml').read_text())[1])
    assert 1486 * delay / 1000 + 300 < boot
