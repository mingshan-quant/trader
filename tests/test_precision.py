import unittest
from decimal import Decimal
from ops.risk.precision_probe import measure


def sample():
    return dict(status='TRADING',contract='PERPETUAL',symbol='DEMOUSDT',price='33',at=101,
                filters=[dict(filterType=kind,stepSize='0.01',minQty='0.02',maxQty='50')
                         for kind in ('LOT_SIZE','MARKET_LOT_SIZE')]+[
                         dict(filterType='MIN_NOTIONAL',notional='5')])


class Probe(unittest.TestCase):
    def test_fixed_limit(self):
        item = sample()
        item["filters"][1]["minQty"] = "1.0"
        item["filters"][1]["stepSize"] = "0.1"
        result = measure(item, stoploss=-0.1, leverage=1, limit_price="33")
        self.assertEqual(Decimal(result["quantity"]), Decimal("0.17"))
        self.assertEqual(result["basis"], "limit")
        self.assertEqual(result["stake"], result["min_stake"])
        with self.assertRaises(ValueError):
            measure(item, stoploss=-0.1, leverage=1, limit_price="0")

    def test_fixed_limit_without_notional_floor(self):
        item = sample()
        item["filters"][2]["notional"] = "0"
        result = measure(item, stoploss=-0.1, leverage=3, limit_price="33")
        self.assertEqual(Decimal(result["quantity"]), Decimal("0.02"))

    def test_precision_only(self):
        result=measure(sample(),stoploss=-0.1,leverage=1)
        self.assertEqual(result['state'],'precision-only')
        q=Decimal(result['quantity'])
        self.assertGreaterEqual(q*33,Decimal(result['min_stake']))
        self.assertLess((q-Decimal('0.01'))*33,Decimal(result['min_stake']))

    def test_excluded(self):
        result=measure(dict(sample(),status='SETTLING'),stoploss=-0.1,leverage=1)
        self.assertNotIn('quantity',result)
        self.assertEqual(result['state'],'excluded')

    def test_uncertain_step_or_cap(self):
        for changed in (dict(stepSize='0.03'),dict(maxQty='0.02')):
            item=sample()
            item['filters'][1].update(changed)
            with self.assertRaises(ValueError):
                measure(item,stoploss=-0.1,leverage=1)
