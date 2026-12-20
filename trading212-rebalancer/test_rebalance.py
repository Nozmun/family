import unittest

from rebalance import Config, Holding, holdings_from_positions, plan_orders


def h(ticker, value, price, sellable=None):
    qty = value / price
    return Holding(ticker, value, price, qty if sellable is None else sellable)


class PlanOrdersTest(unittest.TestCase):
    def cfg(self, **kw):
        return Config(targets={"A": 0.5, "B": 0.5}, cash_buffer=0, **kw)

    def test_within_threshold_does_nothing(self):
        orders, _ = plan_orders(self.cfg(), {"A": h("A", 520, 10), "B": h("B", 480, 10)},
                                0, set())
        self.assertEqual(orders, [])

    def test_sells_overweight_and_caps_order_value(self):
        orders, _ = plan_orders(self.cfg(max_order_value=100),
                                {"A": h("A", 800, 10), "B": h("B", 200, 10)}, 0, set())
        sell = [o for o in orders if o.ticker == "A"][0]
        self.assertEqual(sell.quantity, -10.0)          # £100 / £10
        # B is underweight but there is no free cash, so no buy this run.
        self.assertFalse(any(o.ticker == "B" for o in orders))

    def test_buys_with_free_cash_capped(self):
        orders, _ = plan_orders(self.cfg(max_order_value=100),
                                {"A": h("A", 500, 10), "B": h("B", 100, 7)}, 400, set())
        buy = [o for o in orders if o.ticker == "B"][0]
        self.assertGreater(buy.quantity, 0)
        self.assertLessEqual(buy.est_value, 100)

    def test_never_sells_more_than_available(self):
        orders, _ = plan_orders(self.cfg(max_order_value=1000),
                                {"A": h("A", 900, 10, sellable=3), "B": h("B", 100, 10)},
                                0, set())
        self.assertEqual(orders[0].quantity, -3.0)

    def test_skips_pending_and_unheld(self):
        orders, notes = plan_orders(self.cfg(), {"A": h("A", 900, 10)}, 0, {"A"})
        self.assertEqual(orders, [])
        self.assertTrue(any("pending" in n for n in notes))
        self.assertTrue(any("not held" in n for n in notes))

    def test_sells_off(self):
        orders, notes = plan_orders(self.cfg(allow_sells=False),
                                    {"A": h("A", 900, 10), "B": h("B", 100, 10)}, 0, set())
        self.assertEqual(orders, [])
        self.assertTrue(any("sells are switched off" in n for n in notes))


class PositionsTest(unittest.TestCase):
    def test_uses_account_currency_value(self):
        pos = [{"instrument": {"ticker": "AAPL_US_EQ"}, "quantity": 2,
                "quantityAvailableForTrading": 2, "currentPrice": 200,
                "walletImpact": {"currentValue": 316.0}}]
        hs = holdings_from_positions(pos)
        self.assertAlmostEqual(hs["AAPL_US_EQ"].unit_price, 158.0)


if __name__ == "__main__":
    unittest.main()
