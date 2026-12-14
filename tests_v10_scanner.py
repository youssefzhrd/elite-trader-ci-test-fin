"""Tests for the observation-only v10 market scanner."""
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from elite_trader_v10.execution import BookLevel, OrderBookSnapshot

from elite_trader_v10.scanner import PaperMarketScanner, ScanCycleError


class FakeHealth:
    def snapshot(self, symbol, now=None):
        channels = {
            "symbol_rules": {"fresh": True},
            "ticker_24h": {"fresh": True},
        }
        return {
            "symbol": symbol, "status": "OK", "can_open_new_entries": True,
            "channels": channels,
        }


class FakeMarketData:
    def __init__(self, *, missing_mark=False, bad_book=None, bad_klines=None):
        self.health = FakeHealth()
        self.missing_mark = missing_mark
        self.bad_book = bad_book
        self.bad_klines = bad_klines

    def get_all_symbol_rules(self, expected_symbols=None):
        return {s: {"symbol": s} for s in expected_symbols}

    def get_mark_prices(self, expected_symbols=None):
        result = {s: Decimal("100") for s in expected_symbols}
        if self.missing_mark and expected_symbols:
            result.pop(expected_symbols[-1])
        return result

    def get_24h_ticker(self, expected_symbols=None):
        return [
            {"symbol": s, "quoteVolume": "9000000" if s == "BTCUSDT" else "7000000"}
            for s in expected_symbols
        ]

    def get_order_book(self, symbol):
        if symbol == self.bad_book:
            raise RuntimeError("book outage")
        captured_at = datetime(2026, 12, 5, tzinfo=timezone.utc)
        return OrderBookSnapshot(
            symbol=symbol,
            bids=(BookLevel(Decimal("100"), Decimal("2")),),
            asks=(BookLevel(Decimal("102"), Decimal("2")),),
            mark_price=Decimal("101"),
            captured_at=captured_at,
            mark_price_at=captured_at,
        )

    def get_klines(self, symbol, **kwargs):
        if symbol == self.bad_klines:
            raise RuntimeError("kline outage")
        return [{"is_closed": True, "close": Decimal("100")}]


class PaperMarketScannerTests(unittest.TestCase):
    def test_scan_ranks_symbols_and_uses_book_aligned_mark(self):
        result = PaperMarketScanner(FakeMarketData()).scan(
            ["ETHUSDT", "BTCUSDT"], min_quote_volume="5000000",
            now=datetime(2026, 12, 5, tzinfo=timezone.utc), cycle_id="cycle-1",
        )
        self.assertEqual(result.cycle_id, "cycle-1")
        self.assertEqual(result.selected_symbols, ("BTCUSDT", "ETHUSDT"))
        self.assertEqual(result.status, "READY")
        self.assertTrue(all(x.entry_data_ready for x in result.results.values()))
        self.assertEqual(result.results["BTCUSDT"].bulk_mark_price, Decimal("100"))
        self.assertEqual(result.results["BTCUSDT"].mark_price, Decimal("101"))

    def test_universe_fingerprint_tracks_actual_market_snapshot(self):
        timestamp = datetime(2026, 12, 5, tzinfo=timezone.utc)
        first = PaperMarketScanner(FakeMarketData()).scan(["BTCUSDT"], now=timestamp)

        class ChangedMark(FakeMarketData):
            def get_mark_prices(self, expected_symbols=None):
                return {symbol: Decimal("102") for symbol in expected_symbols}

        changed = PaperMarketScanner(ChangedMark()).scan(["BTCUSDT"], now=timestamp)
        self.assertNotEqual(first.universe_fingerprint, changed.universe_fingerprint)
        self.assertNotEqual(first.cycle_id, changed.cycle_id)

    def test_identical_market_snapshots_have_deterministic_fingerprint(self):
        timestamp = datetime(2026, 12, 5, tzinfo=timezone.utc)
        first = PaperMarketScanner(FakeMarketData()).scan(["BTCUSDT"], now=timestamp)
        second = PaperMarketScanner(FakeMarketData()).scan(["BTCUSDT"], now=timestamp)
        self.assertEqual(first.universe_fingerprint, second.universe_fingerprint)
        self.assertEqual(first.cycle_id, second.cycle_id)

    def test_volume_threshold_and_max_symbols_filter_deterministically(self):
        result = PaperMarketScanner(FakeMarketData()).scan(
            ["ETHUSDT", "BTCUSDT"], min_quote_volume="8000000", max_symbols=1,
            now=datetime(2026, 12, 5, tzinfo=timezone.utc),
        )
        self.assertEqual(result.selected_symbols, ("BTCUSDT",))
        self.assertEqual(tuple(result.results), ("BTCUSDT",))

    def test_incomplete_universe_snapshot_fails_before_symbol_processing(self):
        with self.assertRaises(ScanCycleError):
            PaperMarketScanner(FakeMarketData(missing_mark=True)).scan(
                ["BTCUSDT", "ETHUSDT"], now=datetime(2026, 12, 5, tzinfo=timezone.utc),
            )

    def test_symbol_level_book_failure_does_not_poison_other_symbol(self):
        result = PaperMarketScanner(FakeMarketData(bad_book="ETHUSDT")).scan(
            ["BTCUSDT", "ETHUSDT"], now=datetime(2026, 12, 5, tzinfo=timezone.utc),
        )
        self.assertTrue(result.results["BTCUSDT"].entry_data_ready)
        self.assertFalse(result.results["ETHUSDT"].entry_data_ready)
        self.assertTrue(any(x.startswith("ORDER_BOOK_UNAVAILABLE") for x in result.results["ETHUSDT"].rejection_reasons))

    def test_symbol_level_kline_failure_isolated(self):
        result = PaperMarketScanner(FakeMarketData(bad_klines="ETHUSDT")).scan(
            ["BTCUSDT", "ETHUSDT"], now=datetime(2026, 12, 5, tzinfo=timezone.utc),
        )
        self.assertTrue(result.results["BTCUSDT"].entry_data_ready)
        self.assertFalse(result.results["ETHUSDT"].entry_data_ready)

    def test_unfinished_candle_is_rejected(self):
        class Unfinished(FakeMarketData):
            def get_klines(self, symbol, **kwargs):
                return [{"is_closed": False}]
        result = PaperMarketScanner(Unfinished()).scan(
            ["BTCUSDT"], now=datetime(2026, 12, 5, tzinfo=timezone.utc),
        )
        self.assertFalse(result.results["BTCUSDT"].entry_data_ready)
        self.assertTrue(any("unfinished candle" in x for x in result.results["BTCUSDT"].rejection_reasons))

    def test_nested_market_health_is_deeply_immutable_and_detached(self):
        class SharedHealth(FakeHealth):
            def __init__(self):
                self.shared = {
                    "status": "OK", "can_open_new_entries": True,
                    "channels": {
                        "symbol_rules": {"fresh": True},
                        "ticker_24h": {"fresh": True},
                    },
                }

            def snapshot(self, symbol, now=None):
                return self.shared

        health = SharedHealth()
        result = PaperMarketScanner(FakeMarketData()).scan(
            ["BTCUSDT"], now=datetime(2026, 12, 5, tzinfo=timezone.utc),
        )
        # Scan using the shared health object, then mutate the provider-owned copy.
        data = FakeMarketData()
        data.health = health
        result = PaperMarketScanner(data).scan(
            ["BTCUSDT"], now=datetime(2026, 12, 5, tzinfo=timezone.utc),
        )
        health.shared["channels"]["symbol_rules"]["fresh"] = False
        self.assertIs(result.results["BTCUSDT"].market_health["channels"]["symbol_rules"]["fresh"], True)
        with self.assertRaises(TypeError):
            result.results["BTCUSDT"].market_health["channels"]["symbol_rules"]["fresh"] = False

    def test_stale_rules_or_ticker_blocks_entry_readiness(self):
        class StaleRules(FakeHealth):
            def snapshot(self, symbol, now=None):
                result = super().snapshot(symbol, now)
                result["channels"]["symbol_rules"]["fresh"] = False
                return result
        data = FakeMarketData()
        data.health = StaleRules()
        result = PaperMarketScanner(data).scan(
            ["BTCUSDT"], now=datetime(2026, 12, 5, tzinfo=timezone.utc),
        )
        self.assertFalse(result.results["BTCUSDT"].entry_data_ready)
        self.assertIn("REQUIRED_UNIVERSE_CHANNEL_STALE", result.results["BTCUSDT"].rejection_reasons)

    def test_duplicate_or_empty_universe_is_rejected(self):
        scanner = PaperMarketScanner(FakeMarketData())
        with self.assertRaises(ValueError):
            scanner.scan(["BTCUSDT", "btcusdt"])
        with self.assertRaises(ValueError):
            scanner.scan([])

    def test_invalid_parameters_are_rejected(self):
        scanner = PaperMarketScanner(FakeMarketData())
        with self.assertRaises(ValueError):
            scanner.scan(["BTCUSDT"], min_quote_volume="-1")
        with self.assertRaises(ValueError):
            scanner.scan(["BTCUSDT"], max_symbols=0)
        with self.assertRaises(ValueError):
            scanner.scan(["BTCUSDT"], now=datetime(2026, 12, 5))


if __name__ == "__main__":
    unittest.main()
