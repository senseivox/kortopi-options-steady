import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bot


def make_bot(transport=None):
    tmp = tempfile.mkdtemp()
    state = bot.State(os.path.join(tmp, "state.json"))
    return bot.Bot(transport or bot.MockTransport(), "abcd1234", state)


class TestRounding(unittest.TestCase):
    def test_qty_round_down(self):
        self.assertEqual(bot.round_down_step(0.237, 0.01), 0.23)
        self.assertEqual(bot.round_down_step(2.9, 1), 2.0)

    def test_price_round_tick(self):
        self.assertAlmostEqual(bot.round_price(12.345, 0.01), 12.35)


class TestSelection(unittest.TestCase):
    def test_occ_symbol(self):
        self.assertEqual(
            bot.occ_symbol("SPY", bot.US_EXPIRY, "call", 730),
            "SPY270219C00730000")

    def test_spread_legs_defined_risk(self):
        sleeve = bot.SLEEVES[0]
        legs = bot.select_legs(sleeve, 736.0)
        self.assertEqual(len(legs), 2)
        self.assertEqual(legs[0][1], 1)   # leg panjang dibuka dulu
        self.assertEqual(legs[1][1], -1)  # leg pendek penutup risiko
        long_strike = bot.Bot._strike_of(legs[0][0], "SPY")
        short_strike = bot.Bot._strike_of(legs[1][0], "SPY")
        self.assertLess(long_strike, short_strike)
        # Bukan opsi sangat OTM: strike dalam 5% spot.
        self.assertGreater(long_strike, 0.95 * 736.0)
        self.assertLess(short_strike, 1.05 * 736.0)

    def test_deribit_symbol(self):
        sleeve = bot.SLEEVES[3]
        legs = bot.select_legs(sleeve, 48100.0)
        self.assertEqual(legs, [("BTC_USDC-29JAN27-49000-C", 1)])

    def test_spy_qqq_strike_step_five(self):
        for sleeve, spot in ((bot.SLEEVES[0], 736.0), (bot.SLEEVES[1], 675.0)):
            for symbol, _sign in bot.select_legs(sleeve, spot):
                strike = bot.Bot._strike_of(symbol, sleeve[2])
                self.assertEqual(strike % 5, 0, symbol)
        self.assertEqual(bot.select_legs(bot.SLEEVES[0], 736.0)[0][0],
                         "SPY270219C00730000")
        self.assertEqual(bot.select_legs(bot.SLEEVES[1], 675.0)[1][0],
                         "QQQ270219C00695000")

    def test_realign_stale_selected_legs(self):
        b = make_bot()
        legs = [["SPY270219C00729000", 1], ["SPY270219C00759000", -1]]
        self.assertEqual(b.realign_selected(bot.SLEEVES[0], legs, {}),
                         [["SPY270219C00730000", 1], ["SPY270219C00760000", -1]])
        qlegs = [["QQQ270219C00670000", 1], ["QQQ270219C00697000", -1]]
        # Leg panjang berposisi tidak digeser, leg pendek 697 -> 695.
        self.assertEqual(
            b.realign_selected(bot.SLEEVES[1], qlegs, {"QQQ270219C00670000": 1}),
            [["QQQ270219C00670000", 1], ["QQQ270219C00695000", -1]])

    def test_expiry_not_near(self):
        self.assertGreaterEqual(bot.US_EXPIRY, bot.US_EXPIRY_MIN)


class TestSchedule(unittest.TestCase):
    def test_session_open(self):
        # Rabu 30 Des 2026 15:00Z = 10:00 New York, sesi terbuka.
        open_, next_open = bot.session_state(
            datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc))
        self.assertTrue(open_)
        self.assertIsNone(next_open)

    def test_session_closed_next_open(self):
        # Rabu 30 Des 2026 03:42Z = Selasa 22:42 New York, sesi tutup.
        open_, next_open = bot.session_state(
            datetime(2026, 12, 30, 3, 42, tzinfo=timezone.utc))
        self.assertFalse(open_)
        self.assertEqual(next_open, "2026-12-30T14:30:00+00:00")

    def test_flatten_window(self):
        self.assertTrue(bot.in_flatten_window(
            datetime(2027, 1, 4, 20, 30, tzinfo=timezone.utc)))  # 15:30 NY
        self.assertFalse(bot.in_flatten_window(
            datetime(2027, 1, 4, 19, 0, tzinfo=timezone.utc)))   # 14:00 NY


class TestTick(unittest.TestCase):
    def test_entry_orders_tagged(self):
        b = make_bot()
        hb = b.tick(datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc))
        self.assertTrue(hb["orders"])
        for o in hb["orders"]:
            self.assertRegex(o["client_order_id"], r"^mf1\.abcd1234\.\d+$")
            self.assertEqual(o["http"], 201)
        # Semua order opsi single-leg, tif day, tanpa extended hours.
        for o in b.t.orders:
            self.assertEqual(o["asset_class"], "option")
            self.assertEqual(o["time_in_force"], "day")
            self.assertFalse(o["extended_hours"])

    def test_no_churn_second_tick_same_targets(self):
        b = make_bot()
        b.tick(datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc))
        first = len(b.t.orders)
        # Tick kedua menaikkan tranche ke penuh: hanya leg yang targetnya
        # naik yang order lagi, bukan seluruh portofolio.
        b.tick(datetime(2026, 12, 30, 15, 15, tzinfo=timezone.utc))
        second = len(b.t.orders) - first
        self.assertLess(second, first)
        ids = [o["client_order_id"] for o in b.t.orders]
        self.assertEqual(len(ids), len(set(ids)))

    def test_us_closed_only_deribit(self):
        b = make_bot()
        hb = b.tick(datetime(2026, 12, 30, 3, 42, tzinfo=timezone.utc))
        self.assertFalse(hb["us_session_open"])
        self.assertEqual(hb["next_open"], "2026-12-30T14:30:00+00:00")
        for o in b.t.orders:
            self.assertIn("_USDC-", o["symbol"])

    def test_volume_cap_blocks_buy(self):
        class CapTransport(bot.MockTransport):
            def request(self, method, path, body=None):
                if method == "POST":
                    return 422, {"code": "volume_cap"}
                return super().request(method, path, body)
        b = make_bot(CapTransport())
        b.tick(datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc))
        self.assertTrue(b.state.data["blocked_buy"])

    def test_unknown_instrument_never_ordered(self):
        class UnknownSpy(bot.MockTransport):
            def request(self, method, path, body=None):
                if path.startswith("/v1/instruments/SPY"):
                    return 404, {"code": "not_found",
                                 "details": {"reason": "unknown_symbol"}}
                return super().request(method, path, body)
        b = make_bot(UnknownSpy())
        hb = b.tick(datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc))
        self.assertTrue(hb["invalid_instrument"])
        self.assertTrue(all(s.startswith("SPY") for s in hb["invalid_instrument"]))
        self.assertFalse([o for o in b.t.orders if o["symbol"].startswith("SPY")])
        # Order lain tetap jalan dan client id tidak terbuang untuk SPY.
        self.assertTrue(b.t.orders)
        self.assertEqual(b.state.data["counter"], len(b.t.orders))

    def test_close_only_blocks_opening_not_closing(self):
        inst = {"symbol": "SPY270219C00730000", "asset_class": "option",
                "tradable": True, "close_only": True, "qty_increment": "1"}
        self.assertFalse(bot.Bot.instrument_valid(
            inst, "SPY270219C00730000", opening=True))
        self.assertTrue(bot.Bot.instrument_valid(
            inst, "SPY270219C00730000", opening=False))
        self.assertFalse(bot.Bot.instrument_valid(
            {}, "SPY270219C00730000", opening=False))

    def test_flatten_closes_all(self):
        b = make_bot()
        b.tick(datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc))
        b.tick(datetime(2026, 12, 30, 15, 15, tzinfo=timezone.utc))
        hb = b.tick(datetime(2027, 1, 4, 20, 30, tzinfo=timezone.utc))
        self.assertEqual(hb["note"], "flatten")
        self.assertTrue(all(abs(q) < 1e-9 for q in b.t.positions.values()))


if __name__ == "__main__":
    unittest.main()
