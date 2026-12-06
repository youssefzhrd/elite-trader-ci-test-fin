"""Tests for public USD-M market-data parsing and freshness controls."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest
import threading
import sys
import types
from unittest.mock import patch

from elite_trader_v10.market_data import (
    BinanceUsdMMarketData, MarketDataHealth, _bounded_public_response,
    _public_requests_params,
)
from elite_trader_v10.execution import PaperExecutionSimulator


class FakeBinanceClient:
    def __init__(self, now_ms):
        self.now_ms = now_ms
        self.kline_now_ms = now_ms - (now_ms % 300000)
        self.fail_mark = False

    def futures_mark_price(self, symbol=None):
        if self.fail_mark:
            raise RuntimeError("simulated mark-price outage")
        if symbol:
            return {"symbol": symbol, "markPrice": "100.25", "indexPrice": "100.10", "lastFundingRate": "0.0001", "nextFundingTime": self.now_ms + 28800000, "time": self.now_ms}
        return [
            {"symbol": "BTCUSDT", "markPrice": "100.25", "time": self.now_ms},
            {"symbol": "ETHUSDT", "markPrice": "50.5", "time": self.now_ms},
        ]

    def futures_order_book(self, symbol, limit):
        return {
            "lastUpdateId": 123,
            "E": self.now_ms,
            "T": self.now_ms,
            "bids": [["100.20", "5"], ["100.15", "10"]],
            "asks": [["100.30", "6"], ["100.35", "8"]],
        }

    def futures_klines(self, symbol, interval, limit):
        closed = [
            self.kline_now_ms - 300000,
            "100", "101", "99", "100.5", "10",
            self.kline_now_ms - 1,
            "1000", 20, "5", "500", "0",
        ]
        open_candle = [
            self.kline_now_ms,
            "100.5", "102", "100", "101", "12",
            self.kline_now_ms + 299999,
            "1200", 22, "6", "600", "0",
        ]
        return [closed, open_candle]

    def futures_funding_info(self):
        return []

    def futures_funding_rate(self, symbol, limit):
        return [{
            "symbol": symbol,
            "fundingRate": "0.0001",
            "markPrice": "100.25",
            "rateType": "Regular",
            "fundingTime": self.now_ms,
        }]

    def futures_open_interest(self, symbol):
        return {"symbol": symbol, "openInterest": "1234.5", "time": self.now_ms}

    def futures_ticker(self, symbol=None):
        if symbol:
            return {"symbol": symbol, "priceChangePercent": "1.2", "lastPrice": "100.25", "quoteVolume": "12345", "closeTime": self.now_ms}
        return [
            {"symbol": "BTCUSDT", "priceChangePercent": "1.2", "lastPrice": "100.25", "quoteVolume": "12345", "closeTime": self.now_ms},
            {"symbol": "ETHUSDT", "priceChangePercent": "-0.5", "lastPrice": "50.5", "quoteVolume": "6789", "closeTime": self.now_ms},
        ]


class MarketDataHealthTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)

    def test_entry_and_position_freshness_are_channel_specific(self):
        health = MarketDataHealth({
            "mark_price": 2,
            "order_book": 2,
            "klines": 60,
        })
        for channel in ("mark_price", "order_book", "klines"):
            health.record_success(channel, "BTCUSDT", self.now)
        self.assertTrue(health.can_open_new_entries("BTCUSDT", self.now + timedelta(seconds=1)))
        self.assertTrue(health.can_manage_position("BTCUSDT", self.now + timedelta(seconds=1)))
        self.assertEqual(health.status("BTCUSDT", self.now + timedelta(seconds=1)), "OK")
        self.assertFalse(health.can_open_new_entries("BTCUSDT", self.now + timedelta(seconds=3)))
        self.assertFalse(health.can_manage_position("BTCUSDT", self.now + timedelta(seconds=3)))
        self.assertEqual(health.status("BTCUSDT", self.now + timedelta(seconds=3)), "DEGRADED")
        self.assertEqual(health.status("BTCUSDT", self.now + timedelta(seconds=100)), "DISCONNECTED")

    def test_failures_are_visible_and_success_resets_consecutive_count(self):
        health = MarketDataHealth()
        health.record_success("mark_price", "BTCUSDT", self.now)
        health.record_failure("mark_price", "temporary timeout", "BTCUSDT")
        state = health.snapshot("BTCUSDT", self.now)["channels"]["mark_price"]
        self.assertEqual(state["failures"], 1)
        self.assertEqual(state["consecutive_failures"], 1)
        self.assertEqual(state["last_error"], "temporary timeout")
        self.assertTrue(state["fresh"])
        for channel in ("order_book", "klines"):
            health.record_success(channel, "BTCUSDT", self.now)
        self.assertEqual(health.status("BTCUSDT", self.now), "DEGRADED")
        self.assertTrue(health.can_open_new_entries("BTCUSDT", self.now))
        health.record_success("mark_price", "BTCUSDT", self.now + timedelta(seconds=1))
        state = health.snapshot("BTCUSDT", self.now + timedelta(seconds=1))["channels"]["mark_price"]
        self.assertEqual(state["failures"], 1)
        self.assertEqual(state["consecutive_failures"], 0)
        self.assertIsNone(state["last_error"])

    def test_out_of_order_success_cannot_replace_newer_exchange_timestamp(self):
        health = MarketDataHealth()
        health.record_success(
            "mark_price", "BTCUSDT", self.now, data_at=self.now
        )
        health.record_failure("mark_price", "transient error", "BTCUSDT")
        health.record_success(
            "mark_price", "BTCUSDT",
            at=self.now + timedelta(seconds=1),
            data_at=self.now - timedelta(seconds=1),
        )
        state = health.snapshot(
            "BTCUSDT", self.now + timedelta(seconds=1)
        )["channels"]["mark_price"]
        self.assertEqual(state["last_data_at"], self.now.isoformat())
        self.assertEqual(state["failures"], 1)
        self.assertEqual(state["consecutive_failures"], 1)
        self.assertEqual(state["last_error"], "transient error")

    def test_readiness_and_snapshot_each_use_one_health_lock_scope(self):
        class CountingLock:
            def __init__(self):
                self.inner = threading.RLock()
                self.acquisitions = 0

            def __enter__(self):
                self.inner.acquire()
                self.acquisitions += 1
                return self

            def __exit__(self, exc_type, exc, traceback):
                self.inner.release()

        health = MarketDataHealth()
        for channel in health.ENTRY_REQUIRED:
            health.record_success(channel, "BTCUSDT", self.now)
        lock = CountingLock()
        health._lock = lock
        self.assertTrue(health.can_open_new_entries("BTCUSDT", self.now))
        self.assertEqual(lock.acquisitions, 1)
        lock.acquisitions = 0
        health.is_fresh = lambda *args, **kwargs: self.fail(
            "snapshot must derive channel freshness under its own lock"
        )
        snapshot = health.snapshot("BTCUSDT", self.now)
        self.assertEqual(lock.acquisitions, 1)
        self.assertEqual(
            snapshot["can_open_new_entries"],
            all(snapshot["channels"][channel]["fresh"] for channel in health.ENTRY_REQUIRED),
        )
        self.assertEqual(
            snapshot["can_manage_position"],
            all(snapshot["channels"][channel]["fresh"] for channel in health.POSITION_REQUIRED),
        )
    def test_health_success_batch_is_atomic_on_timestamp_regression(self):
        health = MarketDataHealth()
        newer = self.now
        older = newer - timedelta(seconds=1)
        health.record_success(
            "mark_price", "BTCUSDT", at=newer, data_at=newer
        )
        accepted = health.record_success_batch(
            "mark_price",
            {"BTCUSDT": older, "ETHUSDT": newer},
            at=newer + timedelta(seconds=1),
        )
        self.assertFalse(accepted)
        self.assertFalse(health.is_fresh("mark_price", "ETHUSDT", newer))
        state = health.snapshot("BTCUSDT", newer)["channels"]["mark_price"]
        self.assertEqual(state["last_data_at"], newer.isoformat())

    def test_receive_time_only_success_cannot_erase_exchange_timestamp(self):
        health = MarketDataHealth()
        health.record_success(
            "mark_price", "BTCUSDT", self.now, data_at=self.now
        )
        health.record_success(
            "mark_price", "BTCUSDT", at=self.now + timedelta(seconds=1)
        )
        state = health.snapshot(
            "BTCUSDT", self.now + timedelta(seconds=11)
        )["channels"]["mark_price"]
        self.assertEqual(state["last_data_at"], self.now.isoformat())
        self.assertFalse(state["fresh"])

    def test_bulk_health_success_falls_back_when_symbol_state_is_absent(self):
        health = MarketDataHealth()
        health.record_success("mark_price", at=self.now)
        self.assertTrue(health.is_fresh("mark_price", "BTCUSDT", self.now))

    def test_snapshot_merges_bulk_freshness_with_symbol_failure_state(self):
        health = MarketDataHealth()
        health.record_success("mark_price", at=self.now)
        health.record_failure("mark_price", "symbol request failed", "BTCUSDT")
        state = health.snapshot("BTCUSDT", self.now)["channels"]["mark_price"]
        self.assertEqual(state["last_success"], self.now.isoformat())
        self.assertTrue(state["fresh"])
        self.assertEqual(state["failures"], 1)
        self.assertEqual(state["consecutive_failures"], 1)
        self.assertEqual(state["last_error"], "symbol request failed")
        self.assertEqual(health.status("BTCUSDT", self.now), "DEGRADED")

    def test_health_rejects_naive_explicit_timestamps(self):
        health = MarketDataHealth()
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            health.record_success(
                "mark_price", "BTCUSDT", datetime(2026, 12, 5, 12, 0)
            )

    def test_freshness_limits_reject_booleans_strings_and_invalid_channels(self):
        for limits in (
            {"mark_price": True},
            {"mark_price": "5"},
            {"mark_price": float("inf")},
            {"mark_price": Decimal("NaN")},
            {"unknown_channel": 5},
            [],
        ):
            with self.subTest(limits=limits), self.assertRaises(ValueError):
                MarketDataHealth(limits)

    def test_health_rejects_invalid_symbols_and_unhashable_channels(self):
        health = MarketDataHealth()
        with self.assertRaises(ValueError):
            health.record_success("mark_price", "BTC/USDT", at=self.now)
        with self.assertRaises(ValueError):
            health.record_success("mark_price", "", at=self.now)
        with self.assertRaises(ValueError):
            health.record_failure("mark_price", RuntimeError("invalid symbol"), False)
        with self.assertRaises(ValueError):
            health.record_failure([], RuntimeError("invalid channel"))
        with self.assertRaises(ValueError):
            health.snapshot("BTC/USDT", self.now)
    def test_success_batch_validates_channel_and_per_call_freshness_limit(self):
        health = MarketDataHealth()
        with self.assertRaisesRegex(ValueError, "unsupported market-data channel"):
            health.record_success_batch("unknown", {"BTCUSDT": self.now}, at=self.now)
        for limit in (True, "5", 0, -1, float("nan"), float("inf")):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                health.record_success_batch(
                    "mark_price", {"BTCUSDT": self.now}, at=self.now,
                    max_age_seconds=limit,
                )
        self.assertFalse(health.is_fresh("mark_price", "BTCUSDT", self.now))

    def test_health_failure_summaries_redact_credentials_and_control_characters(self):
        health = MarketDataHealth()
        health.record_failure(
            "mark_price",
            "HTTP 401 api_key=DO_NOT_LEAK secret:TOPSECRET token=HIDDEN Bearer abcdefghijklmnop\nnext-line\x01\u202eend",
            "BTCUSDT",
        )
        summary = health.snapshot("BTCUSDT", self.now)["channels"]["mark_price"]["last_error"]
        for secret in ("DO_NOT_LEAK", "TOPSECRET", "HIDDEN", "abcdefghijklmnop"):
            self.assertNotIn(secret, summary)
        self.assertIn("[REDACTED]", summary)
        self.assertNotIn("\n", summary)
        self.assertNotIn("\x01", summary)
        self.assertNotIn("\u202e", summary)
    def test_invalid_freshness_limits_are_rejected(self):
        with self.assertRaises(ValueError):
            MarketDataHealth({"mark_price": 0})
        with self.assertRaises(ValueError):
            MarketDataHealth({"mark_price": float("nan")})


class BinanceUsdMMarketDataTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.client = FakeBinanceClient(int(self.now.timestamp() * 1000))
        self.health = MarketDataHealth()
        self.adapter = BinanceUsdMMarketData(self.client, self.health)

    def _exchange_info_symbol(self, symbol, status="TRADING", *, step="0.001", include_filters=True):
        filters = [
            {"filterType": "PRICE_FILTER", "minPrice": "0.01",
             "maxPrice": "1000000", "tickSize": "0.01"},
            {"filterType": "MARKET_LOT_SIZE", "minQty": "0.001",
             "maxQty": "100000", "stepSize": step},
            {"filterType": "MIN_NOTIONAL", "notional": "5"},
        ]
        return {
            "symbol": symbol,
            "status": status,
            "filters": filters if include_filters else filters[:1],
        }

    def test_exchange_info_parses_active_symbol_rules_and_ignores_inactive_symbols(self):
        self.client.futures_exchange_info = lambda: {
            "serverTime": self.client.now_ms,
            "symbols": [
                self._exchange_info_symbol("BTCUSDT"),
                self._exchange_info_symbol("OLDUSDT", status="SETTLING", include_filters=False),
                self._exchange_info_symbol("ETHUSDT", step="0.01"),
            ]
        }
        rules = self.adapter.get_all_symbol_rules()
        self.assertEqual(set(rules), {"BTCUSDT", "ETHUSDT"})
        self.assertEqual(rules["BTCUSDT"].price_tick_size, Decimal("0.01"))
        self.assertEqual(rules["BTCUSDT"].market_min_qty, Decimal("0.001"))
        self.assertEqual(rules["BTCUSDT"].market_step_size, Decimal("0.001"))
        self.assertEqual(rules["BTCUSDT"].min_notional, Decimal("5"))
        self.assertEqual(self.adapter.get_symbol_rules("ETHUSDT").market_step_size, Decimal("0.01"))
        self.assertTrue(
            self.health.is_fresh("symbol_rules", "BTCUSDT", datetime.now(timezone.utc))
        )

    def test_exchange_info_expected_symbol_coverage_is_atomic_and_retains_extras(self):
        self.client.futures_exchange_info = lambda: {
            "serverTime": self.client.now_ms,
            "symbols": [
                self._exchange_info_symbol("BTCUSDT"),
                self._exchange_info_symbol("ETHUSDT", step="0.01"),
            ],
        }
        rules = self.adapter.get_all_symbol_rules(expected_symbols={"BTCUSDT"})
        self.assertEqual(set(rules), {"BTCUSDT", "ETHUSDT"})

        self.client.futures_exchange_info = lambda: {
            "serverTime": self.client.now_ms,
            "symbols": [self._exchange_info_symbol("BTCUSDT")],
        }
        self.health = MarketDataHealth()
        self.adapter.health = self.health
        with self.assertRaisesRegex(ValueError, "missing expected active symbols: ETHUSDT"):
            self.adapter.get_all_symbol_rules(expected_symbols={"BTCUSDT", "ETHUSDT"})
        self.assertFalse(self.health.is_fresh("symbol_rules", "BTCUSDT", self.now))

    def test_exchange_info_uses_server_time_and_rejects_out_of_order_or_future_metadata(self):
        self.health.record_success(
            "symbol_rules", "BTCUSDT", at=self.now, data_at=self.now
        )
        self.client.futures_exchange_info = lambda: {
            "serverTime": self.client.now_ms - 1000,
            "symbols": [self._exchange_info_symbol("BTCUSDT")],
        }
        with self.assertRaisesRegex(ValueError, "out-of-order exchange-info server timestamp"):
            self.adapter.get_all_symbol_rules()
        state = self.health.snapshot("BTCUSDT", self.now)["channels"]["symbol_rules"]
        self.assertEqual(state["last_data_at"], self.now.isoformat())

        self.client.futures_exchange_info = lambda: {
            "serverTime": self.client.now_ms + 10000,
            "symbols": [self._exchange_info_symbol("BTCUSDT")],
        }
        with self.assertRaisesRegex(ValueError, "server time cannot be in the future"):
            self.adapter.get_all_symbol_rules()

    def test_exchange_info_requires_integer_server_time_before_publishing_health(self):
        valid_symbols = [self._exchange_info_symbol("BTCUSDT")]
        for payload in (
            {"symbols": valid_symbols},
            {"serverTime": 1.5, "symbols": valid_symbols},
            {"serverTime": True, "symbols": valid_symbols},
        ):
            self.client.futures_exchange_info = lambda payload=payload: payload
            with self.subTest(server_time=payload.get("serverTime", "missing")):
                with self.assertRaisesRegex(ValueError, "server time must be an integer"):
                    self.adapter.get_all_symbol_rules()
                self.assertFalse(
                    self.health.is_fresh("symbol_rules", "BTCUSDT", self.now)
                )

    def test_symbol_arguments_reject_injection_unicode_and_oversized_values(self):
        calls = []
        self.client.futures_order_book = lambda **kwargs: calls.append(kwargs)
        invalid_symbols = ("BTC/USDT", "BTC USDT", "BTCUSDT\\nX", "BTC💥USDT", "ßTCUSDT", "A" * 33)
        for symbol in invalid_symbols:
            with self.subTest(symbol=symbol), self.assertRaises(ValueError):
                self.adapter.get_order_book(symbol)
        self.assertEqual(calls, [])

    def test_bulk_response_collections_are_bounded_before_item_parsing(self):
        oversized = [{} for _ in range(2001)]
        self.client.futures_exchange_info = lambda: {
            "serverTime": self.client.now_ms, "symbols": oversized
        }
        with self.assertRaisesRegex(ValueError, "symbol count exceeds"):
            self.adapter.get_all_symbol_rules()
        self.client.futures_mark_price = lambda: oversized
        with self.assertRaisesRegex(ValueError, "mark-price response exceeds"):
            self.adapter.get_mark_prices()
        self.client.futures_funding_info = lambda: oversized
        with self.assertRaisesRegex(ValueError, "funding-info response exceeds"):
            self.adapter.get_funding_info()
        self.client.futures_ticker = lambda: oversized
        with self.assertRaisesRegex(ValueError, "ticker response exceeds"):
            self.adapter.get_24h_ticker()

    def test_funding_history_response_cannot_exceed_requested_limit(self):
        self.client.futures_funding_info = lambda: []
        self.client.futures_funding_rate = lambda symbol, limit: [
            {"symbol": symbol}, {"symbol": symbol}
        ]
        with self.assertRaisesRegex(ValueError, "funding-history response exceeds requested limit"):
            self.adapter.get_funding_history("BTCUSDT", limit=1)
    def test_expected_symbol_universe_is_bounded_without_materializing_iterables(self):
        calls = []
        self.client.futures_mark_price = lambda: calls.append("called") or []
        too_many = (f"SYM{index:04d}USDT" for index in range(2001))
        with self.assertRaisesRegex(ValueError, "cannot exceed 2000 entries"):
            self.adapter.get_mark_prices(expected_symbols=too_many)
        self.assertEqual(calls, [])
    def test_expected_symbol_universe_rejects_duplicates_and_invalid_values(self):
        for expected in (["BTCUSDT", "btcusdt"], [], ["BTCUSDT", ""]):
            with self.subTest(expected=expected):
                with self.assertRaises(ValueError):
                    self.adapter.get_all_symbol_rules(expected_symbols=expected)
        self.assertFalse(
            self.health.is_fresh("symbol_rules", "BTCUSDT", self.now)
        )

    def test_exchange_info_rejects_duplicate_symbols_and_filters_atomically(self):
        valid = self._exchange_info_symbol("BTCUSDT")
        self.client.futures_exchange_info = lambda: {
            "serverTime": self.client.now_ms,
            "symbols": [valid, self._exchange_info_symbol("BTCUSDT")]
        }
        with self.assertRaisesRegex(ValueError, "duplicate exchange-info symbol"):
            self.adapter.get_all_symbol_rules()
        self.assertFalse(self.health.is_fresh("symbol_rules", "BTCUSDT", self.now))

        self.client.futures_exchange_info = lambda: {
            "serverTime": self.client.now_ms,
            "symbols": [
                self._exchange_info_symbol("BTCUSDT"),
                self._exchange_info_symbol("ETHUSDT", include_filters=False),
            ]
        }
        with self.assertRaisesRegex(ValueError, "missing: MARKET_LOT_SIZE"):
            self.adapter.get_all_symbol_rules()
        self.assertFalse(self.health.is_fresh("symbol_rules", "BTCUSDT", self.now))
        self.assertFalse(self.health.is_fresh("symbol_rules", "ETHUSDT", self.now))

    def test_exchange_info_rejects_invalid_market_steps_and_unknown_symbols(self):
        self.client.futures_exchange_info = lambda: {
            "serverTime": self.client.now_ms,
            "symbols": [self._exchange_info_symbol("BTCUSDT", step="0")]
        }
        with self.assertRaisesRegex(ValueError, "market step size must be positive"):
            self.adapter.get_all_symbol_rules()
        self.assertFalse(self.health.is_fresh("symbol_rules", "BTCUSDT", self.now))

        self.client.futures_exchange_info = lambda: {
            "serverTime": self.client.now_ms,
            "symbols": [self._exchange_info_symbol("BTCUSDT")]
        }
        with self.assertRaisesRegex(ValueError, "no active USD-M trading rules for OLDUSDT"):
            self.adapter.get_symbol_rules("OLDUSDT")

    def test_single_mark_price_rejects_out_of_order_exchange_timestamp(self):
        self.health.record_success(
            "mark_price", "BTCUSDT", at=self.now, data_at=self.now
        )
        self.client.futures_mark_price = lambda symbol: {
            "symbol": symbol,
            "markPrice": "99.5",
            "time": self.client.now_ms - 1000,
        }
        with self.assertRaisesRegex(ValueError, "out-of-order mark-price timestamp"):
            self.adapter.get_mark_price("BTCUSDT")
        state = self.health.snapshot("BTCUSDT", self.now)["channels"]["mark_price"]
        self.assertEqual(state["last_data_at"], self.now.isoformat())

    def test_mark_price_uses_mark_price_field_and_bulk_maps_symbols(self):
        self.assertEqual(str(self.adapter.get_mark_price("btcusdt")), "100.25")
        bulk = self.adapter.get_mark_prices()
        self.assertEqual(str(bulk["BTCUSDT"]), "100.25")
        self.assertEqual(str(bulk["ETHUSDT"]), "50.5")
        self.assertTrue(self.health.is_fresh("mark_price", "BTCUSDT", self.now))

    def test_mark_price_requires_matching_symbol_and_exchange_timestamp(self):
        self.client.futures_mark_price = lambda symbol=None: {
            "symbol": symbol, "markPrice": "100.25"
        }
        with self.assertRaisesRegex(ValueError, "must be an integer"):
            self.adapter.get_mark_price("BTCUSDT")

        self.client.futures_mark_price = lambda symbol=None: {
            "symbol": "ETHUSDT", "markPrice": "100.25", "time": self.client.now_ms
        }
        with self.assertRaisesRegex(ValueError, "symbol does not match"):
            self.adapter.get_mark_price("BTCUSDT")

    def test_bulk_mark_price_rejects_nonpositive_symbol_instead_of_skipping_it(self):
        self.client.futures_mark_price = lambda symbol=None: [
            {"symbol": "BTCUSDT", "markPrice": "100.25", "time": self.client.now_ms},
            {"symbol": "ETHUSDT", "markPrice": "0", "time": self.client.now_ms},
        ]
        with self.assertRaisesRegex(ValueError, "must be positive for ETHUSDT"):
            self.adapter.get_mark_prices()
        # The first item must not be marked fresh when a later item invalidates
        # the same bulk snapshot.
        self.assertFalse(self.health.is_fresh("mark_price", "BTCUSDT", self.now))
        self.assertFalse(self.health.is_fresh("mark_price", "ETHUSDT", self.now))

    def test_bulk_mark_price_rejects_out_of_order_symbol_batch_atomically(self):
        self.health.record_success(
            "mark_price", "BTCUSDT", at=self.now, data_at=self.now
        )
        older_ms = self.client.now_ms - 1000
        self.client.futures_mark_price = lambda: [
            {"symbol": "BTCUSDT", "markPrice": "100.1", "time": older_ms},
            {"symbol": "ETHUSDT", "markPrice": "50.1", "time": self.client.now_ms},
        ]
        with self.assertRaisesRegex(ValueError, "out-of-order symbol data"):
            self.adapter.get_mark_prices(expected_symbols={"BTCUSDT", "ETHUSDT"})
        self.assertFalse(self.health.is_fresh("mark_price", "ETHUSDT", self.now))
        state = self.health.snapshot("BTCUSDT", self.now)["channels"]["mark_price"]
        self.assertEqual(state["last_data_at"], self.now.isoformat())

    def test_bulk_mark_price_rejects_future_timestamp_before_any_symbol_is_fresh(self):
        future_ms = self.client.now_ms + 60000
        self.client.futures_mark_price = lambda symbol=None: [
            {"symbol": "BTCUSDT", "markPrice": "100.25", "time": self.client.now_ms},
            {"symbol": "ETHUSDT", "markPrice": "50.5", "time": future_ms},
        ]
        with self.assertRaisesRegex(ValueError, "cannot be in the future"):
            self.adapter.get_mark_prices()
        self.assertFalse(self.health.is_fresh("mark_price", "BTCUSDT", self.now))
        self.assertFalse(self.health.is_fresh("mark_price", "ETHUSDT", self.now))

    def test_bulk_mark_price_rejects_duplicate_symbols(self):
        self.client.futures_mark_price = lambda symbol=None: [
            {"symbol": "BTCUSDT", "markPrice": "100.25", "time": self.client.now_ms},
            {"symbol": "BTCUSDT", "markPrice": "100.30", "time": self.client.now_ms},
        ]
        with self.assertRaisesRegex(ValueError, "duplicate bulk mark-price symbol"):
            self.adapter.get_mark_prices()

    def test_bulk_and_exchange_info_responses_reject_invalid_symbol_fields_atomically(self):
        for invalid_symbol in (None, "   ", 123):
            self.client.futures_mark_price = lambda symbol=None, value=invalid_symbol: [
                {"symbol": value, "markPrice": "100.25", "time": self.client.now_ms}
            ]
            with self.subTest(endpoint="mark-price", symbol=invalid_symbol):
                with self.assertRaisesRegex(
                    ValueError, "bulk mark-price item symbol must be a non-empty symbol string"
                ):
                    self.adapter.get_mark_prices()
                self.assertFalse(self.health.is_fresh("mark_price", "BTCUSDT", self.now))

            self.client.futures_ticker = lambda symbol=None, value=invalid_symbol: [
                {"symbol": value, "priceChangePercent": "1.2",
                 "lastPrice": "100.25", "quoteVolume": "12345",
                 "closeTime": self.client.now_ms}
            ]
            with self.subTest(endpoint="ticker", symbol=invalid_symbol):
                with self.assertRaisesRegex(
                    ValueError, "24h ticker item symbol must be a non-empty symbol string"
                ):
                    self.adapter.get_24h_ticker()
                self.assertFalse(self.health.is_fresh("ticker_24h", "BTCUSDT", self.now))

            invalid_exchange_info = self._exchange_info_symbol("BTCUSDT")
            invalid_exchange_info["symbol"] = invalid_symbol
            self.client.futures_exchange_info = lambda value=invalid_exchange_info: {
                "serverTime": self.client.now_ms,
            "symbols": [value]
            }
            with self.subTest(endpoint="exchange-info", symbol=invalid_symbol):
                with self.assertRaisesRegex(
                    ValueError, "exchange-info symbol entry symbol must be a non-empty symbol string"
                ):
                    self.adapter.get_all_symbol_rules()
                self.assertFalse(self.health.is_fresh("symbol_rules", "BTCUSDT", self.now))

    def test_bulk_mark_price_rejects_incomplete_expected_symbol_coverage_atomically(self):
        self.client.futures_mark_price = lambda symbol=None: [
            {"symbol": "BTCUSDT", "markPrice": "100.25", "time": self.client.now_ms},
        ]
        with self.assertRaisesRegex(
            ValueError, "missing expected symbols: ETHUSDT"
        ):
            self.adapter.get_mark_prices(expected_symbols={"btcusdt", "ethusdt"})
        self.assertFalse(self.health.is_fresh("mark_price", "BTCUSDT", self.now))
        self.assertFalse(self.health.is_fresh("mark_price", "ETHUSDT", self.now))

    def test_premium_index_returns_current_snapshot_and_uses_its_own_freshness_channel(self):
        result = self.adapter.get_premium_index("BTCUSDT")
        self.assertEqual(str(result["mark_price"]), "100.25")
        self.assertEqual(str(result["index_price"]), "100.10")
        self.assertEqual(str(result["last_funding_rate"]), "0.0001")
        self.assertEqual(result["next_funding_time_ms"], self.client.now_ms + 28800000)
        self.assertTrue(self.health.is_fresh("premium_index", "BTCUSDT", self.now))
        self.assertFalse(self.health.is_fresh("funding", "BTCUSDT", self.now))

    def test_premium_index_rejects_mismatched_symbol_and_invalid_prices(self):
        self.client.futures_mark_price = lambda symbol=None: {
            "symbol": "ETHUSDT", "markPrice": "100.25", "indexPrice": "100.10",
            "lastFundingRate": "0.0001", "nextFundingTime": self.client.now_ms + 28800000,
            "time": self.client.now_ms,
        }
        with self.assertRaisesRegex(ValueError, "symbol does not match"):
            self.adapter.get_premium_index("BTCUSDT")
        self.client.futures_mark_price = lambda symbol=None: {
            "symbol": symbol, "markPrice": "0", "indexPrice": "100.10",
            "lastFundingRate": "0.0001", "nextFundingTime": self.client.now_ms + 28800000,
            "time": self.client.now_ms,
        }
        with self.assertRaisesRegex(ValueError, "prices must be positive"):
            self.adapter.get_premium_index("BTCUSDT")
        self.assertFalse(self.health.is_fresh("premium_index", "BTCUSDT", self.now))

    def test_premium_index_rejects_expired_next_funding_time(self):
        self.client.futures_mark_price = lambda symbol=None: {
            "symbol": symbol, "markPrice": "100.25", "indexPrice": "100.10",
            "lastFundingRate": "0.0001", "nextFundingTime": self.client.now_ms - 1,
            "time": self.client.now_ms,
        }
        with self.assertRaisesRegex(ValueError, "must be after the premium-index snapshot"):
            self.adapter.get_premium_index("BTCUSDT")
        self.assertFalse(self.health.is_fresh("premium_index", "BTCUSDT", self.now))

    def test_funding_rate_rejects_empty_or_ambiguous_response(self):
        for response in ([], [
            {"symbol": "BTCUSDT", "fundingRate": "0.0001", "fundingTime": self.client.now_ms},
            {"symbol": "BTCUSDT", "fundingRate": "0.0002", "fundingTime": self.client.now_ms},
        ]):
            self.client.futures_funding_rate = lambda symbol, limit, response=response: response
            with self.subTest(response=response), self.assertRaisesRegex(
                ValueError, "exactly one record"
            ):
                self.adapter.get_funding_rate("BTCUSDT")

    def test_funding_history_returns_stable_ordered_events_without_booking(self):
        first = self.client.now_ms - 10000
        second = self.client.now_ms
        captured = {}
        self.client.futures_funding_rate = lambda **kwargs: (
            captured.update(kwargs) or [
                {"symbol": kwargs["symbol"], "fundingRate": "0.0001",
                 "markPrice": "100.25", "rateType": "Regular", "fundingTime": first},
                {"symbol": kwargs["symbol"], "fundingRate": "-0.0002",
                 "markPrice": "101.5", "rateType": "Special", "fundingTime": second},
            ]
        )
        events = self.adapter.get_funding_history(
            "btcusdt", start_time_ms=first, end_time_ms=second, limit=20
        )
        self.assertEqual(captured, {
            "symbol": "BTCUSDT", "limit": 20,
            "startTime": first, "endTime": second,
        })
        self.assertEqual([event["funding_time_ms"] for event in events], [first, second])
        self.assertEqual(events[0]["event_id"], f"BTCUSDT:{first}")
        self.assertEqual(events[1]["rate_type"], "Special")
        self.assertEqual(events[1]["funding_mark_price"], Decimal("101.5"))
        self.assertTrue(self.health.is_fresh("funding", "BTCUSDT", self.now))

    def test_funding_history_rejects_duplicate_or_out_of_order_timestamps(self):
        event = {
            "symbol": "BTCUSDT", "fundingRate": "0.0001",
            "markPrice": "100.25", "rateType": "Regular",
            "fundingTime": self.client.now_ms - 10000,
        }
        for response in ([event, event], [dict(event, fundingTime=self.client.now_ms),
                                         event]):
            self.client.futures_funding_rate = (
                lambda response=response, **kwargs: response
            )
            with self.assertRaisesRegex(ValueError, "unique ascending timestamps"):
                self.adapter.get_funding_history("BTCUSDT")
        self.assertFalse(self.health.is_fresh("funding", "BTCUSDT", self.now))

    def test_funding_history_rejects_invalid_window_and_limit(self):
        with self.assertRaisesRegex(ValueError, "cannot exceed"):
            self.adapter.get_funding_history(
                "BTCUSDT", start_time_ms=200, end_time_ms=100
            )
        with self.assertRaisesRegex(ValueError, "limit"):
            self.adapter.get_funding_history("BTCUSDT", limit=1001)
        with self.assertRaisesRegex(ValueError, "non-negative integer"):
            self.adapter.get_funding_history("BTCUSDT", start_time_ms=True)

    def test_funding_rate_requires_positive_mark_price_and_documented_rate_type(self):
        valid = {
            "symbol": "BTCUSDT",
            "fundingRate": "0.0001",
            "markPrice": "100.25",
            "rateType": "Regular",
            "fundingTime": self.client.now_ms,
        }
        for field, invalid in (("markPrice", "0"), ("markPrice", "NaN"),
                               ("rateType", "Projected"), ("rateType", None)):
            payload = dict(valid)
            payload[field] = invalid
            self.client.futures_funding_rate = (
                lambda symbol, limit, payload=payload: [payload]
            )
            with self.subTest(field=field, invalid=invalid), self.assertRaises(ValueError):
                self.adapter.get_funding_rate("BTCUSDT")

    def test_funding_rate_requires_matching_symbol_and_valid_event_time(self):
        self.client.futures_funding_rate = lambda symbol, limit: [{
            "symbol": "ETHUSDT", "fundingRate": "0.0001",
            "markPrice": "100.25", "rateType": "Regular",
            "fundingTime": self.client.now_ms,
        }]
        with self.assertRaisesRegex(ValueError, "symbol does not match"):
            self.adapter.get_funding_rate("BTCUSDT")
        self.client.futures_funding_rate = lambda symbol, limit: [{
            "symbol": symbol, "fundingRate": "0.0001",
            "markPrice": "100.25", "rateType": "Regular",
            "fundingTime": self.client.now_ms + 0.5,
        }]
        with self.assertRaisesRegex(ValueError, "must be an integer"):
            self.adapter.get_funding_rate("BTCUSDT")

    def test_single_symbol_endpoints_reject_blank_symbols_without_calling_binance(self):
        def unexpected_call(*args, **kwargs):
            self.fail("Binance client must not be called for an invalid symbol")

        self.client.futures_exchange_info = unexpected_call
        self.client.futures_mark_price = unexpected_call
        self.client.futures_order_book = unexpected_call
        self.client.futures_klines = unexpected_call
        self.client.futures_funding_rate = unexpected_call
        self.client.futures_open_interest = unexpected_call
        self.client.futures_ticker = unexpected_call

        methods = (
            self.adapter.get_symbol_rules,
            self.adapter.get_mark_price,
            self.adapter.get_order_book,
            self.adapter.get_klines,
            self.adapter.get_premium_index,
            self.adapter.get_funding_rate,
            self.adapter.get_open_interest,
        )
        for method in methods:
            for invalid_symbol in ("", "   ", None):
                with self.subTest(method=method.__name__, symbol=invalid_symbol):
                    with self.assertRaisesRegex(ValueError, "symbol must be a non-empty string"):
                        method(invalid_symbol)

        for invalid_symbol in ("", "   "):
            with self.subTest(method="get_24h_ticker", symbol=invalid_symbol):
                with self.assertRaisesRegex(ValueError, "symbol must be a non-empty string"):
                    self.adapter.get_24h_ticker(invalid_symbol)

    def test_order_book_rejects_explicit_null_symbol_but_allows_omitted_symbol(self):
        self.client.futures_order_book = lambda symbol, limit: {
            "symbol": None,
            "lastUpdateId": 123,
            "T": self.client.now_ms,
            "bids": [["100.20", "5"]],
            "asks": [["100.30", "6"]],
        }
        with self.assertRaisesRegex(
            ValueError, "order-book response symbol must be a non-empty symbol string"
        ):
            self.adapter.get_order_book("BTCUSDT")

        self.client.futures_order_book = lambda symbol, limit: {
            "lastUpdateId": 123,
            "T": self.client.now_ms,
            "bids": [["100.20", "5"]],
            "asks": [["100.30", "6"]],
        }
        book = self.adapter.get_order_book("BTCUSDT")
        self.assertEqual(book.symbol, "BTCUSDT")

    def test_order_book_and_ticker_responses_must_match_requested_symbol(self):
        self.client.futures_order_book = lambda symbol, limit: {
            "symbol": "ETHUSDT",
            "bids": [["100.20", "5"]],
            "asks": [["100.30", "6"]],
        }
        with self.assertRaisesRegex(ValueError, "symbol does not match"):
            self.adapter.get_order_book("BTCUSDT")
        self.client.futures_ticker = lambda symbol=None: {
            "symbol": "ETHUSDT", "priceChangePercent": "1.2"
        }
        with self.assertRaisesRegex(ValueError, "symbol does not match"):
            self.adapter.get_24h_ticker("BTCUSDT")

    def test_ticker_freshness_uses_exchange_close_time(self):
        stale_ms = self.client.now_ms - 600000
        self.client.futures_ticker = lambda symbol=None: {
            "symbol": symbol, "priceChangePercent": "1.2",
            "lastPrice": "100.25", "quoteVolume": "12345", "closeTime": stale_ms
        }
        self.adapter.get_24h_ticker("BTCUSDT")
        state = self.health.snapshot("BTCUSDT", self.now)["channels"]["ticker_24h"]
        self.assertEqual(
            state["last_data_at"],
            datetime.fromtimestamp(stale_ms / 1000, tz=timezone.utc).isoformat(),
        )
        self.assertFalse(state["fresh"])

    def test_bulk_ticker_rejects_duplicate_symbols(self):
        self.client.futures_ticker = lambda symbol=None: [
            {"symbol": "BTCUSDT", "priceChangePercent": "1.2", "lastPrice": "100.25", "quoteVolume": "12345", "closeTime": self.client.now_ms},
            {"symbol": "BTCUSDT", "priceChangePercent": "1.3", "lastPrice": "100.25", "quoteVolume": "12345", "closeTime": self.client.now_ms},
        ]
        with self.assertRaisesRegex(ValueError, "duplicate 24h ticker symbol"):
            self.adapter.get_24h_ticker()

    def test_bulk_ticker_rejects_incomplete_expected_symbol_coverage_atomically(self):
        self.client.futures_ticker = lambda symbol=None: [
            {"symbol": "BTCUSDT", "priceChangePercent": "1.2",
             "lastPrice": "100.25", "quoteVolume": "12345", "closeTime": self.client.now_ms},
        ]
        with self.assertRaisesRegex(
            ValueError, "missing expected symbols: ETHUSDT"
        ):
            self.adapter.get_24h_ticker(expected_symbols={"BTCUSDT", "ETHUSDT"})
        self.assertFalse(self.health.is_fresh("ticker_24h", "BTCUSDT", self.now))
        self.assertFalse(self.health.is_fresh("ticker_24h", "ETHUSDT", self.now))

    def test_open_interest_requires_matching_symbol_and_exchange_timestamp(self):
        self.client.futures_open_interest = lambda symbol: {
            "symbol": "ETHUSDT", "openInterest": "1234.5", "time": self.client.now_ms
        }
        with self.assertRaisesRegex(ValueError, "symbol does not match"):
            self.adapter.get_open_interest("BTCUSDT")
        self.client.futures_open_interest = lambda symbol: {
            "symbol": symbol, "openInterest": "1234.5"
        }
        with self.assertRaisesRegex(ValueError, "must be an integer"):
            self.adapter.get_open_interest("BTCUSDT")

    def test_future_exchange_timestamps_are_rejected_without_poisoning_health(self):
        future_ms = self.client.now_ms + 60000
        self.client.futures_mark_price = lambda symbol=None: {
            "symbol": symbol, "markPrice": "100.25", "time": future_ms
        }
        with self.assertRaisesRegex(ValueError, "cannot be in the future"):
            self.adapter.get_mark_price("BTCUSDT")
        state = self.health.snapshot("BTCUSDT", self.now)["channels"]["mark_price"]
        self.assertIsNone(state["last_success"])
        self.assertEqual(state["consecutive_failures"], 1)
        self.assertFalse(self.health.can_open_new_entries("BTCUSDT", self.now))

        self.client.futures_open_interest = lambda symbol: {
            "symbol": symbol, "openInterest": "1234.5", "time": future_ms
        }
        with self.assertRaisesRegex(ValueError, "cannot be in the future"):
            self.adapter.get_open_interest("BTCUSDT")
        state = self.health.snapshot("BTCUSDT", self.now)["channels"]["open_interest"]
        self.assertIsNone(state["last_success"])
        self.assertEqual(state["consecutive_failures"], 1)

    def test_malformed_raw_order_book_payload_is_rejected(self):
        self.client.futures_order_book = lambda symbol, limit: [
            ["100.20", "5"], ["100.30", "6"]
        ]
        with self.assertRaisesRegex(ValueError, "response must be an object"):
            self.adapter.get_order_book("BTCUSDT")

    def test_mark_price_health_uses_exchange_data_timestamp(self):
        stale_ms = self.client.now_ms - 60000
        self.client.futures_mark_price = lambda symbol=None: {
            "symbol": symbol, "markPrice": "100.25", "time": stale_ms
        }
        price = self.adapter.get_mark_price("BTCUSDT")
        self.assertEqual(str(price), "100.25")
        state = self.health.snapshot("BTCUSDT", self.now)["channels"]["mark_price"]
        self.assertEqual(
            state["last_data_at"],
            datetime.fromtimestamp(stale_ms / 1000, tz=timezone.utc).isoformat(),
        )
        self.assertFalse(state["fresh"])
        self.assertFalse(self.health.can_open_new_entries("BTCUSDT", self.now))

    def test_order_book_requires_positive_integral_update_id(self):
        for update_id in (None, 0, -1, 123.5, "bad"):
            self.client.futures_order_book = (
                lambda symbol, limit, update_id=update_id: {
                    "lastUpdateId": update_id,
                    "E": self.client.now_ms,
                    "T": self.client.now_ms,
                    "bids": [["100.20", "5"]],
                    "asks": [["100.30", "6"]],
                }
            )
            with self.subTest(update_id=update_id), self.assertRaises(ValueError):
                self.adapter.get_order_book("BTCUSDT")
        state = self.health.snapshot("BTCUSDT", self.now)["channels"]["order_book"]
        self.assertIsNone(state["last_success"])

    def test_order_book_rejects_more_levels_than_requested(self):
        bids = [[str(100 - index / 100), "1"] for index in range(6)]
        asks = [[str(101 + index / 100), "1"] for index in range(6)]
        self.client.futures_order_book = lambda symbol, limit: {
            "lastUpdateId": 123,
            "E": self.client.now_ms,
            "T": self.client.now_ms,
            "bids": bids,
            "asks": asks,
        }
        with self.assertRaisesRegex(ValueError, "bids exceed requested depth limit"):
            self.adapter.get_order_book("BTCUSDT", limit=5)
        state = self.health.snapshot("BTCUSDT", self.now)["channels"]["order_book"]
        self.assertIsNone(state["last_success"])

    def test_order_book_requires_exchange_transaction_timestamp(self):
        self.client.futures_order_book = lambda symbol, limit: {
            "lastUpdateId": 123,
            "bids": [["100.20", "5"]],
            "asks": [["100.30", "6"]],
        }
        with self.assertRaisesRegex(ValueError, "must be an integer"):
            self.adapter.get_order_book("BTCUSDT")
        state = self.health.snapshot("BTCUSDT", self.now)["channels"]["order_book"]
        self.assertIsNone(state["last_success"])

    def test_order_book_rejects_future_exchange_timestamps_before_marking_fresh(self):
        future_ms = self.client.now_ms + 60000
        for payload in (
            {"T": future_ms, "E": future_ms},
            {"T": self.client.now_ms, "E": future_ms},
            {"T": future_ms, "E": self.client.now_ms},
        ):
            self.client.futures_order_book = (
                lambda symbol, limit, payload=payload: {
                    "lastUpdateId": 123,
                    **payload,
                    "bids": [["100.20", "5"]],
                    "asks": [["100.30", "6"]],
                }
            )
            with self.subTest(payload=payload), self.assertRaisesRegex(
                ValueError, "cannot be in the future"
            ):
                self.adapter.get_order_book("BTCUSDT")
        state = self.health.snapshot("BTCUSDT", self.now)["channels"]["order_book"]
        self.assertIsNone(state["last_success"])
        self.assertFalse(self.health.is_fresh("order_book", "BTCUSDT", self.now))

    def test_order_book_rejects_mark_price_timestamp_skew(self):
        self.client.futures_mark_price = lambda symbol: {
            "symbol": symbol,
            "markPrice": "100.25",
            "time": self.client.now_ms - 3000,
        }
        with self.assertRaisesRegex(ValueError, "timestamps exceed allowed skew"):
            self.adapter.get_order_book("BTCUSDT")
        self.assertTrue(self.health.is_fresh("mark_price", "BTCUSDT", self.now))
        self.assertFalse(self.health.is_fresh("order_book", "BTCUSDT", self.now))

    def test_order_book_freshness_uses_exchange_transaction_time(self):
        stale_ms = self.client.now_ms - 5000
        self.client.futures_order_book = lambda symbol, limit: {
            "lastUpdateId": 123,
            "E": stale_ms,
            "T": stale_ms,
            "bids": [["100.20", "5"]],
            "asks": [["100.30", "6"]],
        }
        self.client.futures_mark_price = lambda symbol: {
            "symbol": symbol, "markPrice": "100.25", "time": stale_ms,
        }
        book = self.adapter.get_order_book("BTCUSDT")
        self.assertEqual(
            book.captured_at,
            datetime.fromtimestamp(stale_ms / 1000, tz=timezone.utc),
        )
        state = self.health.snapshot("BTCUSDT", self.now)["channels"]["order_book"]
        self.assertIsNotNone(state["last_success"])
        self.assertEqual(state["last_data_at"], book.captured_at.isoformat())
        self.assertFalse(state["fresh"])
        self.assertFalse(self.health.can_manage_position("BTCUSDT", self.now))
        fill = PaperExecutionSimulator().simulate_market_order(
            book=book, side="BUY", quantity="1", now=self.now
        )
        self.assertFalse(fill.accepted)
        self.assertEqual(fill.reason, "STALE_ORDER_BOOK")

    def test_order_book_combines_visible_depth_with_mark_price(self):
        book = self.adapter.get_order_book("btcusdt", limit=20)
        self.assertEqual(book.symbol, "BTCUSDT")
        self.assertEqual(str(book.mark_price), "100.25")
        self.assertEqual(book.mark_price_at, book.captured_at)
        self.assertEqual(str(book.bids[0].price), "100.20")
        self.assertEqual(str(book.asks[0].price), "100.30")
        state = self.health.snapshot("BTCUSDT")["channels"]["order_book"]
        self.assertEqual(
            datetime.fromisoformat(state["last_data_at"]), book.captured_at
        )
        self.assertLessEqual(state["age_seconds"], 2.0)
        self.assertTrue(self.health.can_manage_position("BTCUSDT"))

    def test_klines_can_include_current_candle_without_future_dating_freshness(self):
        open_time = self.client.kline_now_ms
        close_time = open_time + 300000 - 1
        current = [
            open_time, "100", "101", "99", "100.5", "10",
            close_time, "1000", 20, "5", "500", "0",
        ]
        self.client.futures_klines = (
            lambda symbol, interval, limit: [current]
        )
        rows = self.adapter.get_klines(
            "BTCUSDT", interval="5m", limit=1,
            closed_only=False, now=self.now,
        )
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["is_closed"])
        state = self.health.snapshot("BTCUSDT", self.now)["channels"]["klines"]
        self.assertTrue(state["fresh"])
        self.assertEqual(state["last_data_at"], self.now.isoformat())

    def test_kline_rejects_misaligned_open_time_and_unsupported_interval(self):
        open_time = self.client.kline_now_ms - 300000 + 1000
        misaligned = [
            open_time, "100", "101", "99", "100.5", "10",
            open_time + 300000 - 1, "1000", 20, "5", "500", "0",
        ]
        self.client.futures_klines = (
            lambda symbol, interval, limit: [misaligned]
        )
        with self.assertRaisesRegex(ValueError, "not aligned"):
            self.adapter.get_klines(
                "BTCUSDT", interval="5m", limit=1, now=self.now
            )
        with self.assertRaisesRegex(ValueError, "unsupported USD-M kline interval"):
            self.adapter.get_klines(
                "BTCUSDT", interval="2m", limit=1, now=self.now
            )

    def test_kline_rejects_more_rows_than_requested_limit(self):
        now_ms = self.client.kline_now_ms
        first = [
            now_ms - 600000, "100", "101", "99", "100.5", "10",
            now_ms - 300001, "1000", 20, "5", "500", "0",
        ]
        second = [
            now_ms - 300000, "100", "101", "99", "100.5", "10",
            now_ms - 1, "1000", 20, "5", "500", "0",
        ]
        self.client.futures_klines = (
            lambda symbol, interval, limit: [first, second]
        )
        with self.assertRaisesRegex(ValueError, "exceeds requested limit"):
            self.adapter.get_klines(
                "BTCUSDT", interval="5m", limit=1, now=self.now
            )

    def test_klines_exclude_the_current_unclosed_candle(self):
        rows = self.adapter.get_klines(
            "BTCUSDT", interval="5m", limit=2, now=self.now
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(str(rows[0]["close"]), "100.5")
        self.assertTrue(rows[0]["is_closed"])
        self.assertTrue(self.health.is_fresh("klines", "BTCUSDT", self.now))

    def test_invalid_kline_ohlc_and_volume_are_rejected(self):
        invalid_rows = [
            [self.client.kline_now_ms - 300000, "100", "99", "98", "100.5", "10",
             self.client.kline_now_ms - 1, "1000", 20, "5", "500", "0"],
            [self.client.kline_now_ms - 300000, "100", "101", "99", "100.5", "-1",
             self.client.kline_now_ms - 1, "1000", 20, "0", "500", "0"],
            [self.client.kline_now_ms - 300000, "100", "101", "99", "100.5", "10",
             self.client.kline_now_ms - 1, "1000", 20, "11", "500", "0"],
        ]
        for row in invalid_rows:
            self.client.futures_klines = lambda symbol, interval, limit, row=row: [row]
            with self.subTest(row=row), self.assertRaises(ValueError):
                self.adapter.get_klines("BTCUSDT", interval="5m", limit=1, now=self.now)

    def test_duplicate_or_out_of_order_klines_are_rejected(self):
        now_ms = self.client.kline_now_ms
        first = [now_ms - 600000, "100", "101", "99", "100.5", "10",
                 now_ms - 300001, "1000", 20, "5", "500", "0"]
        duplicate = list(first)
        self.client.futures_klines = lambda symbol, interval, limit: [first, duplicate]
        with self.assertRaisesRegex(ValueError, "strictly chronological"):
            self.adapter.get_klines("BTCUSDT", interval="5m", limit=2, now=self.now)

    def test_kline_rejects_malformed_rows_fractional_fields_and_non_monotonic_closes(self):
        now_ms = self.client.kline_now_ms
        valid = [now_ms - 300000, "100", "101", "99", "100.5", "10",
                 now_ms - 1, "1000", 20, "5", "500", "0"]
        self.client.futures_klines = lambda symbol, interval, limit: [valid, ["short"]]
        with self.assertRaisesRegex(ValueError, "exactly 12 fields"):
            self.adapter.get_klines("BTCUSDT", interval="5m", limit=2, now=self.now)

        fractional_time = list(valid)
        fractional_time[0] = now_ms - 300000 + 0.5
        self.client.futures_klines = lambda symbol, interval, limit: [fractional_time]
        with self.assertRaisesRegex(ValueError, "must be an integer"):
            self.adapter.get_klines("BTCUSDT", interval="5m", limit=1, now=self.now)

        fractional_trades = list(valid)
        fractional_trades[8] = 20.5
        self.client.futures_klines = lambda symbol, interval, limit: [fractional_trades]
        with self.assertRaisesRegex(ValueError, "trade count must be an integer"):
            self.adapter.get_klines("BTCUSDT", interval="5m", limit=1, now=self.now)

        first = [now_ms - 300000, "100", "101", "99", "100.5", "10",
                 now_ms - 1, "1000", 20, "5", "500", "0"]
        second = [now_ms - 600000, "100", "101", "99", "100.5", "10",
                  now_ms - 300001, "1000", 20, "5", "500", "0"]
        self.client.futures_klines = lambda symbol, interval, limit: [first, second]
        with self.assertRaisesRegex(ValueError, "strictly chronological"):
            self.adapter.get_klines("BTCUSDT", interval="5m", limit=2, now=self.now)

    def test_kline_gaps_are_rejected_before_marking_channel_fresh(self):
        now_ms = self.client.kline_now_ms
        first = [now_ms - 900000, "100", "101", "99", "100.5", "10",
                 now_ms - 600001, "1000", 20, "5", "500", "0"]
        second = [now_ms - 300000, "100", "101", "99", "100.5", "10",
                  now_ms - 1, "1000", 20, "5", "500", "0"]
        self.client.futures_klines = lambda symbol, interval, limit: [first, second]
        with self.assertRaisesRegex(ValueError, "missing interval"):
            self.adapter.get_klines("BTCUSDT", interval="5m", limit=2, now=self.now)
        self.assertFalse(self.health.is_fresh("klines", "BTCUSDT", self.now))

    def test_contiguous_closed_klines_are_accepted(self):
        now_ms = self.client.kline_now_ms
        first = [now_ms - 600000, "100", "101", "99", "100.5", "10",
                 now_ms - 300001, "1000", 20, "5", "500", "0"]
        second = [now_ms - 300000, "100", "101", "99", "100.5", "10",
                  now_ms - 1, "1000", 20, "5", "500", "0"]
        self.client.futures_klines = lambda symbol, interval, limit: [first, second]
        rows = self.adapter.get_klines("BTCUSDT", interval="5m", limit=2, now=self.now)
        self.assertEqual(len(rows), 2)
        self.assertTrue(self.health.is_fresh("klines", "BTCUSDT", self.now))

    def test_kline_rejects_candle_duration_that_does_not_match_requested_interval(self):
        now_ms = self.client.kline_now_ms
        malformed = [
            now_ms - 3600000, "100", "101", "99", "100.5", "10",
            now_ms - 1, "1000", 20, "5", "500", "0",
        ]
        self.client.futures_klines = (
            lambda symbol, interval, limit: [malformed]
        )
        with self.assertRaisesRegex(
            ValueError, "close time does not match requested interval"
        ):
            self.adapter.get_klines(
                "BTCUSDT", interval="5m", limit=1, now=self.now
            )
        self.assertFalse(self.health.is_fresh("klines", "BTCUSDT", self.now))

    def test_monthly_kline_freshness_uses_actual_calendar_month_duration(self):
        open_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
        close_at = datetime(2026, 12, 31, 23, 59, 59, 999000, tzinfo=timezone.utc)
        current = datetime(2027, 1, 31, 12, 0, tzinfo=timezone.utc)
        row = [
            int(open_at.timestamp() * 1000),
            "100", "101", "99", "100.5", "10",
            int(close_at.timestamp() * 1000),
            "1000", 20, "5", "500", "0",
        ]
        self.client.futures_klines = (
            lambda symbol, interval, limit: [row]
        )
        rows = self.adapter.get_klines(
            "BTCUSDT", interval="1M", limit=1, now=current
        )
        self.assertEqual(len(rows), 1)
        state = self.health.snapshot("BTCUSDT", current)["channels"]["klines"]
        self.assertEqual(state["freshness_limit_seconds"], 31 * 86400 + 60)
        self.assertTrue(state["fresh"])

    def test_old_closed_candles_are_stale_after_successful_request(self):
        now_ms = self.client.kline_now_ms
        stale_row = [
            now_ms - 1500000,
            "100", "101", "99", "100", "1",
            now_ms - 1200001,
            "100", 1, "1", "100", "0",
        ]
        self.client.futures_klines = lambda symbol, interval, limit: [stale_row]
        rows = self.adapter.get_klines(
            "BTCUSDT", interval="5m", limit=1, now=self.now
        )
        self.assertEqual(len(rows), 1)
        state = self.health.snapshot("BTCUSDT", self.now)["channels"]["klines"]
        self.assertIsNotNone(state["last_success"])
        self.assertIsNotNone(state["last_data_at"])
        self.assertGreater(state["age_seconds"], 1000)
        self.assertFalse(state["fresh"])
        self.assertFalse(self.health.can_open_new_entries("BTCUSDT", self.now))

    def test_funding_and_open_interest_are_parsed_as_decimals(self):
        funding = self.adapter.get_funding_rate("BTCUSDT")
        oi = self.adapter.get_open_interest("BTCUSDT")
        self.assertEqual(str(funding["funding_rate"]), "0.0001")
        self.assertEqual(str(funding["funding_mark_price"]), "100.25")
        self.assertEqual(funding["rate_type"], "Regular")
        self.assertEqual(str(oi["open_interest"]), "1234.5")
        self.assertTrue(self.health.is_fresh("funding", "BTCUSDT"))
        self.assertTrue(self.health.is_fresh("open_interest", "BTCUSDT", self.now))

    def test_funding_info_prefers_current_python_binance_v1_method(self):
        calls = []
        self.client.futures_v1_get_funding_info = lambda: calls.append("v1") or [{
            "symbol": "BTCUSDT", "fundingIntervalHours": 4,
            "adjustedFundingRateCap": "0.1",
            "adjustedFundingRateFloor": "-0.1",
        }]
        self.client.futures_funding_info = lambda: calls.append("legacy") or []
        result = self.adapter.get_funding_info()
        self.assertEqual(calls, ["v1"])
        self.assertEqual(result["BTCUSDT"]["funding_interval_hours"], 4)
    def test_funding_info_adjusts_settled_event_freshness_by_symbol(self):
        info_calls = 0
        def funding_info_response():
            nonlocal info_calls
            info_calls += 1
            return [{
                "symbol": "ADJUSDT",
                "adjustedFundingRateCap": "0.025",
                "adjustedFundingRateFloor": "-0.025",
                "fundingIntervalHours": 1,
                "disclaimer": False,
            }]
        self.client.futures_funding_info = funding_info_response
        info = self.adapter.get_funding_info()
        self.assertEqual(info["ADJUSDT"]["funding_interval_hours"], 1)
        self.assertTrue(self.health.is_fresh("funding_info", now=datetime.now(timezone.utc)))

        old_funding_time = self.client.now_ms - 2 * 60 * 60 * 1000
        self.client.futures_funding_rate = lambda symbol, limit: [{
            "symbol": symbol, "fundingRate": "0.0001",
            "markPrice": "100.25", "rateType": "Regular",
            "fundingTime": old_funding_time,
        }]
        self.adapter.get_funding_rate("ADJUSDT")
        self.assertFalse(self.health.is_fresh("funding", "ADJUSDT", self.now))

        self.adapter.get_funding_rate("DEFAULTUSDT")
        self.assertTrue(self.health.is_fresh("funding", "DEFAULTUSDT", self.now))
        self.assertEqual(info_calls, 1)

    def test_rejected_funding_info_timestamp_does_not_replace_last_good_cache(self):
        valid = {
            "symbol": "BTCUSDT",
            "adjustedFundingRateCap": "0.025",
            "adjustedFundingRateFloor": "-0.025",
            "fundingIntervalHours": 1,
            "disclaimer": False,
        }
        self.client.futures_funding_info = lambda: [valid]
        accepted = self.adapter.get_funding_info()
        self.assertEqual(accepted["BTCUSDT"]["funding_interval_hours"], 1)
        previous_cache = {
            symbol: dict(value)
            for symbol, value in self.adapter._funding_info_cache.items()
        }
        previous_loaded_at = self.adapter._funding_info_loaded_at

        rejected = dict(valid, symbol="ETHUSDT", fundingIntervalHours=4)
        original_record_success = self.health.record_success

        def reject_funding_info(channel, *args, **kwargs):
            if channel == "funding_info":
                return False
            return original_record_success(channel, *args, **kwargs)

        self.health.record_success = reject_funding_info
        self.client.futures_funding_info = lambda: [rejected]
        with self.assertRaisesRegex(ValueError, "out-of-order funding-info receive timestamp"):
            self.adapter.get_funding_info()

        self.assertEqual(self.adapter._funding_info_cache, previous_cache)
        self.assertEqual(self.adapter._funding_info_loaded_at, previous_loaded_at)
        self.assertEqual(self.adapter._funding_interval_hours_for("BTCUSDT"), 1)

    def test_future_funding_info_cache_timestamp_is_not_considered_fresh(self):
        self.adapter._funding_info_cache = {
            "BTCUSDT": {
                "symbol": "BTCUSDT",
                "funding_interval_hours": 1,
                "adjusted_funding_rate_cap": Decimal("0.025"),
                "adjusted_funding_rate_floor": Decimal("-0.025"),
                "disclaimer": False,
            }
        }
        self.adapter._funding_info_loaded_at = datetime.now(timezone.utc) + timedelta(seconds=60)
        calls = 0
        def fresh_response():
            nonlocal calls
            calls += 1
            return [{
                "symbol": "BTCUSDT",
                "adjustedFundingRateCap": "0.025",
                "adjustedFundingRateFloor": "-0.025",
                "fundingIntervalHours": 2,
                "disclaimer": False,
            }]
        self.client.futures_funding_info = fresh_response
        self.assertEqual(self.adapter._funding_interval_hours_for("BTCUSDT"), 2)
        self.assertEqual(calls, 1)

    def test_funding_info_rejects_duplicate_symbols_and_invalid_intervals(self):
        valid = {
            "symbol": "BTCUSDT",
            "adjustedFundingRateCap": "0.025",
            "adjustedFundingRateFloor": "-0.025",
            "fundingIntervalHours": 8,
            "disclaimer": False,
        }
        for response in ([valid, valid], [dict(valid, fundingIntervalHours=0)]):
            self.client.futures_funding_info = lambda response=response: response
            with self.subTest(response=response), self.assertRaises(ValueError):
                self.adapter.get_funding_info()
        state = self.health.snapshot("BTCUSDT", self.now)["channels"]["funding_info"]
        self.assertEqual(state["consecutive_failures"], 2)

    def test_funding_freshness_uses_exchange_funding_event_time(self):
        stale_ms = self.client.now_ms - 9 * 3600000
        self.client.futures_funding_rate = lambda symbol, limit: [{
            "symbol": symbol,
            "fundingRate": "0.0001",
            "markPrice": "100.25",
            "rateType": "Regular",
            "fundingTime": stale_ms,
        }]
        self.adapter.get_funding_rate("BTCUSDT")
        state = self.health.snapshot("BTCUSDT", self.now)["channels"]["funding"]
        self.assertEqual(
            state["last_data_at"],
            datetime.fromtimestamp(stale_ms / 1000, tz=timezone.utc).isoformat(),
        )
        self.assertGreater(state["age_seconds"], 8 * 3600)
        self.assertFalse(state["fresh"])

    def test_bulk_ticker_updates_each_symbol_health(self):
        self.adapter.get_24h_ticker()
        self.assertTrue(self.health.is_fresh("ticker_24h", "BTCUSDT"))
        self.assertTrue(self.health.is_fresh("ticker_24h", "ETHUSDT"))

    def test_24h_ticker_validates_numeric_fields_before_marking_batch_fresh(self):
        self.client.futures_ticker = lambda symbol=None: [
            {"symbol": "BTCUSDT", "priceChangePercent": "1.2",
             "lastPrice": "100.25", "quoteVolume": "12345", "closeTime": self.client.now_ms},
            {"symbol": "ETHUSDT", "priceChangePercent": "bad",
             "lastPrice": "50.5", "quoteVolume": "6789", "closeTime": self.client.now_ms},
        ]
        with self.assertRaisesRegex(ValueError, "priceChangePercent"):
            self.adapter.get_24h_ticker()
        self.assertFalse(self.health.is_fresh("ticker_24h", "BTCUSDT", self.now))
        self.assertFalse(self.health.is_fresh("ticker_24h", "ETHUSDT", self.now))

    def test_bulk_ticker_rejects_out_of_order_symbol_batch_atomically(self):
        self.health.record_success(
            "ticker_24h", "BTCUSDT", at=self.now, data_at=self.now
        )
        self.client.futures_ticker = lambda: [
            {
                "symbol": "BTCUSDT", "lastPrice": "100",
                "quoteVolume": "1000", "priceChangePercent": "1",
                "closeTime": self.client.now_ms - 1000,
            },
            {
                "symbol": "ETHUSDT", "lastPrice": "50",
                "quoteVolume": "1000", "priceChangePercent": "1",
                "closeTime": self.client.now_ms,
            },
        ]
        with self.assertRaisesRegex(ValueError, "out-of-order symbol data"):
            self.adapter.get_24h_ticker(expected_symbols={"BTCUSDT", "ETHUSDT"})
        self.assertFalse(self.health.is_fresh("ticker_24h", "ETHUSDT", self.now))
        state = self.health.snapshot("BTCUSDT", self.now)["channels"]["ticker_24h"]
        self.assertEqual(state["last_data_at"], self.now.isoformat())

    def test_bulk_ticker_rejects_future_timestamp_before_any_symbol_is_fresh(self):
        future_ms = self.client.now_ms + 60000
        self.client.futures_ticker = lambda symbol=None: [
            {"symbol": "BTCUSDT", "priceChangePercent": "1.2",
             "lastPrice": "100.25", "quoteVolume": "12345", "closeTime": self.client.now_ms},
            {"symbol": "ETHUSDT", "priceChangePercent": "-0.5",
             "lastPrice": "50.5", "quoteVolume": "6789", "closeTime": future_ms},
        ]
        with self.assertRaisesRegex(ValueError, "cannot be in the future"):
            self.adapter.get_24h_ticker()
        self.assertFalse(self.health.is_fresh("ticker_24h", "BTCUSDT", self.now))
        self.assertFalse(self.health.is_fresh("ticker_24h", "ETHUSDT", self.now))

    def test_24h_ticker_rejects_nonpositive_price_and_negative_quote_volume(self):
        invalid = (
            {"symbol": "BTCUSDT", "priceChangePercent": "1.2",
             "lastPrice": "0", "quoteVolume": "12345", "closeTime": self.client.now_ms},
            {"symbol": "BTCUSDT", "priceChangePercent": "1.2",
             "lastPrice": "100", "quoteVolume": "-1", "closeTime": self.client.now_ms},
        )
        for payload in invalid:
            self.client.futures_ticker = lambda symbol=None, payload=payload: payload
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.adapter.get_24h_ticker("BTCUSDT")
        self.assertFalse(self.health.is_fresh("ticker_24h", "BTCUSDT", self.now))

    def test_concurrent_funding_refresh_serializes_failure_before_success_publication(self):
        self.health = MarketDataHealth()
        self.adapter = BinanceUsdMMarketData(self.client, self.health)
        first_entered = threading.Event()
        second_attempting = threading.Event()
        second_entered = threading.Event()
        release_first = threading.Event()
        guard = threading.Lock()
        calls = 0
        active = 0
        maximum_active = 0
        errors = []

        class RateLimitError(RuntimeError):
            status_code = 429
            headers = {"Retry-After": "1"}

        def funding_info():
            nonlocal calls, active, maximum_active
            with guard:
                calls += 1
                call_number = calls
                active += 1
                maximum_active = max(maximum_active, active)
            try:
                if call_number == 1:
                    first_entered.set()
                    release_first.wait(3)
                    raise RateLimitError("HTTP 429 rate limited")
                second_entered.set()
                return [{
                    "symbol": "BTCUSDT", "fundingIntervalHours": 6,
                    "adjustedFundingRateCap": "0.1",
                    "adjustedFundingRateFloor": "-0.1",
                }]
            finally:
                with guard:
                    active -= 1

        self.client.futures_funding_info = funding_info

        def first_worker():
            try:
                self.adapter.get_funding_info()
            except Exception as exc:
                errors.append(exc)

        def second_worker():
            second_attempting.set()
            try:
                self.adapter.get_funding_info()
            except Exception as exc:
                errors.append(exc)

        first = threading.Thread(target=first_worker)
        first.start()
        self.assertTrue(first_entered.wait(2))
        second = threading.Thread(target=second_worker)
        second.start()
        self.assertTrue(second_attempting.wait(2))
        self.assertFalse(second_entered.wait(0.2))
        release_first.set()
        first.join(3)
        second.join(3)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(calls, 2)
        self.assertEqual(maximum_active, 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], RateLimitError)
        self.assertEqual(
            self.adapter._funding_info_cache["BTCUSDT"]["funding_interval_hours"],
            6,
        )
        state = self.health.snapshot("BTCUSDT")["channels"]["funding_info"]
        self.assertEqual(state["consecutive_failures"], 0)
    def test_http_rate_limits_are_not_retried_by_the_adapter(self):
        class RateLimitError(RuntimeError):
            def __init__(self, status_code):
                super().__init__(f"HTTP {status_code} rate limited")
                self.status_code = status_code
                self.headers = {"Retry-After": "2"}

        for status_code in (418, 429):
            self.health = MarketDataHealth()
            self.adapter = BinanceUsdMMarketData(self.client, self.health)
            calls = []

            def fail(symbol=None, status_code=status_code):
                calls.append(symbol)
                raise RateLimitError(status_code)

            self.client.futures_mark_price = fail
            with self.subTest(status_code=status_code), self.assertRaises(RateLimitError):
                self.adapter.get_mark_price("BTCUSDT")
            self.assertEqual(calls, ["BTCUSDT"])
            state = self.health.snapshot("BTCUSDT")["channels"]["mark_price"]
            self.assertEqual(state["consecutive_failures"], 1)

    def test_rate_limit_refresh_does_not_fall_back_to_stale_funding_cache(self):
        stale_cache = {"BTCUSDT": {"funding_interval_hours": 4}}
        self.adapter._funding_info_cache = stale_cache.copy()
        self.adapter._funding_info_loaded_at = datetime.now(timezone.utc) - timedelta(seconds=901)
        calls = []

        class RateLimitError(RuntimeError):
            status_code = 429
            headers = {"Retry-After": "3"}

        def fail_funding_info():
            calls.append("funding_info")
            raise RateLimitError("HTTP 429 rate limited")

        funding_calls = []
        self.client.futures_funding_info = fail_funding_info
        self.client.futures_funding_rate = lambda **kwargs: funding_calls.append(kwargs) or []
        with self.assertRaises(RateLimitError):
            self.adapter.get_funding_rate("BTCUSDT")
        self.assertEqual(calls, ["funding_info"])
        self.assertEqual(funding_calls, [])
        self.assertEqual(self.adapter._funding_info_cache, stale_cache)
        state = self.health.snapshot("BTCUSDT")["channels"]["funding_info"]
        self.assertEqual(state["consecutive_failures"], 1)
    def test_market_data_failure_is_recorded_and_propagated(self):
        self.client.fail_mark = True
        with self.assertRaises(RuntimeError):
            self.adapter.get_mark_price("BTCUSDT")
        state = self.health.snapshot("BTCUSDT")["channels"]["mark_price"]
        self.assertEqual(state["consecutive_failures"], 1)
        self.assertIn("outage", state["last_error"])

    def test_unsupported_order_book_depth_is_rejected(self):
        with self.assertRaises(ValueError):
            self.adapter.get_order_book("BTCUSDT", limit=17)


class PublicHttpTransportPolicyTests(unittest.TestCase):
    class Raw:
        def __init__(self, body):
            self.body = body
            self.read_args = None

        def read(self, amount, decode_content=False):
            self.read_args = (amount, decode_content)
            return self.body[:amount]

    class Response:
        def __init__(self, body=b"{}", status=200, headers=None):
            self.status_code = status
            self.headers = headers or {}
            self.raw = PublicHttpTransportPolicyTests.Raw(body)
            self.closed = False

        def close(self):
            self.closed = True

    def test_default_adapter_constructs_unauthenticated_client_and_closes_it(self):
        captured = {}

        class StubClient:
            def __init__(self, api_key=None, api_secret=None, requests_params=None):
                captured["api_key"] = api_key
                captured["api_secret"] = api_secret
                captured["requests_params"] = requests_params
                captured["closed"] = False

            def close_connection(self):
                captured["closed"] = True

        package = types.ModuleType("binance")
        package.__path__ = []
        client_module = types.ModuleType("binance.client")
        client_module.Client = StubClient
        with patch.dict(sys.modules, {"binance": package, "binance.client": client_module}):
            adapter = BinanceUsdMMarketData()
        self.assertIsNone(captured["api_key"])
        self.assertIsNone(captured["api_secret"])
        params = captured["requests_params"]
        self.assertEqual(params["timeout"], (5, 10))
        self.assertFalse(params["allow_redirects"])
        self.assertTrue(params["verify"])
        self.assertTrue(params["stream"])
        self.assertIs(params["hooks"]["response"], _bounded_public_response)
        adapter.close()
        self.assertTrue(captured["closed"])
    def test_default_client_policy_disables_redirects_and_bounds_timeouts(self):
        params = _public_requests_params()
        self.assertEqual(params["timeout"], (5, 10))
        self.assertFalse(params["allow_redirects"])
        self.assertTrue(params["verify"])
        self.assertTrue(params["stream"])
        self.assertIs(params["hooks"]["response"], _bounded_public_response)

    def test_response_hook_caches_only_a_bounded_decoded_body(self):
        response = self.Response(b"{\"ok\":true}")
        with patch("elite_trader_v10.market_data.MAX_PUBLIC_RESPONSE_BYTES", 32):
            returned = _bounded_public_response(response)
        self.assertIs(returned, response)
        self.assertEqual(response._content, b"{\"ok\":true}")
        self.assertTrue(response._content_consumed)
        self.assertEqual(response.raw.read_args, (33, True))
        self.assertTrue(response.closed)

    def test_redirect_responses_are_rejected_without_reading_body(self):
        response = self.Response(b"redirect", status=302)
        with self.assertRaisesRegex(ValueError, "redirects are not permitted"):
            _bounded_public_response(response)
        self.assertTrue(response.closed)
        self.assertIsNone(response.raw.read_args)

    def test_declared_oversized_response_is_rejected_before_body_read(self):
        response = self.Response(b"ignored", headers={"Content-Length": "5"})
        with patch("elite_trader_v10.market_data.MAX_PUBLIC_RESPONSE_BYTES", 4):
            with self.assertRaisesRegex(ValueError, "exceeds the size limit"):
                _bounded_public_response(response)
        self.assertTrue(response.closed)
        self.assertIsNone(response.raw.read_args)

    def test_chunked_or_missing_length_body_is_still_hard_bounded(self):
        response = self.Response(b"12345")
        with patch("elite_trader_v10.market_data.MAX_PUBLIC_RESPONSE_BYTES", 4):
            with self.assertRaisesRegex(ValueError, "exceeds the size limit"):
                _bounded_public_response(response)
        self.assertTrue(response.closed)
        self.assertEqual(response.raw.read_args, (5, True))

    def test_invalid_content_length_and_missing_stream_fail_closed(self):
        invalid_length = self.Response(headers={"Content-Length": "not-a-number"})
        with self.assertRaisesRegex(ValueError, "length is invalid"):
            _bounded_public_response(invalid_length)
        self.assertTrue(invalid_length.closed)
        missing_stream = self.Response()
        missing_stream.raw = None
        with self.assertRaisesRegex(ValueError, "stream is unavailable"):
            _bounded_public_response(missing_stream)
        self.assertTrue(missing_stream.closed)

if __name__ == "__main__":
    unittest.main(verbosity=2)
