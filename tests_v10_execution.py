"""Tests for the v10 paper-only order-book execution simulator."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from elite_trader_v10.execution import (
    BookLevel,
    ExecutionConfig,
    OrderBookSnapshot,
    PaperExecutionSimulator,
    SymbolTradingRules,
)


class PaperExecutionTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)

    def make_book(self, bids=None, asks=None, captured_at=None):
        return OrderBookSnapshot(
            symbol="BTCUSDT",
            bids=tuple(bids or [("99.95", "20")]),
            asks=tuple(asks or [("100.05", "20")]),
            mark_price="100",
            captured_at=captured_at or self.now - timedelta(milliseconds=100),
        )

    def make_rules(
        self, *, step="0.1", min_qty="0.1", max_qty="10",
        min_notional="5", tick="0.05", min_price="0", max_price="0",
    ):
        return SymbolTradingRules(
            symbol="BTCUSDT",
            status="TRADING",
            price_tick_size=Decimal(tick),
            min_price=Decimal(min_price),
            max_price=Decimal(max_price),
            market_min_qty=Decimal(min_qty),
            market_max_qty=Decimal(max_qty),
            market_step_size=Decimal(step),
            min_notional=Decimal(min_notional),
            fetched_at=datetime.now(timezone.utc) - timedelta(milliseconds=100),
        )

    def assert_order_fill_allocation_reconciles(self, fill):
        aggregate_by_price = {}
        for item in fill.fills:
            aggregate_by_price[item.price] = (
                aggregate_by_price.get(item.price, Decimal("0")) + item.quantity
            )
        allocated_by_price = {}
        for order in fill.order_fills:
            for item in order.fills:
                allocated_by_price[item.price] = (
                    allocated_by_price.get(item.price, Decimal("0")) + item.quantity
                )
        self.assertEqual(allocated_by_price, aggregate_by_price)
        self.assertEqual(
            sum((order.filled_qty for order in fill.order_fills), Decimal("0")),
            fill.filled_qty,
        )
        self.assertEqual(
            sum((order.notional_usdt for order in fill.order_fills), Decimal("0")),
            fill.notional_usdt,
        )
        self.assertEqual(
            sum((order.fee_usdt for order in fill.order_fills), Decimal("0")),
            fill.fee_usdt,
        )

    def test_buy_walks_ask_depth_and_calculates_fee_and_slippage(self):
        config = ExecutionConfig(
            taker_fee_rate="0.001",
            max_spread_bps="20",
            max_slippage_bps="50",
            max_book_age_ms=1000,
            assumed_latency_ms=50,
            depth_participation_rate="1",
        )
        book = self.make_book(
            bids=[("99.95", "20")],
            asks=[("100.05", "5"), ("100.10", "10")],
        )
        fill = PaperExecutionSimulator(config).simulate_market_order(
            book=book, side="BUY", quantity="12", now=self.now
        )
        self.assertTrue(fill.accepted)
        self.assertEqual(fill.status, "FILLED")
        self.assertEqual(fill.filled_qty, Decimal("12"))
        self.assertEqual(fill.unfilled_qty, Decimal("0"))
        self.assertEqual(fill.notional_usdt, Decimal("1200.95"))
        self.assertEqual(fill.fee_usdt, Decimal("1.20095"))
        self.assertEqual(len(fill.fills), 2)
        self.assertGreater(fill.slippage_bps, Decimal("0"))

    def test_sell_walks_bid_depth(self):
        config = ExecutionConfig(
            taker_fee_rate="0.001",
            max_spread_bps="20",
            max_slippage_bps="50",
            max_book_age_ms=1000,
            assumed_latency_ms=0,
            depth_participation_rate="1",
        )
        book = self.make_book(
            bids=[("99.95", "5"), ("99.90", "10")],
            asks=[("100.05", "20")],
        )
        fill = PaperExecutionSimulator(config).simulate_market_order(
            book=book, side="SELL", quantity="8", now=self.now
        )
        self.assertTrue(fill.accepted)
        self.assertEqual(fill.status, "FILLED")
        self.assertEqual(fill.notional_usdt, Decimal("799.45"))
        self.assertEqual(fill.fee_usdt, Decimal("0.79945"))
        self.assertEqual(fill.slippage_bps, Decimal("6.875"))

    def test_insufficient_visible_depth_returns_partial_fill(self):
        config = ExecutionConfig(
            max_spread_bps="20",
            max_slippage_bps="50",
            max_book_age_ms=1000,
            assumed_latency_ms=0,
            depth_participation_rate="0.25",
        )
        book = self.make_book(
            bids=[("99.95", "4")],
            asks=[("100.05", "4")],
        )
        fill = PaperExecutionSimulator(config).simulate_market_order(
            book=book, side="BUY", quantity="2", now=self.now
        )
        self.assertTrue(fill.accepted)
        self.assertEqual(fill.status, "PARTIAL")
        self.assertEqual(fill.filled_qty, Decimal("1.00"))
        self.assertEqual(fill.unfilled_qty, Decimal("1.00"))

    def test_depth_participation_is_applied_per_price_level(self):
        config = ExecutionConfig(
            taker_fee_rate="0.0005",
            max_spread_bps="20",
            max_slippage_bps="50",
            max_book_age_ms=1000,
            assumed_latency_ms=0,
            depth_participation_rate="0.25",
        )
        book = self.make_book(
            bids=[("99.95", "4"), ("99.90", "8")],
            asks=[("100.05", "4"), ("100.10", "8")],
        )
        fill = PaperExecutionSimulator(config).simulate_market_order(
            book=book, side="BUY", quantity="3.5", now=self.now
        )
        self.assertTrue(fill.accepted, fill.reason)
        self.assertEqual(fill.status, "PARTIAL")
        self.assertEqual(fill.filled_qty, Decimal("3"))
        self.assertEqual(fill.unfilled_qty, Decimal("0.5"))
        self.assertEqual(
            [(part.price, part.quantity) for part in fill.fills],
            [(Decimal("100.05"), Decimal("1.00")),
             (Decimal("100.10"), Decimal("2.00"))],
        )
        self.assertEqual(fill.notional_usdt, Decimal("300.25"))
        self.assertEqual(fill.fee_usdt, Decimal("0.150125"))

    def test_from_market_data_loads_rules_and_fails_closed_by_default(self):
        class FakeMarketData:
            def get_all_symbol_rules(self):
                return {"BTCUSDT": self.rules}

            def __init__(self, rules):
                self.rules = rules

        rules = self.make_rules()
        simulator = PaperExecutionSimulator.from_market_data(FakeMarketData(rules))
        self.assertTrue(simulator.config.require_symbol_rules)
        self.assertEqual(simulator.symbol_rules["BTCUSDT"], rules)
        self.assertTrue(simulator.symbol_rules_available("BTCUSDT", self.now))

        with self.assertRaisesRegex(ValueError, "requires require_symbol_rules=True"):
            PaperExecutionSimulator.from_market_data(
                FakeMarketData(rules),
                ExecutionConfig(require_symbol_rules=False),
            )

    def test_symbol_rule_refresh_is_atomic_and_replaces_complete_snapshot(self):
        class FakeMarketData:
            def __init__(self, rules):
                self.rules = rules

            def get_all_symbol_rules(self):
                return self.rules

        config = ExecutionConfig(require_symbol_rules=True)
        initial = self.make_rules(step="0.1")
        market_data = FakeMarketData({"BTCUSDT": initial})
        simulator = PaperExecutionSimulator.from_market_data(market_data)
        replacement = self.make_rules(step="0.01")
        market_data.rules = {"BTCUSDT": replacement}
        simulator.refresh_symbol_rules(market_data)
        self.assertEqual(simulator.symbol_rules["BTCUSDT"].market_step_size, Decimal("0.01"))

        market_data.rules = {"ETHUSDT": replacement}
        with self.assertRaisesRegex(ValueError, "invalid symbol entry"):
            simulator.refresh_symbol_rules(market_data)
        self.assertEqual(set(simulator.symbol_rules), {"BTCUSDT"})
        self.assertEqual(simulator.symbol_rules["BTCUSDT"].market_step_size, Decimal("0.01"))

        missing_timestamp = replacement.__class__(
            **{**replacement.__dict__, "fetched_at": None}
        )
        market_data.rules = {"BTCUSDT": missing_timestamp}
        with self.assertRaisesRegex(ValueError, "symbol rules timestamp missing"):
            simulator.refresh_symbol_rules(market_data)
        self.assertEqual(simulator.symbol_rules["BTCUSDT"].market_step_size, Decimal("0.01"))

        invalid_key_rules = replacement.__class__(
            **{**replacement.__dict__, "symbol": "NONE"}
        )
        market_data.rules = {None: invalid_key_rules}
        with self.assertRaisesRegex(ValueError, "invalid symbol entry"):
            simulator.refresh_symbol_rules(market_data)
        self.assertEqual(set(simulator.symbol_rules), {"BTCUSDT"})

        with self.assertRaisesRegex(ValueError, "duplicate symbol-rules key"):
            PaperExecutionSimulator(
                config,
                symbol_rules={"BTCUSDT": replacement, "btcusdt": replacement},
            )

    def test_required_symbol_rules_reject_missing_future_and_stale_timestamps(self):
        config = ExecutionConfig(
            require_symbol_rules=True,
            max_symbol_rules_age_seconds=60,
            max_book_age_ms=1000,
            assumed_latency_ms=0,
        )
        book = self.make_book()
        for rules, reason in (
            (self.make_rules().__class__(
                **{**self.make_rules().__dict__, "fetched_at": None}
            ), "SYMBOL_RULES_TIMESTAMP_MISSING"),
            (self.make_rules().__class__(
                **{**self.make_rules().__dict__, "fetched_at": self.now + timedelta(seconds=1)}
            ), "SYMBOL_RULES_TIMESTAMP_IN_FUTURE"),
            (self.make_rules().__class__(
                **{**self.make_rules().__dict__, "fetched_at": self.now - timedelta(seconds=61)}
            ), "SYMBOL_RULES_STALE"),
        ):
            simulator = PaperExecutionSimulator(config, symbol_rules={"BTCUSDT": rules})
            fill = simulator.simulate_market_order(
                book=book, side="BUY", quantity="1", now=self.now
            )
            self.assertFalse(fill.accepted)
            self.assertEqual(fill.reason, reason)

    def test_required_symbol_rules_fail_closed_when_missing(self):
        config = ExecutionConfig(require_symbol_rules=True)
        fill = PaperExecutionSimulator(config).simulate_market_order(
            book=self.make_book(), side="BUY", quantity="1", now=self.now
        )
        self.assertFalse(fill.accepted)
        self.assertEqual(fill.reason, "SYMBOL_RULES_UNAVAILABLE")
        self.assertIsNone(fill.executable_qty)

    def test_chunk_plans_obey_non_aligned_minimum_and_maximum_filters(self):
        rules = self.make_rules(
            step="0.1", min_qty="0.15", max_qty="0.45", min_notional="12"
        )
        for requested in ("0.1", "0.2", "0.5", "0.95", "1.05"):
            with self.subTest(requested=requested):
                executable, chunks, reason = rules.plan_market_orders(
                    requested, mark_price="100"
                )
                if executable == 0:
                    self.assertEqual(reason, "BELOW_MINIMUM_QUANTITY")
                    self.assertEqual(chunks, ())
                    continue
                self.assertEqual(sum(chunks, Decimal("0")), executable)
                self.assertLessEqual(executable, Decimal(requested))
                for chunk in chunks:
                    self.assertGreaterEqual(chunk, rules.market_min_qty)
                    self.assertLessEqual(chunk, rules.market_max_qty)
                    self.assertEqual(chunk % rules.market_step_size, Decimal("0"))
                    self.assertGreaterEqual(
                        chunk * Decimal("100"), rules.min_notional
                    )

    def test_chunking_splits_oversized_orders_without_reusing_book_depth(self):
        config = ExecutionConfig(
            max_spread_bps="20", max_slippage_bps="50",
            max_book_age_ms=1000, assumed_latency_ms=0,
            depth_participation_rate="0.25",
            require_symbol_rules=True,
            allow_order_chunking=True,
        )
        simulator = PaperExecutionSimulator(
            config,
            symbol_rules={"BTCUSDT": self.make_rules(step="0.1", max_qty="1")},
        )
        book = self.make_book(
            bids=[("99.95", "10")], asks=[("100.05", "10")]
        )
        fill = simulator.simulate_market_order(
            book=book, side="BUY", quantity="2.5", now=self.now
        )
        self.assertTrue(fill.accepted, fill.reason)
        self.assertEqual(fill.status, "FILLED")
        self.assertEqual(fill.executable_qty, Decimal("2.5"))
        self.assertEqual(fill.order_quantities, (
            Decimal("0.9"), Decimal("0.8"), Decimal("0.8")
        ))
        self.assertEqual(sum(fill.order_quantities), fill.executable_qty)
        # The 25% participation cap is consumed once across the entire chunk batch.
        self.assertEqual(fill.filled_qty, Decimal("2.5"))
        self.assertEqual(len(fill.fills), 1)
        self.assertEqual(fill.fills[0].quantity, Decimal("2.5"))
        self.assertEqual(
            [order.filled_qty for order in fill.order_fills],
            [Decimal("0.9"), Decimal("0.8"), Decimal("0.8")],
        )
        self.assertTrue(all(order.status == "FILLED" for order in fill.order_fills))
        self.assertEqual(
            sum((order.fee_usdt for order in fill.order_fills), Decimal("0")),
            fill.fee_usdt,
        )
        self.assert_order_fill_allocation_reconciles(fill)

    def test_chunking_partial_depth_consumes_one_shared_depth_budget(self):
        config = ExecutionConfig(
            max_spread_bps="20", max_slippage_bps="50",
            max_book_age_ms=1000, assumed_latency_ms=0,
            depth_participation_rate="0.25",
            require_symbol_rules=True,
            allow_order_chunking=True,
        )
        simulator = PaperExecutionSimulator(
            config,
            symbol_rules={"BTCUSDT": self.make_rules(step="0.1", max_qty="1")},
        )
        book = self.make_book(
            bids=[("99.95", "4")], asks=[("100.05", "4")]
        )
        fill = simulator.simulate_market_order(
            book=book, side="BUY", quantity="2.5", now=self.now
        )
        self.assertTrue(fill.accepted, fill.reason)
        self.assertEqual(fill.status, "PARTIAL")
        self.assertEqual(fill.executable_qty, Decimal("2.5"))
        self.assertEqual(fill.filled_qty, Decimal("1.0"))
        self.assertEqual(fill.unfilled_qty, Decimal("1.5"))
        self.assertEqual(fill.reason, "INSUFFICIENT_VISIBLE_DEPTH")
        self.assertEqual(sum(fill.order_quantities), Decimal("2.5"))
        self.assertEqual(
            [order.filled_qty for order in fill.order_fills],
            [Decimal("0.9"), Decimal("0.1"), Decimal("0")],
        )
        self.assertEqual(
            [order.status for order in fill.order_fills],
            ["FILLED", "PARTIAL", "UNFILLED"],
        )
        self.assertEqual(
            sum((order.fee_usdt for order in fill.order_fills), Decimal("0")),
            fill.fee_usdt,
        )
        self.assert_order_fill_allocation_reconciles(fill)

    def test_chunking_leaves_unorderable_minimum_residual_explicit(self):
        config = ExecutionConfig(
            max_spread_bps="20", max_slippage_bps="50",
            max_book_age_ms=1000, assumed_latency_ms=0,
            depth_participation_rate="1",
            require_symbol_rules=True,
            allow_order_chunking=True,
        )
        simulator = PaperExecutionSimulator(
            config,
            symbol_rules={
                "BTCUSDT": self.make_rules(
                    step="0.05", min_qty="0.6", max_qty="1", min_notional="5"
                )
            },
        )
        fill = simulator.simulate_market_order(
            book=self.make_book(), side="BUY", quantity="1.05", now=self.now
        )
        self.assertTrue(fill.accepted, fill.reason)
        self.assertEqual(fill.status, "PARTIAL")
        self.assertEqual(fill.executable_qty, Decimal("1.0"))
        self.assertEqual(fill.order_quantities, (Decimal("1.0"),))
        self.assertEqual(fill.filled_qty, Decimal("1.0"))
        self.assertEqual(fill.unfilled_qty, Decimal("0.05"))
        self.assertEqual(fill.reason, "MAXIMUM_ORDER_QTY_PARTIAL")

    def test_market_quantity_step_rounding_is_explicit_in_paper_fill(self):
        config = ExecutionConfig(
            max_spread_bps="20", max_slippage_bps="50",
            max_book_age_ms=1000, assumed_latency_ms=0,
            depth_participation_rate="1", require_symbol_rules=True,
        )
        simulator = PaperExecutionSimulator(
            config, symbol_rules={"BTCUSDT": self.make_rules()}
        )
        fill = simulator.simulate_market_order(
            book=self.make_book(), side="BUY", quantity="1.29", now=self.now
        )
        self.assertTrue(fill.accepted, fill.reason)
        self.assertEqual(fill.status, "PARTIAL")
        self.assertEqual(fill.requested_qty, Decimal("1.29"))
        self.assertEqual(fill.executable_qty, Decimal("1.2"))
        self.assertEqual(fill.filled_qty, Decimal("1.2"))
        self.assertEqual(fill.unfilled_qty, Decimal("0.09"))
        self.assertEqual(fill.reason, "QUANTITY_STEP_ROUNDED")

    def test_market_rules_enforce_minimum_quantity_maximum_and_notional(self):
        config = ExecutionConfig(
            max_spread_bps="20", max_slippage_bps="50",
            max_book_age_ms=1000, assumed_latency_ms=0,
            depth_participation_rate="1", require_symbol_rules=True,
        )
        rules = self.make_rules(min_qty="0.2", max_qty="2", min_notional="50")
        simulator = PaperExecutionSimulator(config, symbol_rules={"BTCUSDT": rules})
        for quantity, reason in (
            ("0.19", "BELOW_MINIMUM_QUANTITY"),
            ("2.19", "ABOVE_MAXIMUM_QUANTITY"),
            ("0.4", "BELOW_MINIMUM_NOTIONAL"),
        ):
            with self.subTest(quantity=quantity):
                fill = simulator.simulate_market_order(
                    book=self.make_book(), side="BUY", quantity=quantity, now=self.now
                )
                self.assertFalse(fill.accepted)
                self.assertEqual(fill.reason, reason)
                self.assertEqual(fill.filled_qty, Decimal("0"))

    def test_market_book_prices_must_obey_exchange_tick_size(self):
        config = ExecutionConfig(
            max_spread_bps="20", max_slippage_bps="50",
            max_book_age_ms=1000, assumed_latency_ms=0,
            require_symbol_rules=True,
        )
        simulator = PaperExecutionSimulator(
            config, symbol_rules={"BTCUSDT": self.make_rules(tick="0.05")}
        )
        invalid_book = self.make_book(
            bids=[("99.95", "20")], asks=[("100.06", "20")]
        )
        fill = simulator.simulate_market_order(
            book=invalid_book, side="BUY", quantity="1", now=self.now
        )
        self.assertFalse(fill.accepted)
        self.assertEqual(fill.reason, "PRICE_TICK_SIZE_VIOLATION")

    def test_depth_participation_is_rounded_down_to_market_step(self):
        config = ExecutionConfig(
            max_spread_bps="20", max_slippage_bps="50",
            max_book_age_ms=1000, assumed_latency_ms=0,
            depth_participation_rate="0.25", require_symbol_rules=True,
        )
        simulator = PaperExecutionSimulator(
            config, symbol_rules={"BTCUSDT": self.make_rules(
                step="0.01", min_qty="0.01", min_notional="1"
            )}
        )
        book = self.make_book(
            bids=[("99.95", "0.08")], asks=[("100.05", "0.08")]
        )
        fill = simulator.simulate_market_order(
            book=book, side="BUY", quantity="0.03", now=self.now
        )
        self.assertTrue(fill.accepted, fill.reason)
        self.assertEqual(fill.status, "PARTIAL")
        self.assertEqual(fill.executable_qty, Decimal("0.03"))
        self.assertEqual(fill.filled_qty, Decimal("0.02"))
        self.assertEqual(fill.unfilled_qty, Decimal("0.01"))
        self.assertEqual(fill.fills[0].quantity, Decimal("0.02"))

    def test_symbol_rule_max_age_rejects_booleans_and_non_finite_values(self):
        for invalid in (True, False, 0, -1, float("nan"), float("inf"), "nan", None):
            with self.subTest(value=invalid), self.assertRaisesRegex(
                ValueError, "max_symbol_rules_age_seconds must be finite and positive"
            ):
                ExecutionConfig(max_symbol_rules_age_seconds=invalid)
        self.assertEqual(
            ExecutionConfig(max_symbol_rules_age_seconds="60").max_symbol_rules_age_seconds,
            60.0,
        )

    def test_simulator_rejects_invalid_config_and_symbol_rules_container_types(self):
        with self.assertRaisesRegex(TypeError, "config must be an ExecutionConfig"):
            PaperExecutionSimulator({})
        with self.assertRaisesRegex(TypeError, "config must be an ExecutionConfig"):
            PaperExecutionSimulator(False)
        with self.assertRaisesRegex(TypeError, "symbol_rules must be a mapping"):
            PaperExecutionSimulator(symbol_rules=[])
        with self.assertRaisesRegex(TypeError, "config must be an ExecutionConfig"):
            PaperExecutionSimulator.from_market_data(object(), {})
        self.assertIsInstance(PaperExecutionSimulator().config, ExecutionConfig)

    def test_naive_timestamps_are_rejected(self):
        naive = datetime(2026, 12, 5, 12, 0)
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            self.make_book(captured_at=naive)
        book = self.make_book()
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            PaperExecutionSimulator().simulate_market_order(
                book=book, side="BUY", quantity="1", now=naive
            )

    def test_fractional_millisecond_over_age_limit_is_rejected(self):
        config = ExecutionConfig(
            max_book_age_ms=1000,
            assumed_latency_ms=0,
        )
        book = self.make_book(
            captured_at=self.now - timedelta(milliseconds=1000, microseconds=100)
        )
        fill = PaperExecutionSimulator(config).simulate_market_order(
            book=book, side="BUY", quantity="1", now=self.now
        )
        self.assertFalse(fill.accepted)
        self.assertEqual(fill.reason, "STALE_ORDER_BOOK")
        self.assertEqual(fill.effective_book_age_ms, 1001)

    def test_stale_book_is_rejected(self):
        config = ExecutionConfig(max_book_age_ms=1000, assumed_latency_ms=0)
        book = self.make_book(captured_at=self.now - timedelta(seconds=2))
        fill = PaperExecutionSimulator(config).simulate_market_order(
            book=book, side="BUY", quantity="1", now=self.now
        )
        self.assertFalse(fill.accepted)
        self.assertEqual(fill.reason, "STALE_ORDER_BOOK")
        self.assertEqual(fill.filled_qty, Decimal("0"))

    def test_wide_spread_is_rejected(self):
        config = ExecutionConfig(max_spread_bps="50", assumed_latency_ms=0)
        book = self.make_book(
            bids=[("99", "10")],
            asks=[("101", "10")],
        )
        fill = PaperExecutionSimulator(config).simulate_market_order(
            book=book, side="BUY", quantity="1", now=self.now
        )
        self.assertFalse(fill.accepted)
        self.assertEqual(fill.reason, "SPREAD_TOO_WIDE")

    def test_excessive_depth_slippage_is_rejected(self):
        config = ExecutionConfig(
            max_spread_bps="20",
            max_slippage_bps="20",
            max_book_age_ms=1000,
            assumed_latency_ms=0,
            depth_participation_rate="1",
        )
        book = self.make_book(
            bids=[("99.95", "20")],
            asks=[("100.05", "1"), ("101", "20")],
        )
        fill = PaperExecutionSimulator(config).simulate_market_order(
            book=book, side="BUY", quantity="10", now=self.now
        )
        self.assertFalse(fill.accepted)
        self.assertEqual(fill.reason, "SLIPPAGE_LIMIT_EXCEEDED")
        self.assertEqual(fill.filled_qty, Decimal("0"))

    def test_future_dated_book_is_rejected(self):
        book = self.make_book(captured_at=self.now + timedelta(seconds=1))
        fill = PaperExecutionSimulator().simulate_market_order(
            book=book, side="BUY", quantity="1", now=self.now
        )
        self.assertFalse(fill.accepted)
        self.assertEqual(fill.reason, "BOOK_TIMESTAMP_IN_FUTURE")

    def test_book_levels_must_be_sorted_and_non_crossed(self):
        with self.assertRaises(ValueError):
            self.make_book(
                bids=[("99", "1"), ("99.5", "1")],
                asks=[("100", "1")],
            )
        with self.assertRaises(ValueError):
            self.make_book(
                bids=[("100", "1")],
                asks=[("99.9", "1")],
            )

    def test_spread_and_slippage_limits_accept_exact_boundaries(self):
        config = ExecutionConfig(
            max_spread_bps="20",
            max_slippage_bps="50",
            max_book_age_ms=1000,
            assumed_latency_ms=0,
            depth_participation_rate="1",
        )
        spread_boundary_book = self.make_book(
            bids=[("99.90", "10")],
            asks=[("100.10", "10")],
        )
        spread_fill = PaperExecutionSimulator(config).simulate_market_order(
            book=spread_boundary_book, side="BUY", quantity="1", now=self.now
        )
        self.assertTrue(spread_fill.accepted, spread_fill.reason)
        self.assertEqual(spread_fill.spread_bps, Decimal("20"))

        slippage_boundary_book = self.make_book(
            bids=[("99.95", "10")],
            asks=[("100.05", "0.1"), ("100.55", "1")],
        )
        slippage_fill = PaperExecutionSimulator(config).simulate_market_order(
            book=slippage_boundary_book, side="BUY", quantity="1", now=self.now
        )
        self.assertTrue(slippage_fill.accepted, slippage_fill.reason)
        self.assertEqual(slippage_fill.slippage_bps, Decimal("50"))

    def test_duplicate_price_levels_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "bid price levels must be unique"):
            self.make_book(
                bids=[("99.95", "1"), ("99.95", "2")],
                asks=[("100.05", "10")],
            )
        with self.assertRaisesRegex(ValueError, "ask price levels must be unique"):
            self.make_book(
                bids=[("99.95", "10")],
                asks=[("100.05", "1"), ("100.05", "2")],
            )

    def test_raw_order_book_rejects_malformed_depth_shapes(self):
        malformed_payloads = (
            {"bids": "99.95", "asks": [["100.05", "1"]]},
            {"bids": [["99.95"]], "asks": [["100.05", "1"]]},
            {"bids": [["99.95", "1", "extra"]], "asks": [["100.05", "1"]]},
            {"bids": [], "asks": [["100.05", "1"]]},
            {"bids": [["99.95", "1"]], "asks": None},
        )
        for payload in malformed_payloads:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                OrderBookSnapshot.from_raw(
                    "BTCUSDT", payload, mark_price="100", captured_at=self.now
                )

    def test_raw_exchange_book_can_be_normalized(self):
        book = OrderBookSnapshot.from_raw(
            "BTCUSDT",
            {"bids": [["99.95", "10"]], "asks": [["100.05", "12"]]},
            mark_price="100",
            captured_at=self.now,
        )
        self.assertEqual(book.symbol, "BTCUSDT")
        self.assertEqual(book.bids[0], BookLevel(Decimal("99.95"), Decimal("10")))
        self.assertEqual(book.asks[0].quantity, Decimal("12"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
