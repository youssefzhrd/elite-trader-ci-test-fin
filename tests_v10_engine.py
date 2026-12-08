"""End-to-end tests for the v10 paper engine integration boundary."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from elite_trader_v10.accounting import AccountingLedger, LedgerIntegrityError, LedgerValidationError
from elite_trader_v10.execution import (
    ExecutionConfig, OrderBookSnapshot, PaperExecutionSimulator, SymbolTradingRules,
)
from elite_trader_v10.market_data import BinanceUsdMMarketData, MarketDataHealth
from elite_trader_v10.paper_engine import (
    PaperTradingEngine, calculate_funding_cash_flow,
)
from elite_trader_v10.risk import RiskConfig, RiskGovernor


class PaperTradingEngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = os.path.join(self.temp.name, "paper-engine.sqlite3")
        self.now = datetime.now(timezone.utc)
        self.execution = PaperExecutionSimulator(
            ExecutionConfig(
                taker_fee_rate="0.0005",
                max_spread_bps="20",
                max_slippage_bps="50",
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                depth_participation_rate="1",
            )
        )

    def make_ledger(self, balance="100"):
        ledger = AccountingLedger(self.path, "paper-engine-account", balance)
        self.addCleanup(ledger.close)
        return ledger

    def make_book(
        self,
        symbol="BTCUSDT",
        bids=None,
        asks=None,
        mark="100",
        captured_at=None,
    ):
        return OrderBookSnapshot(
            symbol=symbol,
            bids=tuple(bids or [("99.95", "20")]),
            asks=tuple(asks or [("100.05", "20")]),
            mark_price=mark,
            captured_at=captured_at or self.now - timedelta(milliseconds=100),
        )

    def rewrite_event_payload_and_rebuild_chain(self, ledger, event_id, mutate):
        with ledger._lock:
            rows = ledger._conn.execute(
                "SELECT event_id, event_type, occurred_at, payload_json "
                "FROM ledger_events ORDER BY sequence"
            ).fetchall()
            events = []
            for row in rows:
                payload = dict(json.loads(row["payload_json"]))
                if row["event_id"] == event_id:
                    payload = mutate(payload)
                events.append((row["event_id"], row["event_type"], payload, row["occurred_at"]))
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_delete")
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_update")
            ledger._conn.execute("BEGIN IMMEDIATE")
            ledger._conn.execute("DELETE FROM ledger_events")
            for current_id, event_type, payload, occurred_at in events:
                ledger._insert_event_locked(current_id, event_type, payload, occurred_at)
            ledger._conn.execute("COMMIT")

    def open_risk_evidence_position(self, ledger, event_id="risk-evidence-entry"):
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        result = engine.open_position(
            event_id=event_id, position_id=f"{event_id}-position",
            book=self.make_book(), side="LONG", stop_price="98",
            market_data_fresh=True, requested_notional="50", at=self.now,
        )
        self.assertTrue(result.accepted, result.reason)
        return result
    def test_funding_history_staging_handles_overlapping_windows_without_booking(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        base_ms = int(self.now.timestamp() * 1000)
        observations = [
            {
                "event_id": f"BTCUSDT:{base_ms - 1000}",
                "symbol": "BTCUSDT",
                "funding_time_ms": base_ms - 1000,
                "funding_rate": Decimal("0.0001"),
                "funding_mark_price": Decimal("100"),
                "rate_type": "Regular",
            },
            {
                "event_id": f"BTCUSDT:{base_ms}",
                "symbol": "BTCUSDT",
                "funding_time_ms": base_ms,
                "funding_rate": Decimal("-0.0002"),
                "funding_mark_price": Decimal("101"),
                "rate_type": "Special",
            },
        ]

        class FundingHistorySource:
            def get_funding_history(self, symbol, **kwargs):
                self.last_request = (symbol, kwargs)
                return list(observations)

        source = FundingHistorySource()
        before = ledger.snapshot()
        first = engine.stage_funding_history(
            market_data=source, symbol="btcusdt",
            start_time_ms=base_ms - 1000, end_time_ms=base_ms, limit=10,
        )
        second = engine.stage_funding_history(
            market_data=source, symbol="BTCUSDT",
            start_time_ms=base_ms - 1000, end_time_ms=base_ms, limit=10,
        )
        self.assertEqual(first["staged_count"], 2)
        self.assertEqual(first["duplicate_count"], 0)
        self.assertEqual(second["staged_count"], 0)
        self.assertEqual(second["duplicate_count"], 2)
        self.assertFalse(first["accounting_changed"])
        after = ledger.snapshot()
        for field in ("cash", "realized_net_pnl", "total_pnl", "equity", "total_fees"):
            self.assertEqual(after[field], before[field])
        self.assertFalse(any(
            event["event_type"] == "FUNDING_APPLIED" for event in ledger.events()
        ))
        self.assertTrue(ledger.verify_integrity())

    def test_funding_history_staging_empty_window_is_noop(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)

        class EmptyFundingSource:
            def get_funding_history(self, symbol, **kwargs):
                return []

        result = engine.stage_funding_history(
            market_data=EmptyFundingSource(), symbol="BTCUSDT"
        )
        self.assertEqual(result["observed_count"], 0)
        self.assertEqual(result["staged_count"], 0)
        self.assertEqual(result["duplicate_count"], 0)
        self.assertFalse(result["accounting_changed"])
        self.assertTrue(ledger.verify_integrity())

    def test_funding_cash_flow_uses_signed_quantity_and_event_mark(self):
        self.assertEqual(
            calculate_funding_cash_flow(
                signed_position_qty="1.5", mark_price="100", funding_rate="0.001"
            ),
            Decimal("-0.1500"),
        )
        self.assertEqual(
            calculate_funding_cash_flow(
                signed_position_qty="-2", mark_price="100", funding_rate="0.001"
            ),
            Decimal("0.200"),
        )
        self.assertEqual(
            calculate_funding_cash_flow(
                signed_position_qty="2", mark_price="100", funding_rate="-0.001"
            ),
            Decimal("0.200"),
        )
        self.assertEqual(
            calculate_funding_cash_flow(
                signed_position_qty="-2", mark_price="100", funding_rate="-0.001"
            ),
            Decimal("-0.200"),
        )

    def test_funding_cash_flow_rejects_zero_quantity_and_invalid_mark(self):
        with self.assertRaisesRegex(ValueError, "must be non-zero"):
            calculate_funding_cash_flow(
                signed_position_qty="0", mark_price="100", funding_rate="0.001"
            )
        with self.assertRaisesRegex(ValueError, "must be positive"):
            calculate_funding_cash_flow(
                signed_position_qty="1", mark_price="0", funding_rate="0.001"
            )
        with self.assertRaisesRegex(ValueError, "must be finite"):
            calculate_funding_cash_flow(
                signed_position_qty="1", mark_price="100", funding_rate="NaN"
            )

    def test_close_marks_incompatible_market_filters_as_operator_action(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="incompatible-close-open",
            position_id="incompatible-close-position",
            symbol="BTCUSDT", side="LONG", qty="3",
            entry_price="100", entry_fee="0", stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        rules = SymbolTradingRules(
            symbol="BTCUSDT", status="TRADING",
            price_tick_size=Decimal("0.05"),
            min_price=Decimal("0"), max_price=Decimal("0"),
            market_min_qty=Decimal("0.1"), market_max_qty=Decimal("1"),
            market_step_size=Decimal("0.1"), min_notional=Decimal("200"),
            fetched_at=self.now - timedelta(milliseconds=100),
        )
        execution = PaperExecutionSimulator(
            ExecutionConfig(
                max_spread_bps="20", max_slippage_bps="50",
                max_book_age_ms=1000, assumed_latency_ms=0,
                require_symbol_rules=True, allow_order_chunking=True,
            ),
            symbol_rules={"BTCUSDT": rules},
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), execution)
        result = engine.close_position(
            event_id="incompatible-close-attempt",
            position_id="incompatible-close-position",
            book=self.make_book(), at=self.now,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "MARKET_FILTERS_INCOMPATIBLE")
        self.assertTrue(result.operator_action_required)
        health = engine.execution_health({"BTCUSDT": "100"}, now=self.now)
        self.assertTrue(health["positions"][0]["operator_action_required"])
        self.assertEqual(ledger.snapshot({"BTCUSDT": "100"})["open_position_count"], 1)

    def test_chunked_protective_close_leaves_dust_and_flags_it_after_restart(self):
        class PublicExchangeInfoClient:
            step = "0.05"
            min_qty = "0.05"

            def futures_exchange_info(self):
                return {
                    "serverTime": int(datetime.now(timezone.utc).timestamp() * 1000),
                    "symbols": [{
                        "symbol": "BTCUSDT",
                        "status": "TRADING",
                        "filters": [
                            {"filterType": "PRICE_FILTER", "minPrice": "0",
                             "maxPrice": "0", "tickSize": "0.05"},
                            {"filterType": "MARKET_LOT_SIZE", "minQty": self.min_qty,
                             "maxQty": "1", "stepSize": self.step},
                            {"filterType": "MIN_NOTIONAL", "notional": "5"},
                        ],
                    }]
                }

        client = PublicExchangeInfoClient()
        adapter = BinanceUsdMMarketData(client, MarketDataHealth())
        execution = PaperExecutionSimulator.from_market_data(
            adapter,
            ExecutionConfig(
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                depth_participation_rate="1",
                require_symbol_rules=True,
                allow_order_chunking=True,
                max_symbol_rules_age_seconds=60,
            ),
        )
        ledger = self.make_ledger("1000")
        risk_config = RiskConfig(initial_balance="1000")
        engine = PaperTradingEngine(ledger, RiskGovernor(risk_config), execution)
        entry_at = datetime.now(timezone.utc)
        opened = engine.open_position(
            event_id="chunk-dust-stop-entry",
            position_id="chunk-dust-stop-position",
            book=self.make_book(
                bids=[("99.95", "10")], asks=[("100.05", "10")],
                captured_at=entry_at - timedelta(milliseconds=100),
            ),
            side="LONG",
            stop_price="98.00",
            market_data_fresh=True,
            mark_prices={"BTCUSDT": "100"},
            requested_notional="110",
            at=entry_at,
        )
        self.assertTrue(opened.accepted, opened.reason)
        self.assertEqual(opened.fill.filled_qty, Decimal("1.05"))
        self.assertEqual(len(opened.fill.order_quantities), 2)

        # The exchange raises the market minimum while the position is open.
        client.min_qty = "0.6"
        execution.refresh_symbol_rules(adapter)
        trigger_at = datetime.now(timezone.utc)
        triggered = engine.process_protective_stops(
            mark_prices={"BTCUSDT": "97.5"},
            books_by_symbol={
                "BTCUSDT": self.make_book(
                    bids=[("97.45", "10")], asks=[("97.55", "10")],
                    mark="97.5",
                    captured_at=trigger_at - timedelta(milliseconds=100),
                )
            },
            market_data_fresh=True,
            at=trigger_at,
        )
        self.assertEqual(len(triggered), 1)
        self.assertTrue(triggered[0].accepted, triggered[0].reason)
        self.assertEqual(triggered[0].fill.reason, "MAXIMUM_ORDER_QTY_PARTIAL")
        self.assertEqual(triggered[0].fill.filled_qty, Decimal("1.00"))
        close_events = [
            event for event in ledger.events()
            if event["event_type"] == "POSITION_PARTIALLY_CLOSED"
            and event["payload"].get("position_id") == "chunk-dust-stop-position"
        ]
        self.assertEqual(len(close_events), 1)
        self.assertEqual(close_events[0]["payload"]["execution_chunks"], ["1.00"])
        self.assertEqual(close_events[0]["payload"]["unfilled_qty"], "0.05")

        # Reopen the ledger and recompute diagnostics from persisted position + current filters.
        reopened = AccountingLedger(self.path, "paper-engine-account", "1000")
        self.addCleanup(reopened.close)
        reopened_engine = PaperTradingEngine(
            reopened, RiskGovernor(risk_config), execution
        )
        diagnostic = reopened_engine.execution_health(
            {"BTCUSDT": "99.5"}, now=datetime.now(timezone.utc)
        )["positions"][0]
        self.assertEqual(diagnostic["remaining_qty"], "0.05")
        self.assertEqual(diagnostic["close_block_reason"], "BELOW_MINIMUM_QUANTITY")
        self.assertTrue(diagnostic["operator_action_required"])
        self.assertEqual(diagnostic["stop_reason"], "PROTECTIVE_STOP_TRIGGERED")

        rebound_at = datetime.now(timezone.utc)
        blocked = reopened_engine.process_protective_stops(
            mark_prices={"BTCUSDT": "99.5"},
            books_by_symbol={
                "BTCUSDT": self.make_book(
                    bids=[("99.45", "10")], asks=[("99.55", "10")],
                    mark="99.5",
                    captured_at=rebound_at - timedelta(milliseconds=100),
                )
            },
            market_data_fresh=True,
            at=rebound_at,
        )
        self.assertEqual(len(blocked), 1)
        self.assertFalse(blocked[0].accepted)
        self.assertEqual(blocked[0].reason, "BELOW_MINIMUM_QUANTITY")
        self.assertTrue(blocked[0].operator_action_required)
        self.assertEqual(
            reopened.snapshot({"BTCUSDT": "99.5"})["open_positions"][0]["stop_reason"],
            "PROTECTIVE_STOP_TRIGGERED",
        )
        self.assertTrue(reopened.verify_integrity())

    def test_partial_depth_across_chunked_entry_and_exit_reconciles_order_fills(self):
        rules = SymbolTradingRules(
            symbol="BTCUSDT", status="TRADING",
            price_tick_size=Decimal("0.05"),
            min_price=Decimal("0"), max_price=Decimal("0"),
            market_min_qty=Decimal("0.1"), market_max_qty=Decimal("1"),
            market_step_size=Decimal("0.1"), min_notional=Decimal("5"),
            fetched_at=self.now - timedelta(milliseconds=100),
        )
        execution = PaperExecutionSimulator(
            ExecutionConfig(
                max_spread_bps="20",
                max_slippage_bps="50",
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                depth_participation_rate="0.25",
                require_symbol_rules=True,
                allow_order_chunking=True,
            ),
            symbol_rules={"BTCUSDT": rules},
        )
        ledger = self.make_ledger("1000")
        risk_config = RiskConfig(
            initial_balance="1000",
            risk_per_trade_pct="0.01",
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(risk_config), execution)
        opened = engine.open_position(
            event_id="multi-chunk-partial-entry",
            position_id="multi-chunk-partial-position",
            book=self.make_book(
                bids=[("99.95", "10")],
                asks=[("100.05", "10")],
                captured_at=self.now - timedelta(milliseconds=100),
            ),
            side="LONG",
            stop_price="98.00",
            market_data_fresh=True,
            mark_prices={"BTCUSDT": "100"},
            requested_notional="250",
            at=self.now,
        )
        self.assertTrue(opened.accepted, opened.reason)
        self.assertEqual(opened.fill.executable_qty, Decimal("2.4"))
        self.assertEqual(opened.fill.filled_qty, Decimal("2.4"))
        self.assertEqual(
            [order.requested_qty for order in opened.fill.order_fills],
            [Decimal("0.8"), Decimal("0.8"), Decimal("0.8")],
        )
        entry_payload = ledger.get_event("multi-chunk-partial-entry")["payload"]
        self.assertEqual(
            [order["status"] for order in entry_payload["execution_order_fills"]],
            ["FILLED", "FILLED", "FILLED"],
        )
        self.assertEqual(
            sum(
                Decimal(order["fee_usdt"])
                for order in entry_payload["execution_order_fills"]
            ),
            opened.fill.fee_usdt,
        )

        close_at = self.now + timedelta(seconds=1)
        close_book = self.make_book(
            bids=[("99.95", "4")],
            asks=[("100.05", "10")],
            captured_at=close_at - timedelta(milliseconds=100),
        )
        close_args = dict(
            event_id="multi-chunk-partial-exit",
            position_id="multi-chunk-partial-position",
            book=close_book,
            mark_prices={"BTCUSDT": "100"},
            at=close_at,
        )
        closed = engine.close_position(**close_args)
        self.assertTrue(closed.accepted, closed.reason)
        self.assertEqual(closed.fill.executable_qty, Decimal("2.4"))
        self.assertEqual(closed.fill.filled_qty, Decimal("1.0"))
        self.assertEqual(
            [order.filled_qty for order in closed.fill.order_fills],
            [Decimal("0.8"), Decimal("0.2"), Decimal("0")],
        )
        self.assertEqual(
            [order.status for order in closed.fill.order_fills],
            ["FILLED", "PARTIAL", "UNFILLED"],
        )
        close_payload = ledger.get_event("multi-chunk-partial-exit")["payload"]
        self.assertEqual(
            [order["status"] for order in close_payload["execution_order_fills"]],
            ["FILLED", "PARTIAL", "UNFILLED"],
        )
        self.assertEqual(
            sum(
                Decimal(order["filled_qty"])
                for order in close_payload["execution_order_fills"]
            ),
            closed.fill.filled_qty,
        )
        self.assertEqual(
            sum(
                Decimal(order["fee_usdt"])
                for order in close_payload["execution_order_fills"]
            ),
            closed.fill.fee_usdt,
        )

        snapshot = ledger.snapshot({"BTCUSDT": "100"})
        self.assertEqual(snapshot["open_position_count"], 1)
        self.assertEqual(
            snapshot["open_positions"][0]["remaining_qty"], "1.4"
        )
        self.assertEqual(
            Decimal(snapshot["total_pnl"]),
            Decimal(snapshot["realized_net_pnl"])
            + Decimal(snapshot["unrealized_net_pnl"]),
        )
        self.assertEqual(
            Decimal(snapshot["equity"]),
            Decimal(snapshot["initial_balance"]) + Decimal(snapshot["total_pnl"]),
        )
        self.assertTrue(ledger.verify_integrity())

        entry_order_fills_before_restart = ledger.get_event(
            "multi-chunk-partial-entry"
        )["payload"]["execution_order_fills"]
        close_order_fills_before_restart = ledger.get_event(
            "multi-chunk-partial-exit"
        )["payload"]["execution_order_fills"]
        recovered = AccountingLedger(self.path, "paper-engine-account")
        self.addCleanup(recovered.close)
        recovered_engine = PaperTradingEngine(
            recovered, RiskGovernor(risk_config), execution
        )
        self.assertEqual(
            recovered.get_event("multi-chunk-partial-entry")["payload"]["execution_order_fills"],
            entry_order_fills_before_restart,
        )
        self.assertEqual(
            recovered.get_event("multi-chunk-partial-exit")["payload"]["execution_order_fills"],
            close_order_fills_before_restart,
        )

        close_retry = recovered_engine.close_position(**close_args)
        self.assertTrue(close_retry.accepted, close_retry.reason)
        self.assertEqual(close_retry.reason, "ALREADY_RECORDED")
        recovered_snapshot = recovered.snapshot({"BTCUSDT": "100"})
        self.assertEqual(
            recovered_snapshot["open_positions"][0]["remaining_qty"], "1.4"
        )
        for field in (
            "cash", "realized_net_pnl", "unrealized_net_pnl",
            "total_fees", "equity", "total_pnl",
        ):
            self.assertEqual(recovered_snapshot[field], snapshot[field])
        self.assertTrue(recovered.verify_integrity())

        final_close_at = close_at + timedelta(seconds=1)
        final_close = recovered_engine.close_position(
            event_id="multi-chunk-final-residual-exit",
            position_id="multi-chunk-partial-position",
            book=self.make_book(
                bids=[("99.95", "10")],
                asks=[("100.05", "10")],
                captured_at=final_close_at - timedelta(milliseconds=100),
            ),
            mark_prices={"BTCUSDT": "100"},
            at=final_close_at,
        )
        self.assertTrue(final_close.accepted, final_close.reason)
        self.assertEqual(final_close.fill.filled_qty, Decimal("1.4"))
        self.assertEqual(
            [order.status for order in final_close.fill.order_fills],
            ["FILLED", "FILLED"],
        )
        final_payload = recovered.get_event(
            "multi-chunk-final-residual-exit"
        )["payload"]
        self.assertEqual(
            [order["status"] for order in final_payload["execution_order_fills"]],
            ["FILLED", "FILLED"],
        )
        self.assertEqual(
            sum(
                Decimal(order["filled_qty"])
                for order in final_payload["execution_order_fills"]
            ),
            Decimal("1.4"),
        )
        final_snapshot = recovered.snapshot({"BTCUSDT": "100"})
        self.assertEqual(final_snapshot["open_position_count"], 0)
        self.assertEqual(final_snapshot["open_positions"], [])
        self.assertEqual(
            Decimal(final_snapshot["total_pnl"]),
            Decimal(final_snapshot["realized_net_pnl"])
            + Decimal(final_snapshot["unrealized_net_pnl"]),
        )
        self.assertEqual(
            Decimal(final_snapshot["equity"]),
            Decimal(final_snapshot["initial_balance"])
            + Decimal(final_snapshot["total_pnl"]),
        )
        self.assertTrue(recovered.verify_integrity())

    def test_same_aggregate_fill_with_different_per_order_allocation_conflicts(self):
        rules = SymbolTradingRules(
            symbol="BTCUSDT", status="TRADING",
            price_tick_size=Decimal("0.05"),
            min_price=Decimal("0"), max_price=Decimal("0"),
            market_min_qty=Decimal("0.1"), market_max_qty=Decimal("1"),
            market_step_size=Decimal("0.1"), min_notional=Decimal("5"),
            fetched_at=self.now - timedelta(milliseconds=100),
        )
        execution = PaperExecutionSimulator(
            ExecutionConfig(
                max_spread_bps="20",
                max_slippage_bps="50",
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                depth_participation_rate="1",
                require_symbol_rules=True,
                allow_order_chunking=True,
            ),
            symbol_rules={"BTCUSDT": rules},
        )
        ledger = self.make_ledger("1000")
        engine = PaperTradingEngine(
            ledger, RiskGovernor(RiskConfig(initial_balance="1000")), execution
        )
        original_book = self.make_book(
            bids=[("99.95", "10")],
            asks=[("100.05", "0.7"), ("100.15", "0.7")],
            captured_at=self.now - timedelta(milliseconds=100),
        )
        entry_args = dict(
            event_id="per-order-allocation-retry",
            position_id="per-order-allocation-position",
            book=original_book,
            side="LONG",
            stop_price="98.00",
            market_data_fresh=True,
            mark_prices={"BTCUSDT": "100"},
            requested_notional="150",
            at=self.now,
        )
        opened = engine.open_position(**entry_args)
        self.assertTrue(opened.accepted, opened.reason)
        self.assertEqual(opened.fill.average_price, Decimal("100.1"))
        self.assertEqual(
            [order.average_price for order in opened.fill.order_fills],
            [Decimal("100.05"), Decimal("100.15")],
        )
        event_count = len(ledger.events())

        retry_book = self.make_book(
            bids=[("100.0", "10")],
            asks=[("100.1", "1.4")],
            captured_at=self.now - timedelta(milliseconds=100),
        )
        retry = engine.open_position(**{**entry_args, "book": retry_book})
        self.assertFalse(retry.accepted)
        self.assertEqual(retry.reason, "EVENT_ID_CONFLICT")
        self.assertEqual(len(ledger.events()), event_count)
        self.assertEqual(ledger.snapshot({"BTCUSDT": "100"})["open_position_count"], 1)
        self.assertTrue(ledger.verify_integrity())

    def test_filter_change_between_close_and_retry_conflicts_on_chunk_plan(self):
        initial_rules = SymbolTradingRules(
            symbol="BTCUSDT", status="TRADING",
            price_tick_size=Decimal("0.05"),
            min_price=Decimal("0"), max_price=Decimal("0"),
            market_min_qty=Decimal("0.1"), market_max_qty=Decimal("1"),
            market_step_size=Decimal("0.1"), min_notional=Decimal("5"),
            fetched_at=self.now - timedelta(milliseconds=100),
        )
        execution = PaperExecutionSimulator(
            ExecutionConfig(
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                depth_participation_rate="1",
                require_symbol_rules=True,
                allow_order_chunking=True,
                max_symbol_rules_age_seconds=86400,
            ),
            symbol_rules={"BTCUSDT": initial_rules},
        )
        ledger = self.make_ledger("1000")
        risk_config = RiskConfig(initial_balance="1000")
        engine = PaperTradingEngine(ledger, RiskGovernor(risk_config), execution)
        entry = engine.open_position(
            event_id="close-filter-retry-entry",
            position_id="close-filter-retry-position",
            book=self.make_book(
                bids=[("99.95", "10")], asks=[("100.05", "10")],
                captured_at=self.now - timedelta(milliseconds=100),
            ),
            side="LONG",
            stop_price="98.00",
            market_data_fresh=True,
            mark_prices={"BTCUSDT": "100"},
            requested_notional="150",
            at=self.now,
        )
        self.assertTrue(entry.accepted, entry.reason)
        self.assertEqual(entry.fill.filled_qty, Decimal("1.4"))

        close_at = self.now + timedelta(seconds=1)
        close_args = dict(
            event_id="close-filter-retry-exit",
            position_id="close-filter-retry-position",
            book=self.make_book(
                bids=[("99.95", "10")], asks=[("100.05", "10")],
                captured_at=close_at - timedelta(milliseconds=100),
            ),
            mark_prices={"BTCUSDT": "100"},
            at=close_at,
        )
        closed = engine.close_position(**close_args)
        self.assertTrue(closed.accepted, closed.reason)
        original_chunks = closed.fill.order_quantities
        self.assertEqual(original_chunks, (Decimal("0.7"), Decimal("0.7")))
        event_count = len(ledger.events())

        changed_rules = SymbolTradingRules(
            symbol="BTCUSDT", status="TRADING",
            price_tick_size=Decimal("0.05"),
            min_price=Decimal("0"), max_price=Decimal("0"),
            market_min_qty=Decimal("0.1"), market_max_qty=Decimal("0.6"),
            market_step_size=Decimal("0.1"), min_notional=Decimal("5"),
            fetched_at=self.now - timedelta(milliseconds=50),
        )
        class RefreshedRules:
            def get_all_symbol_rules(self):
                return {"BTCUSDT": changed_rules}

        execution.refresh_symbol_rules(RefreshedRules())
        retry = engine.close_position(**close_args)
        self.assertFalse(retry.accepted)
        self.assertEqual(retry.reason, "EVENT_ID_CONFLICT")
        self.assertEqual(len(ledger.events()), event_count)
        self.assertEqual(ledger.snapshot({"BTCUSDT": "100"})["open_position_count"], 0)
        self.assertEqual(
            tuple(
                Decimal(value)
                for value in ledger.get_event("close-filter-retry-exit")["payload"]["execution_chunks"]
            ),
            original_chunks,
        )
        self.assertTrue(ledger.verify_integrity())

    def test_filter_change_between_entry_and_retry_conflicts_on_chunk_plan(self):
        initial_rules = SymbolTradingRules(
            symbol="BTCUSDT", status="TRADING",
            price_tick_size=Decimal("0.05"),
            min_price=Decimal("0"), max_price=Decimal("0"),
            market_min_qty=Decimal("0.1"), market_max_qty=Decimal("1"),
            market_step_size=Decimal("0.1"), min_notional=Decimal("5"),
            fetched_at=self.now - timedelta(milliseconds=100),
        )
        execution = PaperExecutionSimulator(
            ExecutionConfig(
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                depth_participation_rate="1",
                require_symbol_rules=True,
                allow_order_chunking=True,
                max_symbol_rules_age_seconds=86400,
            ),
            symbol_rules={"BTCUSDT": initial_rules},
        )
        ledger = self.make_ledger("1000")
        risk_config = RiskConfig(initial_balance="1000")
        engine = PaperTradingEngine(ledger, RiskGovernor(risk_config), execution)
        entry_args = dict(
            event_id="filter-change-entry-retry",
            position_id="filter-change-entry-position",
            book=self.make_book(
                bids=[("99.95", "10")],
                asks=[("100.05", "10")],
                captured_at=self.now - timedelta(milliseconds=100),
            ),
            side="LONG",
            stop_price="98.00",
            market_data_fresh=True,
            mark_prices={"BTCUSDT": "100"},
            requested_notional="150",
            at=self.now,
        )
        opened = engine.open_position(**entry_args)
        self.assertTrue(opened.accepted, opened.reason)
        original_chunks = opened.fill.order_quantities
        self.assertEqual(original_chunks, (Decimal("0.7"), Decimal("0.7")))
        event_count = len(ledger.events())

        changed_rules = SymbolTradingRules(
            symbol="BTCUSDT", status="TRADING",
            price_tick_size=Decimal("0.05"),
            min_price=Decimal("0"), max_price=Decimal("0"),
            market_min_qty=Decimal("0.1"), market_max_qty=Decimal("0.6"),
            market_step_size=Decimal("0.1"), min_notional=Decimal("5"),
            fetched_at=self.now - timedelta(milliseconds=50),
        )
        class RefreshedRules:
            def get_all_symbol_rules(self):
                return {"BTCUSDT": changed_rules}

        execution.refresh_symbol_rules(RefreshedRules())
        retry = engine.open_position(**entry_args)
        self.assertFalse(retry.accepted)
        self.assertEqual(retry.reason, "EVENT_ID_CONFLICT")
        self.assertEqual(len(ledger.events()), event_count)
        self.assertEqual(ledger.snapshot({"BTCUSDT": "100"})["open_position_count"], 1)
        self.assertEqual(
            tuple(Decimal(value) for value in ledger.get_event("filter-change-entry-retry")["payload"]["execution_chunks"]),
            original_chunks,
        )
        self.assertTrue(ledger.verify_integrity())

    def test_chunked_entry_and_close_plans_survive_idempotent_retries(self):
        rules = SymbolTradingRules(
            symbol="BTCUSDT", status="TRADING",
            price_tick_size=Decimal("0.05"),
            min_price=Decimal("0"), max_price=Decimal("0"),
            market_min_qty=Decimal("0.1"), market_max_qty=Decimal("1"),
            market_step_size=Decimal("0.1"), min_notional=Decimal("5"),
            fetched_at=self.now - timedelta(milliseconds=100),
        )
        execution = PaperExecutionSimulator(
            ExecutionConfig(
                max_spread_bps="20",
                max_slippage_bps="50",
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                depth_participation_rate="1",
                require_symbol_rules=True,
                allow_order_chunking=True,
            ),
            symbol_rules={"BTCUSDT": rules},
        )
        ledger = self.make_ledger("1000")
        engine = PaperTradingEngine(
            ledger, RiskGovernor(RiskConfig(initial_balance="1000")), execution
        )
        entry_at = self.now
        entry_book = self.make_book(
            bids=[("99.95", "10")],
            asks=[("100.05", "10")],
            captured_at=entry_at - timedelta(milliseconds=100),
        )
        entry_args = dict(
            event_id="chunked-entry-event",
            position_id="chunked-entry-position",
            book=entry_book,
            side="LONG",
            stop_price="98.00",
            market_data_fresh=True,
            mark_prices={"BTCUSDT": "100"},
            requested_notional="150",
            at=entry_at,
        )
        opened = engine.open_position(**entry_args)
        self.assertTrue(opened.accepted, opened.reason)
        self.assertGreater(len(opened.fill.order_quantities), 1)
        entry_payload = ledger.get_event("chunked-entry-event")["payload"]
        self.assertEqual(
            entry_payload["execution_chunks"],
            [str(value) for value in opened.fill.order_quantities],
        )
        self.assertEqual(len(entry_payload["execution_order_fills"]), 2)
        self.assertEqual(
            sum(
                Decimal(order["filled_qty"])
                for order in entry_payload["execution_order_fills"]
            ),
            opened.fill.filled_qty,
        )
        self.assertEqual(
            sum(
                Decimal(order["fee_usdt"])
                for order in entry_payload["execution_order_fills"]
            ),
            opened.fill.fee_usdt,
        )
        self.assertEqual(entry_payload["qty"], str(opened.fill.filled_qty))
        self.assertEqual(entry_payload["entry_price"], str(opened.fill.average_price))
        self.assertEqual(entry_payload["entry_fee"], str(opened.fill.fee_usdt))
        self.assertEqual(Decimal(entry_payload["executable_qty"]), opened.fill.executable_qty)
        self.assertEqual(
            tuple(Decimal(value) for value in entry_payload["execution_chunks"]),
            opened.fill.order_quantities,
        )
        self.assertEqual(entry_payload["requested_notional"], "150")
        self.assertEqual(entry_payload["stop_price"], "98.00")
        recorded_entry = ledger.get_event("chunked-entry-event")
        self.assertEqual(recorded_entry["event_type"], "POSITION_OPENED")
        self.assertEqual(entry_payload["position_id"], "chunked-entry-position")
        self.assertEqual(entry_payload["symbol"], "BTCUSDT")
        self.assertEqual(entry_payload["side"], "LONG")
        self.assertEqual(
            recorded_entry["occurred_at"],
            entry_at.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z"),
        )
        replay_fill = execution.simulate_market_order(
            book=entry_book,
            side="BUY",
            quantity=opened.fill.executable_qty,
            now=entry_at,
        )
        self.assertTrue(replay_fill.accepted, replay_fill.reason)
        self.assertEqual(replay_fill.order_quantities, opened.fill.order_quantities)
        self.assertEqual(replay_fill.filled_qty, opened.fill.filled_qty)
        self.assertEqual(replay_fill.average_price, opened.fill.average_price)
        self.assertEqual(replay_fill.fee_usdt, opened.fill.fee_usdt)
        retry_open = engine.open_position(**entry_args)
        self.assertTrue(retry_open.accepted)
        self.assertEqual(retry_open.reason, "ALREADY_RECORDED")

        close_at = self.now + timedelta(seconds=1)
        close_book = self.make_book(
            bids=[("99.95", "10")],
            asks=[("100.05", "10")],
            captured_at=close_at - timedelta(milliseconds=100),
        )
        close_args = dict(
            event_id="chunked-close-event",
            position_id="chunked-entry-position",
            book=close_book,
            mark_prices={"BTCUSDT": "100"},
            at=close_at,
        )
        closed = engine.close_position(**close_args)
        self.assertTrue(closed.accepted, closed.reason)
        self.assertGreater(len(closed.fill.order_quantities), 1)
        close_payload = ledger.get_event("chunked-close-event")["payload"]
        self.assertEqual(
            close_payload["execution_chunks"],
            [str(value) for value in closed.fill.order_quantities],
        )
        self.assertEqual(len(close_payload["execution_order_fills"]), 2)
        self.assertEqual(
            sum(
                Decimal(order["filled_qty"])
                for order in close_payload["execution_order_fills"]
            ),
            closed.fill.filled_qty,
        )
        self.assertEqual(
            sum(
                Decimal(order["fee_usdt"])
                for order in close_payload["execution_order_fills"]
            ),
            closed.fill.fee_usdt,
        )
        retry_close = engine.close_position(**close_args)
        self.assertTrue(retry_close.accepted)
        self.assertEqual(retry_close.reason, "ALREADY_RECORDED")
        self.assertEqual(ledger.snapshot({"BTCUSDT": "100"})["open_position_count"], 0)
        self.assertTrue(ledger.verify_integrity())

    def test_executable_quantities_reconcile_across_partial_exit_and_restart(self):
        rules = SymbolTradingRules(
            symbol="BTCUSDT", status="TRADING",
            price_tick_size=Decimal("0.05"),
            min_price=Decimal("0"), max_price=Decimal("0"),
            market_min_qty=Decimal("0.01"), market_max_qty=Decimal("1000"),
            market_step_size=Decimal("0.01"), min_notional=Decimal("5"),
            fetched_at=self.now - timedelta(milliseconds=100),
        )
        execution = PaperExecutionSimulator(
            ExecutionConfig(
                taker_fee_rate="0.0005",
                max_spread_bps="20",
                max_slippage_bps="50",
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                depth_participation_rate="1",
                require_symbol_rules=True,
            ),
            symbol_rules={"BTCUSDT": rules},
        )
        ledger_ref = [AccountingLedger(self.path, "paper-engine-account", "100")]
        self.addCleanup(lambda: ledger_ref[0].close())
        engine = PaperTradingEngine(ledger_ref[0], RiskGovernor(), execution)
        entry_book = self.make_book(
            bids=[("99.95", "10")],
            asks=[("100.05", "10")],
            captured_at=self.now - timedelta(milliseconds=100),
        )
        entry_args = dict(
            event_id="step-rounded-entry",
            position_id="step-rounded-position",
            book=entry_book,
            side="LONG",
            stop_price="98.00",
            market_data_fresh=True,
            mark_prices={"BTCUSDT": "100"},
            requested_notional="13.5",
            at=self.now,
        )
        opened = engine.open_position(**entry_args)
        self.assertTrue(opened.accepted, opened.reason)
        self.assertIsNotNone(opened.fill.executable_qty)
        self.assertEqual(
            ledger_ref[0].get_event("step-rounded-entry")["payload"]["executable_qty"],
            str(opened.fill.executable_qty),
        )
        self.assertEqual(
            ledger_ref[0].get_event("step-rounded-entry")["payload"]["qty"],
            str(opened.fill.filled_qty),
        )
        self.assertEqual(
            ledger_ref[0].get_event("step-rounded-entry")["payload"]["requested_qty"],
            str(opened.fill.requested_qty),
        )

        close_at = self.now + timedelta(seconds=1)
        partial_exit_book = self.make_book(
            bids=[("99.95", "0.05")],
            asks=[("100.05", "10")],
            captured_at=close_at - timedelta(milliseconds=100),
        )
        partial_exit = engine.close_position(
            event_id="step-rounded-partial-exit",
            position_id="step-rounded-position",
            book=partial_exit_book,
            mark_prices={"BTCUSDT": "100"},
            at=close_at,
        )
        self.assertTrue(partial_exit.accepted, partial_exit.reason)
        self.assertEqual(partial_exit.fill.filled_qty, Decimal("0.05"))
        close_payload = ledger_ref[0].get_event("step-rounded-partial-exit")["payload"]
        self.assertEqual(close_payload["executable_qty"], str(partial_exit.fill.executable_qty))
        self.assertTrue(close_payload["close_all"])

        ledger_ref[0].close()
        ledger_ref[0] = AccountingLedger(self.path, "paper-engine-account", "100")
        reopened_engine = PaperTradingEngine(ledger_ref[0], RiskGovernor(), execution)
        remaining = ledger_ref[0].snapshot({"BTCUSDT": "100"})["open_positions"][0]
        remaining_qty = Decimal(remaining["remaining_qty"])
        final_book = self.make_book(
            bids=[("99.95", str(remaining_qty))],
            asks=[("100.05", "10")],
            captured_at=close_at + timedelta(milliseconds=900),
        )
        final_exit = reopened_engine.close_position(
            event_id="step-rounded-final-exit",
            position_id="step-rounded-position",
            book=final_book,
            mark_prices={"BTCUSDT": "100"},
            at=close_at + timedelta(seconds=1),
        )
        self.assertTrue(final_exit.accepted, final_exit.reason)
        final_payload = ledger_ref[0].get_event("step-rounded-final-exit")["payload"]
        self.assertEqual(final_payload["executable_qty"], str(final_exit.fill.executable_qty))
        self.assertEqual(final_payload["qty"], str(final_exit.fill.filled_qty))
        self.assertTrue(final_payload["close_all"])
        self.assertEqual(ledger_ref[0].snapshot({"BTCUSDT": "100"})["open_position_count"], 0)
        self.assertTrue(ledger_ref[0].verify_integrity())

    def test_changed_market_lot_rules_leave_residual_dust_latched_not_overclosed(self):
        class PublicExchangeInfoClient:
            step = "0.01"

            def futures_exchange_info(self):
                return {
                    "serverTime": int(datetime.now(timezone.utc).timestamp() * 1000),
                    "symbols": [{
                        "symbol": "BTCUSDT",
                        "status": "TRADING",
                        "filters": [
                            {"filterType": "PRICE_FILTER", "minPrice": "0",
                             "maxPrice": "0", "tickSize": "0.05"},
                            {"filterType": "MARKET_LOT_SIZE", "minQty": "0.1",
                             "maxQty": "1000", "stepSize": self.step},
                            {"filterType": "MIN_NOTIONAL", "notional": "5"},
                        ],
                    }]
                }

        client = PublicExchangeInfoClient()
        adapter = BinanceUsdMMarketData(client, MarketDataHealth())
        execution = PaperExecutionSimulator.from_market_data(
            adapter,
            ExecutionConfig(
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                depth_participation_rate="1",
                require_symbol_rules=True,
                max_symbol_rules_age_seconds=60,
            ),
        )
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), execution)
        entry_at = datetime.now(timezone.utc)
        opened = engine.open_position(
            event_id="filter-change-dust-entry",
            position_id="filter-change-dust-position",
            book=self.make_book(
                bids=[("99.95", "10")], asks=[("100.05", "10")],
                captured_at=entry_at - timedelta(milliseconds=100),
            ),
            side="LONG",
            stop_price="98.00",
            market_data_fresh=True,
            mark_prices={"BTCUSDT": "100"},
            requested_notional="13.5",
            at=entry_at,
        )
        self.assertTrue(opened.accepted, opened.reason)
        self.assertEqual(opened.fill.filled_qty, Decimal("0.13"))

        # The exchange changes its market lot step while the position is open.
        client.step = "0.1"
        execution.refresh_symbol_rules(adapter)
        diagnostic = engine.execution_health(
            {"BTCUSDT": "100"}, now=datetime.now(timezone.utc)
        )
        self.assertEqual(diagnostic["operator_action_count"], 1)
        self.assertEqual(diagnostic["positions"][0]["executable_close_qty"], "0.1")
        self.assertEqual(diagnostic["positions"][0]["residual_qty"], "0.03")
        self.assertTrue(diagnostic["positions"][0]["operator_action_required"])
        trigger_at = datetime.now(timezone.utc)
        first = engine.process_protective_stops(
            mark_prices={"BTCUSDT": "97.5"},
            books_by_symbol={
                "BTCUSDT": self.make_book(
                    bids=[("97.45", "10")], asks=[("97.55", "10")],
                    mark="97.5",
                    captured_at=trigger_at - timedelta(milliseconds=100),
                )
            },
            market_data_fresh=True,
            at=trigger_at,
        )
        self.assertEqual(len(first), 1)
        self.assertTrue(first[0].accepted, first[0].reason)
        self.assertEqual(first[0].fill.filled_qty, Decimal("0.1"))
        residual = ledger.snapshot({"BTCUSDT": "97.5"})["open_positions"][0]
        self.assertEqual(Decimal(residual["remaining_qty"]), Decimal("0.03"))
        self.assertEqual(residual["stop_reason"], "PROTECTIVE_STOP_TRIGGERED")

        # Reopen the ledger; the dust and stop latch remain diagnosable across restart.
        reopened_ledger = AccountingLedger(self.path, "paper-engine-account", "100")
        self.addCleanup(reopened_ledger.close)
        reopened_engine = PaperTradingEngine(reopened_ledger, RiskGovernor(), execution)
        restarted_diagnostic = reopened_engine.execution_health(
            {"BTCUSDT": "99.5"}, now=datetime.now(timezone.utc)
        )
        self.assertEqual(restarted_diagnostic["operator_action_count"], 1)
        self.assertEqual(restarted_diagnostic["positions"][0]["residual_qty"], "0.03")
        self.assertEqual(
            restarted_diagnostic["positions"][0]["stop_reason"],
            "PROTECTIVE_STOP_TRIGGERED",
        )

        # The remaining dust is below the new market minimum; never round it up or over-close.
        rebound_at = datetime.now(timezone.utc)
        second = reopened_engine.process_protective_stops(
            mark_prices={"BTCUSDT": "99.5"},
            books_by_symbol={
                "BTCUSDT": self.make_book(
                    bids=[("99.45", "10")], asks=[("99.55", "10")],
                    mark="99.5",
                    captured_at=rebound_at - timedelta(milliseconds=100),
                )
            },
            market_data_fresh=True,
            at=rebound_at,
        )
        self.assertEqual(len(second), 1)
        self.assertFalse(second[0].accepted)
        self.assertEqual(second[0].reason, "BELOW_MINIMUM_QUANTITY")
        self.assertTrue(second[0].operator_action_required)
        residual = reopened_ledger.snapshot({"BTCUSDT": "99.5"})["open_positions"][0]
        self.assertEqual(Decimal(residual["remaining_qty"]), Decimal("0.03"))
        self.assertEqual(residual["stop_reason"], "PROTECTIVE_STOP_TRIGGERED")
        self.assertTrue(reopened_ledger.verify_integrity())

    def test_public_market_data_adapter_to_rules_aware_paper_engine_pipeline(self):
        class PublicMarketDataClient:
            def __init__(self):
                self.now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

            def futures_exchange_info(self):
                return {
                    "serverTime": self.now_ms,
                    "symbols": [{
                        "symbol": "BTCUSDT",
                        "status": "TRADING",
                        "filters": [
                            {"filterType": "PRICE_FILTER", "minPrice": "0",
                             "maxPrice": "0", "tickSize": "0.05"},
                            {"filterType": "MARKET_LOT_SIZE", "minQty": "0.01",
                             "maxQty": "1000", "stepSize": "0.01"},
                            {"filterType": "MIN_NOTIONAL", "notional": "5"},
                        ],
                    }],
                }

            def futures_mark_price(self, symbol=None):
                return {
                    "symbol": symbol,
                    "markPrice": "100",
                    "indexPrice": "100",
                    "lastFundingRate": "0",
                    "nextFundingTime": self.now_ms + 8 * 60 * 60 * 1000,
                    "time": self.now_ms,
                }

            def futures_order_book(self, symbol, limit):
                return {
                    "symbol": symbol,
                    "lastUpdateId": self.now_ms,
                    "E": self.now_ms,
                    "T": self.now_ms,
                    "bids": [["99.95", "1000000"], ["99.90", "1000000"]],
                    "asks": [["100.05", "1000000"], ["100.10", "1000000"]],
                }

            def futures_klines(self, symbol, interval, limit):
                current_open = self.now_ms - (self.now_ms % 300000)
                return [[
                    current_open - 300000,
                    "100", "101", "99", "100", "10",
                    current_open - 1,
                    "1000", 20, "5", "500", "0",
                ]]

        client = PublicMarketDataClient()
        health = MarketDataHealth()
        adapter = BinanceUsdMMarketData(client, health)
        execution = PaperExecutionSimulator.from_market_data(
            adapter,
            ExecutionConfig(
                max_spread_bps="20", max_slippage_bps="50",
                max_book_age_ms=2000, assumed_latency_ms=0,
                require_symbol_rules=True, max_symbol_rules_age_seconds=60,
                depth_participation_rate="1",
            ),
        )
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), execution)

        entry_at = datetime.now(timezone.utc)
        client.now_ms = int(entry_at.timestamp() * 1000)
        entry_book = adapter.get_order_book("BTCUSDT", limit=20)
        adapter.get_klines(
            "BTCUSDT", interval="5m", limit=1, closed_only=True, now=entry_at
        )
        self.assertTrue(health.can_open_new_entries("BTCUSDT", entry_at))
        opened = engine.open_position(
            event_id="adapter-pipeline-entry",
            position_id="adapter-pipeline-position",
            book=entry_book,
            side="LONG",
            stop_price="98",
            market_data_fresh=health.can_open_new_entries("BTCUSDT", entry_at),
            mark_prices={"BTCUSDT": "100"},
            requested_notional="10",
            at=entry_at,
        )
        self.assertTrue(opened.accepted, opened.reason)
        # The requested notional produces a fractional quantity that must be
        # floored to the exchange's 0.01 market step, leaving an explicit remainder.
        self.assertEqual(opened.fill.status, "PARTIAL")
        self.assertLess(opened.fill.filled_qty, opened.fill.requested_qty)
        self.assertEqual(opened.fill.filled_qty, opened.fill.executable_qty)
        self.assertGreater(opened.fill.unfilled_qty, 0)
        self.assertTrue(health.can_manage_position("BTCUSDT", entry_at))

        close_at = datetime.now(timezone.utc)
        client.now_ms = int(close_at.timestamp() * 1000)
        close_book = adapter.get_order_book("BTCUSDT", limit=20)
        closed = engine.close_position(
            event_id="adapter-pipeline-close",
            position_id="adapter-pipeline-position",
            book=close_book,
            mark_prices={"BTCUSDT": "100"},
            at=close_at,
        )
        self.assertTrue(closed.accepted, closed.reason)
        self.assertEqual(closed.fill.status, "FILLED")
        self.assertEqual(ledger.snapshot({"BTCUSDT": "100"})["open_position_count"], 0)
        self.assertTrue(ledger.verify_integrity())

    def test_multi_symbol_public_scan_preserves_symbol_health_and_market_context(self):
        symbols = ("BTCUSDT", "ETHUSDT")
        prices = {"BTCUSDT": "100", "ETHUSDT": "50"}
        class MultiSymbolPublicClient:
            def __init__(self):
                self.now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

            def _filters(self):
                return [
                    {"filterType": "PRICE_FILTER", "minPrice": "0",
                     "maxPrice": "0", "tickSize": "0.01"},
                    {"filterType": "MARKET_LOT_SIZE", "minQty": "0.01",
                     "maxQty": "1000", "stepSize": "0.01"},
                    {"filterType": "MIN_NOTIONAL", "notional": "5"},
                ]

            def futures_exchange_info(self):
                return {
                    "serverTime": self.now_ms,
                    "symbols": [
                        {"symbol": symbol, "status": "TRADING", "filters": self._filters()}
                        for symbol in symbols
                    ],
                }

            def futures_mark_price(self, symbol=None):
                def item(name):
                    price = prices[name]
                    return {
                        "symbol": name, "markPrice": price, "indexPrice": price,
                        "lastFundingRate": "0",
                        "nextFundingTime": self.now_ms + 8 * 60 * 60 * 1000,
                        "time": self.now_ms,
                    }
                return item(symbol) if symbol else [item(name) for name in symbols]

            def futures_ticker(self, symbol=None):
                def item(name):
                    return {
                        "symbol": name, "priceChangePercent": "1.0",
                        "lastPrice": prices[name], "quoteVolume": "10000000",
                        "closeTime": self.now_ms,
                    }
                return item(symbol) if symbol else [item(name) for name in symbols]

            def futures_order_book(self, symbol, limit):
                mid = Decimal(prices[symbol])
                bid = mid - Decimal("0.05")
                ask = mid + Decimal("0.05")
                return {
                    "symbol": symbol, "lastUpdateId": self.now_ms,
                    "E": self.now_ms, "T": self.now_ms,
                    "bids": [[str(bid), "1000000"]],
                    "asks": [[str(ask), "1000000"]],
                }

            def futures_klines(self, symbol, interval, limit):
                current_open = self.now_ms - (self.now_ms % 300000)
                price = prices[symbol]
                return [[
                    current_open - 300000, price, price, price, price, "10",
                    current_open - 1, "1000", 20, "5", "500", "0",
                ]]

        client = MultiSymbolPublicClient()
        health = MarketDataHealth()
        adapter = BinanceUsdMMarketData(client, health)
        rules = adapter.get_all_symbol_rules(expected_symbols=symbols)
        self.assertEqual(set(rules), set(symbols))
        bulk_marks = adapter.get_mark_prices(expected_symbols=symbols)
        adapter.get_24h_ticker(expected_symbols=symbols)
        execution = PaperExecutionSimulator.from_market_data(
            adapter,
            ExecutionConfig(
                max_spread_bps="20", max_slippage_bps="50",
                max_book_age_ms=2000, assumed_latency_ms=0,
                require_symbol_rules=True, max_symbol_rules_age_seconds=60,
                depth_participation_rate="1",
            ),
        )
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), execution)
        opened_ids = []
        now = datetime.now(timezone.utc)

        for index, symbol in enumerate(symbols):
            now = datetime.now(timezone.utc)
            client.now_ms = int(now.timestamp() * 1000)
            book = adapter.get_order_book(symbol, limit=20)
            adapter.get_klines(
                symbol, interval="5m", limit=1, closed_only=True, now=now
            )
            self.assertTrue(health.can_open_new_entries(symbol, now))
            self.assertEqual(book.symbol, symbol)
            self.assertEqual(book.mark_price, Decimal(prices[symbol]))
            self.assertEqual(bulk_marks[symbol], Decimal(prices[symbol]))
            result = engine.open_position(
                event_id=f"multi-scan-entry-{symbol}",
                position_id=f"multi-scan-position-{symbol}",
                book=book,
                side="LONG",
                stop_price=str(Decimal(prices[symbol]) * Decimal("0.98")),
                market_data_fresh=health.can_open_new_entries(symbol, now),
                mark_prices=bulk_marks,
                requested_notional="10",
                daily_trade_count=index,
                same_symbol_open_count=0,
                correlated_open_count=0,
                at=now,
            )
            self.assertTrue(result.accepted, result.reason)
            self.assertEqual(result.fill.symbol, symbol)
            opened_ids.append(f"multi-scan-position-{symbol}")

        positions = {
            item["position_id"]: item
            for item in ledger.snapshot(bulk_marks)["open_positions"]
        }
        self.assertEqual(set(positions), set(opened_ids))
        self.assertEqual(
            {positions[key]["symbol"] for key in opened_ids},
            set(symbols),
        )
        self.assertTrue(all(health.can_manage_position(symbol, now) for symbol in symbols))
        self.assertTrue(ledger.verify_integrity())

    def test_incomplete_bulk_scan_coverage_blocks_all_symbol_entries(self):
        symbols = ("BTCUSDT", "ETHUSDT")
        class TruncatedPublicClient:
            def __init__(self):
                self.now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

            def futures_exchange_info(self):
                filters = [
                    {"filterType": "PRICE_FILTER", "minPrice": "0",
                     "maxPrice": "0", "tickSize": "0.01"},
                    {"filterType": "MARKET_LOT_SIZE", "minQty": "0.01",
                     "maxQty": "1000", "stepSize": "0.01"},
                    {"filterType": "MIN_NOTIONAL", "notional": "5"},
                ]
                return {
                    "serverTime": self.now_ms,
                    "symbols": [
                        {"symbol": symbol, "status": "TRADING", "filters": filters}
                        for symbol in symbols
                    ],
                }

            def futures_mark_price(self, symbol=None):
                if symbol:
                    return {
                        "symbol": symbol, "markPrice": "100", "indexPrice": "100",
                        "lastFundingRate": "0",
                        "nextFundingTime": self.now_ms + 8 * 60 * 60 * 1000,
                        "time": self.now_ms,
                    }
                # A truncated bulk response must not mark BTC healthy just because
                # its row happened to arrive before the missing ETH row was detected.
                return [{
                    "symbol": "BTCUSDT", "markPrice": "100", "time": self.now_ms,
                }]

            def futures_ticker(self, symbol=None):
                return [{
                    "symbol": "BTCUSDT", "priceChangePercent": "1",
                    "lastPrice": "100", "quoteVolume": "10000000",
                    "closeTime": self.now_ms,
                }]

        client = TruncatedPublicClient()
        health = MarketDataHealth()
        adapter = BinanceUsdMMarketData(client, health)
        rules = adapter.get_all_symbol_rules(expected_symbols=symbols)
        execution = PaperExecutionSimulator.from_market_data(
            adapter,
            ExecutionConfig(
                require_symbol_rules=True, max_symbol_rules_age_seconds=60,
                max_book_age_ms=2000, assumed_latency_ms=0,
            ),
        )
        with self.assertRaisesRegex(ValueError, "missing expected symbols: ETHUSDT"):
            adapter.get_mark_prices(expected_symbols=symbols)
        with self.assertRaisesRegex(ValueError, "missing expected symbols: ETHUSDT"):
            adapter.get_24h_ticker(expected_symbols=symbols)
        self.assertFalse(health.can_open_new_entries("BTCUSDT"))
        self.assertFalse(health.can_open_new_entries("ETHUSDT"))
        for symbol in symbols:
            self.assertFalse(
                health.snapshot(symbol)["channels"]["mark_price"]["fresh"]
            )

        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), execution)
        now = datetime.now(timezone.utc)
        for symbol in symbols:
            price = Decimal("100")
            book = OrderBookSnapshot(
                symbol=symbol,
                bids=((price - Decimal("0.05"), Decimal("100")),),
                asks=((price + Decimal("0.05"), Decimal("100")),),
                mark_price=price,
                captured_at=now,
            )
            result = engine.open_position(
                event_id=f"truncated-scan-entry-{symbol}",
                position_id=f"truncated-scan-position-{symbol}",
                book=book, side="LONG",
                stop_price="98",
                market_data_fresh=health.can_open_new_entries(symbol, now),
                mark_prices={symbol: price},
                requested_notional="10",
                daily_trade_count=0,
                same_symbol_open_count=0,
                correlated_open_count=0,
                at=now,
            )
            self.assertFalse(result.accepted)
            self.assertEqual(result.reason, "MARKET_DATA_STALE")
        self.assertEqual(ledger.snapshot()["open_position_count"], 0)
        self.assertTrue(ledger.verify_integrity())

    def test_stale_symbol_and_missing_rules_do_not_contaminate_healthy_symbol(self):
        symbols = ("BTCUSDT", "ETHUSDT")
        prices = {"BTCUSDT": "100", "ETHUSDT": "50"}
        class PerSymbolHealthClient:
            def __init__(self):
                self.now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
                self.stale_eth = False

            def _filters(self):
                return [
                    {"filterType": "PRICE_FILTER", "minPrice": "0",
                     "maxPrice": "0", "tickSize": "0.01"},
                    {"filterType": "MARKET_LOT_SIZE", "minQty": "0.01",
                     "maxQty": "1000", "stepSize": "0.01"},
                    {"filterType": "MIN_NOTIONAL", "notional": "5"},
                ]

            def futures_exchange_info(self):
                return {
                    "serverTime": self.now_ms,
                    "symbols": [
                        {"symbol": symbol, "status": "TRADING", "filters": self._filters()}
                        for symbol in symbols
                    ],
                }

            def _mark(self, symbol):
                timestamp = self.now_ms - 1 if symbol == "ETHUSDT" and self.stale_eth else self.now_ms
                return {
                    "symbol": symbol, "markPrice": prices[symbol],
                    "indexPrice": prices[symbol], "lastFundingRate": "0",
                    "nextFundingTime": self.now_ms + 8 * 60 * 60 * 1000,
                    "time": timestamp,
                }

            def futures_mark_price(self, symbol=None):
                return self._mark(symbol) if symbol else [
                    self._mark(name) for name in symbols
                ]

            def futures_ticker(self, symbol=None):
                def item(name):
                    return {
                        "symbol": name, "priceChangePercent": "1",
                        "lastPrice": prices[name], "quoteVolume": "10000000",
                        "closeTime": self.now_ms,
                    }
                return item(symbol) if symbol else [item(name) for name in symbols]

            def futures_order_book(self, symbol, limit):
                mid = Decimal(prices[symbol])
                return {
                    "symbol": symbol, "lastUpdateId": self.now_ms,
                    "E": self.now_ms, "T": self.now_ms,
                    "bids": [[str(mid - Decimal("0.05")), "1000000"]],
                    "asks": [[str(mid + Decimal("0.05")), "1000000"]],
                }

            def futures_klines(self, symbol, interval, limit):
                current_open = self.now_ms - (self.now_ms % 300000)
                price = prices[symbol]
                return [[
                    current_open - 300000, price, price, price, price, "10",
                    current_open - 1, "1000", 20, "5", "500", "0",
                ]]

        client = PerSymbolHealthClient()
        health = MarketDataHealth()
        adapter = BinanceUsdMMarketData(client, health)
        adapter.get_all_symbol_rules(expected_symbols=symbols)
        bulk_marks = adapter.get_mark_prices(expected_symbols=symbols)
        adapter.get_24h_ticker(expected_symbols=symbols)
        execution = PaperExecutionSimulator.from_market_data(
            adapter,
            ExecutionConfig(
                require_symbol_rules=True, max_symbol_rules_age_seconds=60,
                max_book_age_ms=2000, assumed_latency_ms=0,
                max_spread_bps="20", max_slippage_bps="50",
                depth_participation_rate="1",
            ),
        )
        now = datetime.now(timezone.utc)
        client.now_ms = int(now.timestamp() * 1000)
        books = {}
        for symbol in symbols:
            books[symbol] = adapter.get_order_book(symbol, limit=20)
            adapter.get_klines(
                symbol, interval="5m", limit=1, closed_only=True, now=now
            )
        self.assertEqual(health.status("BTCUSDT", now), "OK")
        self.assertEqual(health.status("ETHUSDT", now), "OK")

        # A stale ETH response is rejected without replacing ETH's last-good
        # timestamp or changing BTC's independent health state.
        client.stale_eth = True
        with self.assertRaisesRegex(ValueError, "out-of-order mark-price timestamp"):
            adapter.get_mark_price_snapshot("ETHUSDT")
        self.assertEqual(health.status("BTCUSDT", now), "OK")
        self.assertEqual(health.status("ETHUSDT", now), "DEGRADED")
        self.assertEqual(
            health.snapshot("BTCUSDT", now)["channels"]["mark_price"]["last_data_at"],
            health.snapshot("ETHUSDT", now)["channels"]["mark_price"]["last_data_at"],
        )

        # Once market data is healthy, a missing ETH rule must fail closed
        # without affecting BTC's independently valid rule and book context.
        execution.symbol_rules.pop("ETHUSDT")
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), execution)
        btc_result = engine.open_position(
            event_id="isolated-symbol-btc-entry",
            position_id="isolated-symbol-btc-position",
            book=books["BTCUSDT"], side="LONG", stop_price="98",
            market_data_fresh=health.can_open_new_entries("BTCUSDT", now),
            mark_prices=bulk_marks, requested_notional="10",
            daily_trade_count=0, same_symbol_open_count=0,
            correlated_open_count=0, at=now,
        )
        self.assertTrue(btc_result.accepted, btc_result.reason)
        eth_result = engine.open_position(
            event_id="isolated-symbol-eth-entry",
            position_id="isolated-symbol-eth-position",
            book=books["ETHUSDT"], side="LONG", stop_price="49",
            market_data_fresh=health.can_open_new_entries("ETHUSDT", now),
            mark_prices=bulk_marks, requested_notional="10",
            daily_trade_count=1, same_symbol_open_count=0,
            correlated_open_count=0, at=now,
        )
        self.assertFalse(eth_result.accepted)
        self.assertEqual(eth_result.reason, "SYMBOL_RULES_UNAVAILABLE")
        positions = ledger.snapshot(bulk_marks)["open_positions"]
        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0]["symbol"], "BTCUSDT")
        self.assertTrue(ledger.verify_integrity())

    def test_engine_derives_daily_trade_limit_from_durable_open_events(self):
        ledger = self.make_ledger("100")
        risk = RiskGovernor(RiskConfig(
            initial_balance="100", max_daily_trades=1,
        ))
        engine = PaperTradingEngine(ledger, risk, self.execution)
        first = engine.open_position(
            event_id="derived-daily-first", position_id="derived-daily-btc",
            book=self.make_book(symbol="BTCUSDT"), side="LONG",
            stop_price="98", market_data_fresh=True,
            mark_prices={"BTCUSDT": "100"}, requested_notional="10",
            daily_trade_count=0, at=self.now,
        )
        self.assertTrue(first.accepted, first.reason)
        # The caller deliberately lies with zero; the ledger already contains
        # one entry for this UTC day, so the second symbol must still be denied.
        second = engine.open_position(
            event_id="derived-daily-second", position_id="derived-daily-eth",
            book=self.make_book(
                symbol="ETHUSDT",
                bids=[("49.95", "20")], asks=[("50.05", "20")],
                captured_at=self.now + timedelta(milliseconds=100),
            ),
            side="LONG", stop_price="49", market_data_fresh=True,
            mark_prices={"BTCUSDT": "100", "ETHUSDT": "50"},
            requested_notional="10", daily_trade_count=0,
            at=self.now + timedelta(milliseconds=100),
        )
        self.assertFalse(second.accepted)
        self.assertEqual(second.reason, "DAILY_TRADE_COUNT_LIMIT")
        self.assertEqual(ledger.snapshot({"BTCUSDT": "100"})["open_position_count"], 1)
        self.assertTrue(ledger.verify_integrity())

    def test_engine_derives_same_symbol_limit_from_open_ledger_positions(self):
        ledger = self.make_ledger("100")
        risk = RiskGovernor(RiskConfig(
            initial_balance="100", max_same_symbol=1,
        ))
        engine = PaperTradingEngine(ledger, risk, self.execution)
        first = engine.open_position(
            event_id="derived-symbol-first", position_id="derived-symbol-btc-a",
            book=self.make_book(), side="LONG", stop_price="98",
            market_data_fresh=True, mark_prices={"BTCUSDT": "100"},
            requested_notional="10", same_symbol_open_count=0, at=self.now,
        )
        self.assertTrue(first.accepted, first.reason)
        second = engine.open_position(
            event_id="derived-symbol-second", position_id="derived-symbol-btc-b",
            book=self.make_book(
                captured_at=self.now + timedelta(milliseconds=100)
            ),
            side="LONG", stop_price="98", market_data_fresh=True,
            mark_prices={"BTCUSDT": "100"}, requested_notional="10",
            same_symbol_open_count=0,
            at=self.now + timedelta(milliseconds=100),
        )
        self.assertFalse(second.accepted)
        self.assertEqual(second.reason, "SAME_SYMBOL_POSITION_LIMIT")
        self.assertEqual(ledger.snapshot({"BTCUSDT": "100"})["open_position_count"], 1)
        self.assertTrue(ledger.verify_integrity())

    def test_engine_derives_correlation_limit_from_operator_configured_groups(self):
        ledger = self.make_ledger("100")
        risk = RiskGovernor(RiskConfig(
            initial_balance="100", correlation_limit=1,
        ))
        engine = PaperTradingEngine(
            ledger, risk, self.execution,
            correlation_groups={
                "BTCUSDT": "MAJOR",
                "ETHUSDT": "MAJOR",
                "SOLUSDT": "ALT",
            },
        )
        with self.assertRaises(TypeError):
            engine.correlation_groups["BTCUSDT"] = "ALT"
        btc = engine.open_position(
            event_id="derived-correlation-btc", position_id="derived-correlation-btc",
            book=self.make_book(), side="LONG", stop_price="98",
            market_data_fresh=True, mark_prices={"BTCUSDT": "100"},
            requested_notional="10", correlated_open_count=0, at=self.now,
        )
        self.assertTrue(btc.accepted, btc.reason)
        same_policy_restart = PaperTradingEngine(
            ledger,
            RiskGovernor(RiskConfig(initial_balance="100", correlation_limit=1)),
            self.execution,
            correlation_groups={
                "BTCUSDT": "MAJOR",
                "ETHUSDT": "MAJOR",
                "SOLUSDT": "ALT",
            },
        )
        self.assertEqual(
            dict(same_policy_restart.correlation_groups),
            dict(engine.correlation_groups),
        )
        with self.assertRaisesRegex(
            LedgerValidationError, "risk policy configuration conflicts"
        ):
            PaperTradingEngine(
                ledger,
                RiskGovernor(RiskConfig(
                    initial_balance="100", correlation_limit=1,
                    max_daily_loss_pct="0.51",
                )),
                self.execution,
                correlation_groups={
                    "BTCUSDT": "MAJOR",
                    "ETHUSDT": "MAJOR",
                    "SOLUSDT": "ALT",
                },
            )
        with self.assertRaisesRegex(
            LedgerValidationError, "correlation policy configuration conflicts"
        ):
            PaperTradingEngine(
                ledger,
                RiskGovernor(RiskConfig(initial_balance="100", correlation_limit=1)),
                self.execution,
                correlation_groups={
                    "BTCUSDT": "ALT",
                    "ETHUSDT": "MAJOR",
                    "SOLUSDT": "ALT",
                },
            )
        with self.assertRaisesRegex(ValueError, "cannot be disabled"):
            PaperTradingEngine(
                ledger, RiskGovernor(RiskConfig(initial_balance="100")),
                self.execution,
            )
        eth = engine.open_position(
            event_id="derived-correlation-eth", position_id="derived-correlation-eth",
            book=self.make_book(
                symbol="ETHUSDT",
                bids=[("49.95", "20")], asks=[("50.05", "20")],
                captured_at=self.now + timedelta(milliseconds=100),
            ),
            side="LONG", stop_price="49", market_data_fresh=True,
            mark_prices={"BTCUSDT": "100", "ETHUSDT": "50"},
            requested_notional="10", correlated_open_count=0,
            at=self.now + timedelta(milliseconds=100),
        )
        self.assertFalse(eth.accepted)
        self.assertEqual(eth.reason, "CORRELATION_POSITION_LIMIT")
        sol = engine.open_position(
            event_id="derived-correlation-sol", position_id="derived-correlation-sol",
            book=self.make_book(
                symbol="SOLUSDT",
                bids=[("99.95", "20")], asks=[("100.05", "20")],
                captured_at=self.now + timedelta(milliseconds=200),
            ),
            side="LONG", stop_price="98", market_data_fresh=True,
            mark_prices={"BTCUSDT": "100", "SOLUSDT": "100"},
            requested_notional="10", correlated_open_count=0,
            at=self.now + timedelta(milliseconds=200),
        )
        self.assertTrue(sol.accepted, sol.reason)
        missing_path = os.path.join(self.temp.name, "missing-correlation.sqlite3")
        missing_ledger = AccountingLedger(
            missing_path, "missing-correlation-account", "100"
        )
        self.addCleanup(missing_ledger.close)
        missing_risk = RiskGovernor(RiskConfig(
            initial_balance="100", correlation_limit=1,
        ))
        missing_group = PaperTradingEngine(
            missing_ledger, missing_risk, self.execution,
            correlation_groups={"BTCUSDT": "MAJOR", "SOLUSDT": "ALT"},
        )
        unknown = missing_group.open_position(
            event_id="derived-correlation-xrp", position_id="derived-correlation-xrp",
            book=self.make_book(
                symbol="XRPUSDT",
                bids=[("0.499", "1000")], asks=[("0.501", "1000")],
                mark="0.5", captured_at=self.now + timedelta(milliseconds=300),
            ),
            side="LONG", stop_price="0.49", market_data_fresh=True,
            mark_prices={"BTCUSDT": "100", "SOLUSDT": "100", "XRPUSDT": "0.5"},
            requested_notional="10", correlated_open_count=0,
            at=self.now + timedelta(milliseconds=300),
        )
        self.assertFalse(unknown.accepted)
        self.assertEqual(unknown.reason, "CORRELATION_GROUP_UNAVAILABLE")
        self.assertTrue(ledger.verify_integrity())
        self.assertTrue(missing_ledger.verify_integrity())

    def test_adapter_factory_stale_rules_latch_protective_stop_until_refresh(self):
        class PublicExchangeInfoClient:
            def futures_exchange_info(self):
                return {
                    "serverTime": int(datetime.now(timezone.utc).timestamp() * 1000),
                    "symbols": [{
                        "symbol": "BTCUSDT",
                        "status": "TRADING",
                        "filters": [
                            {"filterType": "PRICE_FILTER", "minPrice": "0",
                             "maxPrice": "0", "tickSize": "0.05"},
                            {"filterType": "MARKET_LOT_SIZE", "minQty": "0.01",
                             "maxQty": "1000", "stepSize": "0.01"},
                            {"filterType": "MIN_NOTIONAL", "notional": "5"},
                        ],
                    }]
                }

        adapter = BinanceUsdMMarketData(PublicExchangeInfoClient(), MarketDataHealth())
        execution = PaperExecutionSimulator.from_market_data(
            adapter,
            ExecutionConfig(
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                depth_participation_rate="1",
                require_symbol_rules=True,
                max_symbol_rules_age_seconds=60,
            ),
        )
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), execution)
        entry_at = datetime.now(timezone.utc)
        entry_book = self.make_book(
            bids=[("99.95", "10")],
            asks=[("100.05", "10")],
            captured_at=entry_at - timedelta(milliseconds=100),
        )
        opened = engine.open_position(
            event_id="rules-refresh-stop-entry",
            position_id="rules-refresh-stop-position",
            book=entry_book,
            side="LONG",
            stop_price="98.00",
            market_data_fresh=True,
            mark_prices={"BTCUSDT": "100"},
            requested_notional="13.5",
            at=entry_at,
        )
        self.assertTrue(opened.accepted, opened.reason)

        active_rules = execution.symbol_rules["BTCUSDT"]
        execution.symbol_rules["BTCUSDT"] = replace(
            active_rules, fetched_at=entry_at - timedelta(seconds=61)
        )
        trigger_at = datetime.now(timezone.utc)
        trigger_book = self.make_book(
            bids=[("97.45", "10")],
            asks=[("97.55", "10")],
            mark="97.5",
            captured_at=trigger_at - timedelta(milliseconds=100),
        )
        blocked = engine.process_protective_stops(
            mark_prices={"BTCUSDT": "97.5"},
            books_by_symbol={"BTCUSDT": trigger_book},
            market_data_fresh=True,
            at=trigger_at,
        )
        self.assertEqual(len(blocked), 1)
        self.assertFalse(blocked[0].accepted)
        self.assertEqual(blocked[0].reason, "SYMBOL_RULES_STALE")
        self.assertFalse(blocked[0].operator_action_required)
        stale_diagnostic = engine.execution_health(
            {"BTCUSDT": "97.5"}, now=trigger_at
        )
        self.assertEqual(
            stale_diagnostic["positions"][0]["symbol_rules"]["reason"],
            "SYMBOL_RULES_STALE",
        )
        self.assertIsNone(stale_diagnostic["positions"][0]["executable_close_qty"])
        self.assertFalse(stale_diagnostic["positions"][0]["operator_action_required"])
        latched = ledger.snapshot({"BTCUSDT": "97.5"})["open_positions"][0]
        self.assertEqual(latched["stop_reason"], "PROTECTIVE_STOP_TRIGGERED")

        refreshed = execution.refresh_symbol_rules(adapter)
        self.assertIn("BTCUSDT", refreshed)
        recovered_at = datetime.now(timezone.utc)
        rebound_book = self.make_book(
            bids=[("99.45", "10")],
            asks=[("99.55", "10")],
            mark="99.5",
            captured_at=recovered_at - timedelta(milliseconds=100),
        )
        recovered = engine.process_protective_stops(
            mark_prices={"BTCUSDT": "99.5"},
            books_by_symbol={"BTCUSDT": rebound_book},
            market_data_fresh=True,
            at=recovered_at,
        )
        self.assertEqual(len(recovered), 1)
        self.assertTrue(recovered[0].accepted, recovered[0].reason)
        self.assertEqual(ledger.snapshot({"BTCUSDT": "99.5"})["open_position_count"], 0)
        close_event = next(
            event for event in ledger.events()
            if event["event_type"] == "POSITION_CLOSED"
            and event["payload"].get("position_id") == "rules-refresh-stop-position"
        )
        self.assertTrue(close_event["payload"]["close_all"])
        self.assertTrue(ledger.verify_integrity())

    def test_execution_health_marks_min_notional_incomplete_without_current_mark(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="notional-health-open",
            position_id="notional-health-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="0.2",
            entry_price="100",
            entry_fee="0",
            stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        rules = SymbolTradingRules(
            symbol="BTCUSDT", status="TRADING",
            price_tick_size=Decimal("0.05"),
            min_price=Decimal("0"), max_price=Decimal("0"),
            market_min_qty=Decimal("0.1"), market_max_qty=Decimal("1"),
            market_step_size=Decimal("0.1"), min_notional=Decimal("1000"),
            fetched_at=self.now - timedelta(milliseconds=100),
        )
        execution = PaperExecutionSimulator(
            ExecutionConfig(require_symbol_rules=True),
            symbol_rules={"BTCUSDT": rules},
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), execution)
        without_mark = engine.execution_health(now=self.now)["positions"][0]
        self.assertFalse(without_mark["notional_check_available"])
        self.assertEqual(without_mark["executable_close_qty"], "0.2")
        self.assertFalse(without_mark["operator_action_required"])

        with_mark = engine.execution_health(
            {"BTCUSDT": "100"}, now=self.now
        )["positions"][0]
        self.assertTrue(with_mark["notional_check_available"])
        self.assertEqual(with_mark["close_block_reason"], "BELOW_MINIMUM_NOTIONAL")
        self.assertEqual(with_mark["residual_qty"], "0.2")
        self.assertTrue(with_mark["operator_action_required"])

    def test_execution_health_flags_missing_required_symbol_rules(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="missing-rule-health-open",
            position_id="missing-rule-health-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0",
            stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        execution = PaperExecutionSimulator(
            ExecutionConfig(require_symbol_rules=True)
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), execution)
        position = engine.execution_health(
            {"BTCUSDT": "100"}, now=self.now
        )["positions"][0]
        self.assertEqual(
            position["symbol_rules"]["reason"], "SYMBOL_RULES_UNAVAILABLE"
        )
        self.assertIsNone(position["executable_close_qty"])
        self.assertTrue(position["operator_action_required"])

    def test_execution_health_exposes_balanced_close_chunks_when_enabled(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="chunk-health-open",
            position_id="chunk-health-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="2.5",
            entry_price="100",
            entry_fee="0",
            stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        rules = SymbolTradingRules(
            symbol="BTCUSDT", status="TRADING",
            price_tick_size=Decimal("0.05"),
            min_price=Decimal("0"), max_price=Decimal("0"),
            market_min_qty=Decimal("0.1"), market_max_qty=Decimal("1"),
            market_step_size=Decimal("0.1"), min_notional=Decimal("5"),
            fetched_at=self.now - timedelta(milliseconds=100),
        )
        execution = PaperExecutionSimulator(
            ExecutionConfig(
                require_symbol_rules=True,
                allow_order_chunking=True,
            ),
            symbol_rules={"BTCUSDT": rules},
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), execution)
        position = engine.execution_health(
            {"BTCUSDT": "100"}, now=self.now
        )["positions"][0]
        self.assertEqual(position["executable_close_qty"], "2.5")
        self.assertEqual(
            position["suggested_close_chunks"], ["0.9", "0.8", "0.8"]
        )
        self.assertEqual(position["residual_qty"], "0")
        self.assertFalse(position["operator_action_required"])
        self.assertTrue(position["chunking_enabled"])

    def test_execution_health_flags_unorderable_residual_after_chunk_plan(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="chunk-dust-health-open",
            position_id="chunk-dust-health-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1.05",
            entry_price="100",
            entry_fee="0",
            stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        rules = SymbolTradingRules(
            symbol="BTCUSDT", status="TRADING",
            price_tick_size=Decimal("0.05"),
            min_price=Decimal("0"), max_price=Decimal("0"),
            market_min_qty=Decimal("0.6"), market_max_qty=Decimal("1"),
            market_step_size=Decimal("0.05"), min_notional=Decimal("5"),
            fetched_at=self.now - timedelta(milliseconds=100),
        )
        execution = PaperExecutionSimulator(
            ExecutionConfig(
                require_symbol_rules=True,
                allow_order_chunking=True,
            ),
            symbol_rules={"BTCUSDT": rules},
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), execution)
        position = engine.execution_health(
            {"BTCUSDT": "100"}, now=self.now
        )["positions"][0]
        self.assertEqual(position["executable_close_qty"], "1")
        self.assertEqual(position["suggested_close_chunks"], ["1"])
        self.assertEqual(position["residual_qty"], "0.05")
        self.assertEqual(
            position["close_block_reason"], "RESIDUAL_BELOW_MINIMUM_QUANTITY"
        )
        self.assertTrue(position["operator_action_required"])

    def test_execution_health_flags_position_above_single_order_maximum(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="max-qty-health-open",
            position_id="max-qty-health-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1.5",
            entry_price="100",
            entry_fee="0",
            stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        rules = SymbolTradingRules(
            symbol="BTCUSDT", status="TRADING",
            price_tick_size=Decimal("0.05"),
            min_price=Decimal("0"), max_price=Decimal("0"),
            market_min_qty=Decimal("0.1"), market_max_qty=Decimal("1"),
            market_step_size=Decimal("0.1"), min_notional=Decimal("5"),
            fetched_at=self.now - timedelta(milliseconds=100),
        )
        execution = PaperExecutionSimulator(
            ExecutionConfig(require_symbol_rules=True),
            symbol_rules={"BTCUSDT": rules},
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), execution)
        diagnostic = engine.execution_health(
            {"BTCUSDT": "100"}, now=self.now
        )
        position = diagnostic["positions"][0]
        self.assertEqual(position["close_block_reason"], "ABOVE_MAXIMUM_QUANTITY")
        self.assertEqual(position["executable_close_qty"], "0")
        self.assertEqual(position["residual_qty"], "1.5")
        self.assertTrue(position["operator_action_required"])
        self.assertEqual(diagnostic["operator_action_count"], 1)
        self.assertTrue(ledger.verify_integrity())

    def test_missing_symbol_rules_on_close_is_flagged_for_operator_action(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="missing-rules-close-open",
            position_id="missing-rules-close-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0",
            stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        execution = PaperExecutionSimulator(
            ExecutionConfig(
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                require_symbol_rules=True,
            )
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), execution)
        result = engine.close_position(
            event_id="missing-rules-close",
            position_id="missing-rules-close-position",
            book=self.make_book(),
            mark_prices={"BTCUSDT": "100"},
            at=self.now,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "SYMBOL_RULES_UNAVAILABLE")
        self.assertTrue(result.operator_action_required)
        self.assertEqual(ledger.snapshot({"BTCUSDT": "100"})["open_position_count"], 1)
        self.assertTrue(ledger.verify_integrity())

    def test_required_symbol_rules_fail_before_entry_risk_state_mutation(self):
        ledger = self.make_ledger("100")
        execution = PaperExecutionSimulator(
            ExecutionConfig(
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                require_symbol_rules=True,
            )
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), execution)
        result = engine.open_position(
            event_id="entry-without-symbol-rules",
            position_id="entry-without-symbol-rules-position",
            book=self.make_book(),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            requested_notional="50",
            at=self.now,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "SYMBOL_RULES_UNAVAILABLE")
        self.assertIsNone(ledger.latest_risk_state())
        self.assertEqual(ledger.snapshot({})["open_position_count"], 0)

    def test_entry_stop_price_must_obey_exchange_tick_size(self):
        ledger = self.make_ledger("100")
        rules = SymbolTradingRules(
            symbol="BTCUSDT", status="TRADING",
            price_tick_size=Decimal("0.05"),
            min_price=Decimal("0"), max_price=Decimal("0"),
            market_min_qty=Decimal("0.01"), market_max_qty=Decimal("100"),
            market_step_size=Decimal("0.01"), min_notional=Decimal("1"),
            fetched_at=self.now - timedelta(milliseconds=100),
        )
        execution = PaperExecutionSimulator(
            ExecutionConfig(
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                require_symbol_rules=True,
            ),
            symbol_rules={"BTCUSDT": rules},
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), execution)
        result = engine.open_position(
            event_id="entry-with-off-tick-stop",
            position_id="entry-with-off-tick-stop-position",
            book=self.make_book(),
            side="LONG",
            stop_price="98.01",
            market_data_fresh=True,
            requested_notional="50",
            at=self.now,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "PRICE_TICK_SIZE_VIOLATION")
        self.assertIsNone(ledger.latest_risk_state())

    def test_stale_entry_book_cannot_mutate_persisted_risk_state(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-position-for-stale-entry",
            position_id="existing-stale-entry-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0",
            stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        stale_book = self.make_book(
            mark="50",
            captured_at=self.now - timedelta(seconds=2),
        )
        result = engine.open_position(
            event_id="entry-with-stale-book",
            position_id="new-stale-entry-position",
            book=stale_book,
            side="LONG",
            stop_price="48",
            market_data_fresh=True,
            at=self.now,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "STALE_ORDER_BOOK")
        self.assertIsNone(ledger.latest_risk_state())
        snapshot = ledger.snapshot({"BTCUSDT": "100"})
        self.assertEqual(snapshot["open_position_count"], 1)
        self.assertTrue(ledger.verify_integrity())

    def test_explicit_mark_price_is_not_overwritten_by_order_book_mark(self):
        book = self.make_book(mark="50")
        marks = PaperTradingEngine._marks_with_book({"BTCUSDT": "100"}, book)
        self.assertEqual(marks["BTCUSDT"], "100")

    def test_engine_caps_new_notional_against_existing_marked_exposure(self):
        config = RiskConfig(
            initial_balance="100",
            risk_per_trade_pct="0.5",
            max_portfolio_stop_risk_pct="0.8",
            max_daily_loss_pct="0.9",
            emergency_drawdown_pct="0.9",
            max_leverage="3",
            min_notional="5",
        )
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-large-exposure",
            position_id="existing-large-position",
            symbol="ETHUSDT",
            side="LONG",
            qty="2.5",
            entry_price="100",
            entry_fee="0",
            stop_price="99",
            occurred_at=self.now.isoformat(),
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(config), self.execution)
        result = engine.open_position(
            event_id="entry-after-existing-exposure",
            position_id="new-btc-position",
            book=self.make_book(symbol="BTCUSDT"),
            side="LONG",
            stop_price="99",
            market_data_fresh=True,
            mark_prices={"ETHUSDT": "100"},
            requested_notional="100",
            at=self.now,
        )
        self.assertTrue(result.accepted, result.reason)
        self.assertEqual(result.risk_decision.notional_usdt, Decimal("50"))
        self.assertLessEqual(
            result.risk_decision.notional_usdt + Decimal("250"),
            Decimal("300"),
        )
        self.assertTrue(ledger.verify_integrity())

    def test_actual_slippage_cannot_exceed_portfolio_leverage_cap(self):
        config = RiskConfig(
            initial_balance="100",
            risk_per_trade_pct="0.5",
            max_portfolio_stop_risk_pct="0.8",
            max_daily_loss_pct="0.9",
            emergency_drawdown_pct="0.9",
            max_leverage="3",
            min_notional="5",
        )
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-large-exposure-slippage",
            position_id="existing-large-position-slippage",
            symbol="ETHUSDT",
            side="LONG",
            qty="2.5",
            entry_price="100",
            entry_fee="0",
            stop_price="99",
            occurred_at=self.now.isoformat(),
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(config), self.execution)
        result = engine.open_position(
            event_id="entry-slippage-over-cap",
            position_id="new-btc-slippage-position",
            book=self.make_book(
                symbol="BTCUSDT",
                bids=[("99.95", "20")],
                asks=[("100.05", "0.1"), ("100.55", "20")],
                mark="100",
            ),
            side="LONG",
            stop_price="99",
            market_data_fresh=True,
            mark_prices={"ETHUSDT": "100"},
            requested_notional="100",
            at=self.now,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "ACTUAL_FILL_EXCEEDS_PORTFOLIO_LEVERAGE_CAP")
        snapshot = ledger.snapshot({"ETHUSDT": "100", "BTCUSDT": "100"})
        self.assertEqual(snapshot["open_position_count"], 1)
        self.assertEqual(snapshot["open_positions"][0]["position_id"], "existing-large-position-slippage")
        self.assertTrue(ledger.verify_integrity())

    def test_mark_price_updates_existing_notional_before_leverage_sizing(self):
        config = RiskConfig(
            initial_balance="100",
            risk_per_trade_pct="0.5",
            max_portfolio_stop_risk_pct="0.8",
            max_daily_loss_pct="0.9",
            emergency_drawdown_pct="0.9",
            max_leverage="3",
            min_notional="5",
        )
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-mark-move",
            position_id="existing-mark-position",
            symbol="ETHUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0",
            stop_price="99",
            occurred_at=self.now.isoformat(),
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(config), self.execution)
        result = engine.open_position(
            event_id="entry-after-mark-move",
            position_id="new-btc-after-mark-move",
            book=self.make_book(symbol="BTCUSDT"),
            side="LONG",
            stop_price="99",
            market_data_fresh=True,
            mark_prices={"ETHUSDT": "120"},
            requested_notional="300",
            at=self.now,
        )
        self.assertTrue(result.accepted, result.reason)
        self.assertEqual(result.risk_decision.notional_usdt, Decimal("240"))
        self.assertTrue(ledger.verify_integrity())

    def test_partial_close_releases_marked_leverage_capacity(self):
        config = RiskConfig(
            initial_balance="100",
            risk_per_trade_pct="0.5",
            max_portfolio_stop_risk_pct="0.8",
            max_daily_loss_pct="0.9",
            emergency_drawdown_pct="0.9",
            max_leverage="3",
            min_notional="5",
        )
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-partial-close-leverage",
            position_id="existing-partial-close-position",
            symbol="ETHUSDT",
            side="LONG",
            qty="2.5",
            entry_price="100",
            entry_fee="0",
            stop_price="99",
            occurred_at=self.now.isoformat(),
        )
        ledger.record_position_close(
            event_id="reduce-existing-leverage",
            position_id="existing-partial-close-position",
            qty="1.5",
            exit_price="100",
            exit_fee="0",
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(config), self.execution)
        result = engine.open_position(
            event_id="entry-after-partial-close",
            position_id="new-btc-after-partial-close",
            book=self.make_book(symbol="BTCUSDT"),
            side="LONG",
            stop_price="99",
            market_data_fresh=True,
            mark_prices={"ETHUSDT": "100"},
            requested_notional="300",
            at=self.now,
        )
        self.assertTrue(result.accepted, result.reason)
        self.assertEqual(result.risk_decision.notional_usdt, Decimal("200"))
        self.assertTrue(ledger.verify_integrity())

    def test_engine_rejects_mismatched_ledger_and_risk_initial_balances(self):
        ledger = self.make_ledger("100")
        with self.assertRaises(ValueError):
            PaperTradingEngine(
                ledger,
                RiskGovernor(RiskConfig(initial_balance="200")),
                self.execution,
            )

    def test_new_entry_cannot_reuse_same_captured_book_side(self):
        ledger = self.make_ledger("100")
        risk = RiskGovernor(RiskConfig(
            initial_balance="100",
            risk_per_trade_pct="0.10",
            max_portfolio_stop_risk_pct="0.50",
            max_daily_loss_pct="0.50",
            emergency_drawdown_pct="0.90",
            max_leverage="10",
            min_notional="5",
            max_daily_trades=0,
            max_same_symbol=0,
            correlation_limit=0,
        ))
        engine = PaperTradingEngine(ledger, risk, self.execution)
        captured_book = self.make_book()
        first = engine.open_position(
            event_id="same-book-entry-first",
            position_id="same-book-position-first",
            book=captured_book, side="LONG", stop_price="98",
            market_data_fresh=True, requested_notional="100", at=self.now,
        )
        self.assertTrue(first.accepted, first.reason)
        second = engine.open_position(
            event_id="same-book-entry-second",
            position_id="same-book-position-second",
            book=captured_book, side="LONG", stop_price="98",
            market_data_fresh=True, requested_notional="100", at=self.now,
        )
        self.assertFalse(second.accepted)
        self.assertIn("captured order-book side was already used", second.reason)
        self.assertEqual(ledger.snapshot({"BTCUSDT": "100"})["open_position_count"], 1)
        self.assertTrue(ledger.verify_integrity())
    def test_engine_sizes_executes_and_records_a_fee_aware_entry(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        book = self.make_book()
        result = engine.open_position(
            event_id="entry-event-1",
            position_id="position-1",
            book=book,
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            requested_notional="100",
            at=self.now,
        )
        self.assertTrue(result.accepted, result.reason)
        self.assertTrue(result.risk_decision.approved)
        self.assertLessEqual(
            result.risk_decision.total_risk_usdt,
            result.risk_decision.per_trade_budget_usdt,
        )
        self.assertEqual(result.fill.status, "FILLED")
        self.assertEqual(result.snapshot["open_position_count"], 1)
        position = result.snapshot["open_positions"][0]
        self.assertEqual(position["stop_price"], "98")
        self.assertGreater(DecimalValue(position["stop_risk_usdt"]), 0)
        self.assertIsNotNone(ledger.latest_risk_state())
        self.assertTrue(ledger.verify_integrity())

    def test_entry_transaction_rolls_back_risk_snapshot_when_position_append_fails(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        original_record_open = ledger.record_position_open

        def fail_position_append(**kwargs):
            raise OSError("simulated position append failure")

        ledger.record_position_open = fail_position_append
        with self.assertRaisesRegex(OSError, "position append failure"):
            engine.open_position(
                event_id="atomic-entry-failure",
                position_id="atomic-entry-position",
                book=self.make_book(),
                side="LONG",
                stop_price="98",
                market_data_fresh=True,
                requested_notional="100",
                at=self.now,
            )
        ledger.record_position_open = original_record_open

        self.assertIsNone(ledger.latest_risk_state())
        self.assertEqual(ledger.snapshot({})["open_position_count"], 0)
        self.assertEqual(engine.risk.current_equity, Decimal("100"))
        self.assertIsNone(engine.risk.state_dict()["last_update_at"])
        self.assertTrue(ledger.verify_integrity())

    def test_partial_entry_records_requested_filled_and_unfilled_quantities(self):
        ledger = self.make_ledger("100")
        partial_execution = PaperExecutionSimulator(
            ExecutionConfig(
                taker_fee_rate="0.0005",
                max_spread_bps="20",
                max_slippage_bps="50",
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                depth_participation_rate="0.01",
            )
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), partial_execution)
        args = dict(
            event_id="partial-entry-event",
            position_id="partial-entry-position",
            book=self.make_book(
                bids=[("99.95", "1")],
                asks=[("100.05", "1")],
            ),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            requested_notional="100",
            at=self.now,
        )
        result = engine.open_position(**args)
        self.assertTrue(result.accepted, result.reason)
        self.assertEqual(result.fill.status, "PARTIAL")
        event = ledger.get_event("partial-entry-event")
        payload = event["payload"]
        self.assertEqual(Decimal(payload["qty"]), result.fill.filled_qty)
        self.assertEqual(Decimal(payload["requested_qty"]), result.fill.requested_qty)
        self.assertEqual(Decimal(payload["unfilled_qty"]), result.fill.unfilled_qty)
        self.assertEqual(payload["requested_notional"], "100")
        retry = engine.open_position(**args)
        self.assertTrue(retry.accepted, retry.reason)
        self.assertEqual(retry.reason, "ALREADY_RECORDED")
        self.assertEqual(ledger.snapshot({"BTCUSDT": "100"})["open_position_count"], 1)
        self.assertTrue(ledger.verify_integrity())

    def test_partial_entry_close_funding_and_restart_reconcile_together(self):
        ledger = self.make_ledger("100")
        partial_execution = PaperExecutionSimulator(
            ExecutionConfig(
                taker_fee_rate="0.0005",
                max_spread_bps="20",
                max_slippage_bps="50",
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                depth_participation_rate="0.01",
            )
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), partial_execution)
        entry = engine.open_position(
            event_id="recovery-partial-entry",
            position_id="recovery-position",
            book=self.make_book(
                bids=[("99.95", "1")],
                asks=[("100.05", "1")],
                captured_at=self.now - timedelta(milliseconds=100),
            ),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            requested_notional="100",
            at=self.now,
        )
        self.assertTrue(entry.accepted, entry.reason)
        self.assertEqual(entry.fill.status, "PARTIAL")
        partial_qty = entry.fill.filled_qty / Decimal("2")

        partial_close_at = self.now + timedelta(seconds=1)
        partial_close = engine.close_position(
            event_id="recovery-partial-close",
            position_id="recovery-position",
            book=self.make_book(
                bids=[("99.95", "1")],
                asks=[("100.05", "1")],
                captured_at=partial_close_at - timedelta(milliseconds=100),
            ),
            mark_prices={"BTCUSDT": "100"},
            quantity=partial_qty,
            at=partial_close_at,
        )
        self.assertTrue(partial_close.accepted, partial_close.reason)

        funding_at = self.now + timedelta(seconds=2)
        funding_qty = entry.fill.filled_qty - partial_close.fill.filled_qty
        funding_rate = Decimal("-0.0005")
        funding_mark = Decimal("101")
        funding_ms = int(funding_at.timestamp() * 1000)
        source_event_id = f"BTCUSDT:{funding_ms}"
        ledger.record_funding_observation(
            event_id=source_event_id,
            symbol="BTCUSDT",
            funding_time_ms=funding_ms,
            funding_rate=funding_rate,
            mark_price=funding_mark,
            rate_type="Regular",
        )
        self.assertTrue(engine.apply_funding_observation(
            event_id="recovery-funding",
            source_event_id=source_event_id,
            position_id="recovery-position",
            mark_prices={"BTCUSDT": "101"},
            at=funding_at,
        ))
        self.assertEqual(
            ledger.get_event("recovery-funding")["payload"]["settlement_details"]["rate_type"],
            "Regular",
        )

        before_restart = ledger.snapshot({"BTCUSDT": "101"})
        self.assertEqual(before_restart["open_position_count"], 1)
        self.assertEqual(
            Decimal(before_restart["total_pnl"]),
            Decimal(before_restart["realized_net_pnl"])
            + Decimal(before_restart["unrealized_net_pnl"]),
        )
        self.assertEqual(
            Decimal(before_restart["equity"]),
            Decimal(before_restart["cash"])
            + Decimal(before_restart["unrealized_gross_pnl"]),
        )
        self.assertEqual(
            Decimal(before_restart["equity"]),
            Decimal(before_restart["initial_balance"])
            + Decimal(before_restart["total_pnl"]),
        )
        self.assertEqual(
            Decimal(before_restart["open_positions"][0]["remaining_qty"]),
            entry.fill.filled_qty - partial_close.fill.filled_qty,
        )
        self.assertTrue(ledger.verify_integrity())

        recovered = AccountingLedger(self.path, "paper-engine-account")
        self.addCleanup(recovered.close)
        recovered_engine = PaperTradingEngine(recovered, RiskGovernor(), partial_execution)
        after_restart = recovered.snapshot({"BTCUSDT": "101"})
        for field in (
            "cash", "realized_net_pnl", "unrealized_net_pnl",
            "total_fees", "equity", "total_pnl", "open_position_count",
        ):
            self.assertEqual(after_restart[field], before_restart[field])
        self.assertEqual(after_restart["open_positions"], before_restart["open_positions"])
        self.assertEqual(
            Decimal(after_restart["total_pnl"]),
            Decimal(after_restart["realized_net_pnl"])
            + Decimal(after_restart["unrealized_net_pnl"]),
        )
        self.assertEqual(
            Decimal(after_restart["equity"]),
            Decimal(after_restart["cash"])
            + Decimal(after_restart["unrealized_gross_pnl"]),
        )
        self.assertEqual(
            recovered_engine.risk.state_dict(),
            ledger.latest_risk_state(),
        )
        self.assertTrue(recovered.verify_integrity())

        final_close_at = self.now + timedelta(seconds=3)
        final_close = recovered_engine.close_position(
            event_id="recovery-final-close",
            position_id="recovery-position",
            book=self.make_book(
                bids=[("99.95", "1")],
                asks=[("100.05", "1")],
                captured_at=final_close_at - timedelta(milliseconds=100),
            ),
            mark_prices={"BTCUSDT": "101"},
            at=final_close_at,
        )
        self.assertTrue(final_close.accepted, final_close.reason)
        closed_snapshot = recovered.snapshot({})
        self.assertEqual(closed_snapshot["open_position_count"], 0)
        self.assertEqual(
            Decimal(closed_snapshot["total_pnl"]),
            Decimal(closed_snapshot["realized_net_pnl"]),
        )
        self.assertEqual(Decimal(closed_snapshot["unrealized_net_pnl"]), Decimal("0"))
        self.assertTrue(recovered.verify_integrity())

    def test_entry_retry_conflicts_when_unused_orderbook_depth_changes(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        original_book = self.make_book(
            bids=[("99.95", "20"), ("99.90", "10")],
            asks=[("100.05", "20"), ("100.10", "10")],
        )
        args = dict(
            event_id="entry-full-book-context",
            position_id="position-full-book-context",
            book=original_book,
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            requested_notional="100",
            at=self.now,
        )
        first = engine.open_position(**args)
        self.assertTrue(first.accepted, first.reason)
        event = ledger.get_event("entry-full-book-context")
        market_snapshot = event["payload"]["execution_context"]["market_snapshot"]
        self.assertEqual(market_snapshot["symbol"], "BTCUSDT")
        self.assertEqual(
            market_snapshot["mark_price_at"], market_snapshot["captured_at"]
        )
        self.assertEqual(len(market_snapshot["bids"]), 2)
        self.assertEqual(len(market_snapshot["asks"]), 2)
        changed_book = self.make_book(
            bids=[("99.95", "20"), ("99.85", "50")],
            asks=[("100.05", "20"), ("100.15", "50")],
        )
        retry = engine.open_position(**{**args, "book": changed_book})
        self.assertFalse(retry.accepted)
        self.assertEqual(retry.reason, "EVENT_ID_CONFLICT")
        self.assertEqual(ledger.snapshot({"BTCUSDT": "100"})["open_position_count"], 1)
        self.assertTrue(ledger.verify_integrity())

    def test_entry_retry_is_idempotent_and_does_not_duplicate_position(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        args = dict(
            event_id="entry-idempotency-key",
            position_id="position-1",
            book=self.make_book(),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            requested_notional="100",
            at=self.now,
        )
        first = engine.open_position(**args)
        self.assertTrue(first.accepted, first.reason)
        retry_args = dict(args)
        retry_args["market_data_fresh"] = False
        retry = engine.open_position(**retry_args)
        self.assertTrue(retry.accepted)
        self.assertEqual(retry.reason, "ALREADY_RECORDED")
        self.assertEqual(ledger.snapshot({"BTCUSDT": "100"})["open_position_count"], 1)

    def test_stale_entry_retry_does_not_supply_fallback_mark_in_result_snapshot(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        args = dict(
            event_id="stale-entry-retry-event",
            position_id="stale-entry-retry-position",
            book=self.make_book(),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            requested_notional="100",
            at=self.now,
        )
        first = engine.open_position(**args)
        self.assertTrue(first.accepted, first.reason)
        stale_retry = engine.open_position(**{
            **args,
            "book": self.make_book(
                mark="50", captured_at=self.now - timedelta(seconds=2)
            ),
        })
        self.assertFalse(stale_retry.accepted)
        self.assertEqual(stale_retry.reason, "EVENT_ID_CONFLICT")
        self.assertFalse(stale_retry.snapshot["accounting_complete"])
        self.assertIsNone(stale_retry.snapshot["open_positions"][0]["mark_price"])
        self.assertEqual(
            ledger.snapshot({"BTCUSDT": "100"})["open_position_count"], 1
        )
        self.assertTrue(ledger.verify_integrity())

    def test_entry_event_id_reuse_with_different_requested_notional_conflicts(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        args = dict(
            event_id="entry-notional-conflict",
            position_id="position-entry-notional",
            book=self.make_book(),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            requested_notional="100",
            at=self.now,
        )
        first = engine.open_position(**args)
        self.assertTrue(first.accepted, first.reason)
        retry = engine.open_position(**{**args, "requested_notional": "90"})
        self.assertFalse(retry.accepted)
        self.assertEqual(retry.reason, "EVENT_ID_CONFLICT")
        self.assertEqual(ledger.snapshot({"BTCUSDT": "100"})["open_position_count"], 1)
        self.assertTrue(ledger.verify_integrity())

    def test_entry_event_id_reuse_with_different_execution_price_conflicts(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        args = dict(
            event_id="entry-price-conflict",
            position_id="position-entry-price",
            book=self.make_book(),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            requested_notional="100",
            at=self.now,
        )
        first = engine.open_position(**args)
        self.assertTrue(first.accepted, first.reason)
        changed_book = self.make_book(
            bids=[("100.00", "20")],
            asks=[("100.10", "20")],
            mark="100.05",
        )
        retry = engine.open_position(**{**args, "book": changed_book})
        self.assertFalse(retry.accepted)
        self.assertEqual(retry.reason, "EVENT_ID_CONFLICT")
        self.assertEqual(ledger.snapshot({"BTCUSDT": "100.05"})["open_position_count"], 1)
        self.assertTrue(ledger.verify_integrity())

    def test_entry_retry_with_changed_timestamp_conflicts(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        args = dict(
            event_id="entry-timestamp-conflict",
            position_id="position-entry-time",
            book=self.make_book(),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            requested_notional="100",
            at=self.now,
        )
        first = engine.open_position(**args)
        self.assertTrue(first.accepted, first.reason)
        retry = engine.open_position(**{
            **args,
            "book": self.make_book(captured_at=self.now + timedelta(milliseconds=500)),
            "at": self.now + timedelta(milliseconds=500),
        })
        self.assertFalse(retry.accepted)
        self.assertEqual(retry.reason, "EVENT_ID_CONFLICT")
        self.assertEqual(ledger.snapshot({"BTCUSDT": "100"})["open_position_count"], 1)
        self.assertTrue(ledger.verify_integrity())

    def test_stale_execution_book_rejects_entry_without_position_mutation(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        result = engine.open_position(
            event_id="stale-book-entry",
            position_id="stale-book-position",
            book=self.make_book(captured_at=self.now - timedelta(seconds=2)),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            requested_notional="100",
            at=self.now,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "STALE_ORDER_BOOK")
        snapshot = ledger.snapshot({"BTCUSDT": "100"})
        self.assertEqual(snapshot["cash"], "100")
        self.assertEqual(snapshot["open_position_count"], 0)
        self.assertFalse(any(
            event["event_type"] == "POSITION_OPENED" for event in ledger.events()
        ))
        self.assertTrue(ledger.verify_integrity())

    def test_stale_close_book_is_not_used_as_fallback_mark_in_result_snapshot(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="stale-close-fallback-open",
            position_id="stale-close-fallback-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0",
            stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        stale_book = self.make_book(
            mark="50",
            captured_at=self.now - timedelta(seconds=2),
        )
        result = engine.close_position(
            event_id="stale-close-fallback-event",
            position_id="stale-close-fallback-position",
            book=stale_book,
            at=self.now,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "STALE_ORDER_BOOK")
        self.assertFalse(result.snapshot["accounting_complete"])
        self.assertIsNone(result.snapshot["open_positions"][0]["mark_price"])
        self.assertEqual(ledger.snapshot({"BTCUSDT": "100"})["open_position_count"], 1)
        self.assertTrue(ledger.verify_integrity())

    def test_stale_execution_book_rejects_close_without_position_mutation(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="stale-book-existing-open",
            position_id="stale-book-existing-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0",
            stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        result = engine.close_position(
            event_id="stale-book-close",
            position_id="stale-book-existing-position",
            book=self.make_book(captured_at=self.now - timedelta(seconds=2)),
            mark_prices={"BTCUSDT": "100"},
            at=self.now,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "STALE_ORDER_BOOK")
        snapshot = ledger.snapshot({"BTCUSDT": "100"})
        self.assertEqual(snapshot["cash"], "100")
        self.assertEqual(snapshot["open_position_count"], 1)
        self.assertEqual(snapshot["open_positions"][0]["remaining_qty"], "1")
        self.assertFalse(any(
            event["event_id"] == "stale-book-close" for event in ledger.events()
        ))
        self.assertTrue(ledger.verify_integrity())

    def test_stale_mark_to_market_does_not_persist_risk_or_change_realized_accounting(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="stale-mtm-open", position_id="stale-mtm-position",
            symbol="BTCUSDT", side="LONG", qty="1", entry_price="100",
            entry_fee="0.05", stop_price="95", occurred_at=self.now.isoformat(),
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        realized_before = ledger.snapshot({})["realized_net_pnl"]
        stale = engine.mark_to_market(
            {"BTCUSDT": "90"}, market_data_fresh=False, at=self.now
        )
        self.assertFalse(stale["market_data_fresh"])
        self.assertIsNone(stale["risk_status"])
        self.assertIsNone(ledger.latest_risk_state())
        self.assertEqual(
            ledger.snapshot({})["realized_net_pnl"], realized_before
        )

        fresh = engine.mark_to_market(
            {"BTCUSDT": "90"}, market_data_fresh=True,
            at=self.now + timedelta(seconds=1),
        )
        self.assertTrue(fresh["market_data_fresh"])
        self.assertIsNotNone(fresh["risk_status"])
        self.assertIsNotNone(ledger.latest_risk_state())
        self.assertEqual(
            ledger.snapshot({})["realized_net_pnl"], realized_before
        )

    def test_multiple_engines_refresh_shared_risk_latch_before_new_equity_updates(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="shared-risk-position-open",
            position_id="shared-risk-position",
            symbol="BTCUSDT", side="LONG", qty="1",
            entry_price="100", entry_fee="0", stop_price="95",
            occurred_at=self.now.isoformat(),
        )
        config = RiskConfig(
            initial_balance="100",
            emergency_drawdown_pct="0.10",
            max_daily_loss_pct="0.50",
        )
        first = PaperTradingEngine(
            ledger, RiskGovernor(config), self.execution
        )
        second = PaperTradingEngine(
            ledger, RiskGovernor(config), self.execution
        )

        lower = first.mark_to_market(
            {"BTCUSDT": "85"}, market_data_fresh=True, at=self.now
        )
        self.assertTrue(lower["risk_status"]["emergency_stop_latched"])
        self.assertTrue(ledger.latest_risk_state()["emergency_stop_latched"])

        later_recovery = second.mark_to_market(
            {"BTCUSDT": "95"},
            market_data_fresh=True,
            at=self.now + timedelta(seconds=1),
        )
        self.assertTrue(later_recovery["risk_status"]["emergency_stop_latched"])
        self.assertTrue(second.risk.emergency_stop_latched)
        self.assertTrue(ledger.latest_risk_state()["emergency_stop_latched"])
        self.assertEqual(ledger.latest_risk_state()["peak_equity"], "100")

    def test_operator_emergency_reset_is_persisted_immediately_and_survives_restart(self):
        ledger = self.make_ledger("100")
        config = RiskConfig(
            initial_balance="100",
            emergency_drawdown_pct="0.10",
            max_daily_loss_pct="0.50",
        )
        risk = RiskGovernor(config)
        risk.update_equity("85", at=self.now)
        risk.update_equity("95", at=self.now + timedelta(seconds=1))
        self.assertTrue(risk.emergency_stop_latched)
        self.assertTrue(ledger.record_risk_state(
            event_id="emergency-before-reset", state=risk.state_dict()
        ))

        engine = PaperTradingEngine(ledger, RiskGovernor(config), self.execution)
        with self.assertRaises(PermissionError):
            engine.reset_emergency_stop()
        self.assertTrue(engine.risk.emergency_stop_latched)

        original_persist = ledger.record_risk_state
        def fail_persist(**kwargs):
            raise OSError("simulated durable-store outage")
        ledger.record_risk_state = fail_persist
        with self.assertRaisesRegex(OSError, "durable-store outage"):
            engine.reset_emergency_stop(operator_approved=True)
        self.assertTrue(engine.risk.emergency_stop_latched)
        ledger.record_risk_state = original_persist

        state = engine.reset_emergency_stop(operator_approved=True)
        self.assertFalse(state["emergency_stop_latched"])
        self.assertFalse(ledger.latest_risk_state()["emergency_stop_latched"])

        ledger.close()
        recovered = AccountingLedger(self.path, "paper-engine-account")
        self.addCleanup(recovered.close)
        restored_engine = PaperTradingEngine(
            recovered, RiskGovernor(config), self.execution
        )
        self.assertFalse(restored_engine.risk.emergency_stop_latched)
        self.assertTrue(recovered.verify_integrity())

    def test_stale_market_data_blocks_entry_before_execution(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        result = engine.open_position(
            event_id="entry-event-1",
            position_id="position-1",
            book=self.make_book(),
            side="LONG",
            stop_price="98",
            market_data_fresh=False,
            at=self.now,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "MARKET_DATA_STALE")
        self.assertEqual(ledger.snapshot({})["open_position_count"], 0)

    def test_missing_mark_for_existing_position_blocks_new_entry(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-open",
            position_id="existing-position",
            symbol="ETHUSDT",
            side="LONG",
            qty="0.1",
            entry_price="100",
            entry_fee="0.01",
            stop_price="95",
            occurred_at=self.now.isoformat(),
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        result = engine.open_position(
            event_id="new-open",
            position_id="new-position",
            book=self.make_book(symbol="BTCUSDT"),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            at=self.now,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "ACCOUNT_MARKS_INCOMPLETE")

    def test_open_position_without_protective_stop_blocks_new_entry(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-open",
            position_id="existing-position",
            symbol="ETHUSDT",
            side="LONG",
            qty="0.1",
            entry_price="100",
            entry_fee="0.01",
            occurred_at=self.now.isoformat(),
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        result = engine.open_position(
            event_id="new-open",
            position_id="new-position",
            book=self.make_book(symbol="ETHUSDT"),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            mark_prices={"ETHUSDT": "100"},
            at=self.now,
        )
        self.assertFalse(result.accepted)
        self.assertTrue(result.reason.startswith("OPEN_POSITION_RISK_UNAVAILABLE"))

    def test_stale_market_data_cannot_trigger_an_unlatched_protective_stop(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="stale-stop-open",
            position_id="stale-stop-position",
            symbol="BTCUSDT", side="LONG", qty="1",
            entry_price="100", entry_fee="0.05", stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        fresh_book = self.make_book(
            bids=[("97.95", "10")], asks=[("98.05", "10")], mark="97.5"
        )
        results = engine.process_protective_stops(
            mark_prices={"BTCUSDT": "97.5"},
            books_by_symbol={"BTCUSDT": fresh_book},
            market_data_fresh=False,
            at=self.now,
        )
        self.assertEqual(results, [])
        position = ledger.snapshot({"BTCUSDT": "97.5"})["open_positions"][0]
        self.assertIsNone(position["stop_reason"])
        self.assertEqual(position["remaining_qty"], "1")
        self.assertFalse(any(
            event["event_type"] == "POSITION_STOP_UPDATED"
            and event["payload"].get("position_id") == "stale-stop-position"
            for event in ledger.events()
        ))

    def test_mark_triggered_protective_stop_closes_position_at_book_depth(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-open",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.05",
            stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        exit_book = self.make_book(
            bids=[("97.95", "10")],
            asks=[("98.05", "10")],
            mark="97.5",
        )
        results = engine.process_protective_stops(
            mark_prices={"BTCUSDT": "97.5"},
            books_by_symbol={"BTCUSDT": exit_book},
            market_data_fresh=True,
            at=self.now,
        )
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].accepted, results[0].reason)
        final = ledger.snapshot({})
        self.assertEqual(final["open_position_count"], 0)
        self.assertEqual(final["cash"], "97.851025")
        close_event = next(
            event for event in ledger.events()
            if event["event_type"] == "POSITION_CLOSED"
        )
        self.assertTrue(close_event["payload"]["close_all"])
        self.assertEqual(
            Decimal(close_event["payload"]["requested_qty"]), Decimal("1")
        )
        self.assertTrue(ledger.verify_integrity())

    def test_missing_protective_exit_book_latch_survives_engine_restart(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="restart-stop-open",
            position_id="restart-stop-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.05",
            stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        first = engine.process_protective_stops(
            mark_prices={"BTCUSDT": "97.5"},
            books_by_symbol={},
            market_data_fresh=True,
            at=self.now,
        )
        self.assertEqual(len(first), 1)
        self.assertFalse(first[0].accepted)
        self.assertEqual(first[0].reason, "MISSING_EXIT_ORDER_BOOK")
        position = ledger.snapshot({"BTCUSDT": "97.5"})["open_positions"][0]
        self.assertEqual(position["stop_reason"], "PROTECTIVE_STOP_TRIGGERED")

        restarted = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        stale_retry = restarted.process_protective_stops(
            mark_prices={},
            books_by_symbol={"BTCUSDT": self.make_book(
                bids=[("97.95", "10")], asks=[("98.05", "10")],
                mark="98", captured_at=self.now - timedelta(seconds=10),
            )},
            market_data_fresh=False,
            at=self.now + timedelta(milliseconds=50),
        )
        self.assertEqual(len(stale_retry), 1)
        self.assertFalse(stale_retry[0].accepted)
        self.assertEqual(stale_retry[0].reason, "STALE_ORDER_BOOK")
        self.assertEqual(ledger.snapshot({})["open_position_count"], 1)

        recovered = restarted.process_protective_stops(
            mark_prices={},
            books_by_symbol={"BTCUSDT": self.make_book(
                bids=[("100.45", "10")], asks=[("100.55", "10")],
                mark="100.5", captured_at=self.now + timedelta(milliseconds=100),
            )},
            # The mark feed is unavailable, but the already-latched exit can
            # safely continue against this fresh executable order book.
            market_data_fresh=False,
            at=self.now + timedelta(milliseconds=100),
        )
        self.assertEqual(len(recovered), 1)
        self.assertTrue(recovered[0].accepted, recovered[0].reason)
        self.assertEqual(ledger.snapshot({})["open_position_count"], 0)
        recovered_close = next(
            event for event in ledger.events()
            if event["event_type"] == "POSITION_CLOSED"
            and event["payload"].get("position_id") == "restart-stop-position"
        )
        self.assertTrue(recovered_close["payload"]["close_all"])
        self.assertEqual(
            Decimal(recovered_close["payload"]["requested_qty"]), Decimal("1")
        )
        self.assertTrue(ledger.verify_integrity())

    def test_protective_stop_sweep_allocates_one_symbol_book_fairly_across_positions(self):
        ledger = self.make_ledger("100")
        for position_id in ("a-stop-position", "b-stop-position"):
            ledger.record_position_open(
                event_id=f"{position_id}-open",
                position_id=position_id,
                symbol="BTCUSDT", side="LONG", qty="4",
                entry_price="100", entry_fee="0",
                stop_price="98", occurred_at=self.now.isoformat(),
            )
        execution = PaperExecutionSimulator(ExecutionConfig(
            max_spread_bps="20",
            max_slippage_bps="50",
            max_book_age_ms=1000,
            assumed_latency_ms=0,
            depth_participation_rate="0.25",
        ))
        risk = RiskGovernor(RiskConfig(
            initial_balance="100",
            max_daily_loss_pct="0.50",
            emergency_drawdown_pct="0.50",
        ))
        engine = PaperTradingEngine(ledger, risk, execution)
        first_book = self.make_book(
            bids=[("97.45", "4")], asks=[("97.55", "4")], mark="97.5"
        )
        first_sweep = engine.process_protective_stops(
            mark_prices={"BTCUSDT": "97.5"},
            books_by_symbol={"BTCUSDT": first_book},
            market_data_fresh=True,
            at=self.now,
        )
        self.assertEqual(sum(result.accepted for result in first_sweep), 1)
        self.assertTrue(any(
            result.reason == "SHARED_BOOK_DEPTH_ALREADY_ALLOCATED"
            for result in first_sweep
        ))
        first_snapshot = ledger.snapshot({"BTCUSDT": "97.5"})
        by_id = {p["position_id"]: p for p in first_snapshot["open_positions"]}
        self.assertEqual(by_id["a-stop-position"]["remaining_qty"], "3.00")
        self.assertEqual(by_id["b-stop-position"]["remaining_qty"], "4")
        self.assertTrue(all(
            p["stop_reason"] == "PROTECTIVE_STOP_TRIGGERED"
            for p in first_snapshot["open_positions"]
        ))

        second_book = self.make_book(
            bids=[("97.45", "4")], asks=[("97.55", "4")], mark="97.5",
            captured_at=self.now + timedelta(milliseconds=100),
        )
        second_sweep = engine.process_protective_stops(
            mark_prices={"BTCUSDT": "97.5"},
            books_by_symbol={"BTCUSDT": second_book},
            market_data_fresh=True,
            at=self.now + timedelta(milliseconds=100),
        )
        self.assertEqual(sum(result.accepted for result in second_sweep), 1)
        second_snapshot = ledger.snapshot({"BTCUSDT": "97.5"})
        by_id = {p["position_id"]: p for p in second_snapshot["open_positions"]}
        self.assertEqual(by_id["a-stop-position"]["remaining_qty"], "3.00")
        self.assertEqual(by_id["b-stop-position"]["remaining_qty"], "3.00")
        self.assertTrue(ledger.verify_integrity())

    def test_protective_stop_trigger_and_close_roll_back_as_one_transaction(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="atomic-stop-open", position_id="atomic-stop-position",
            symbol="BTCUSDT", side="LONG", qty="1",
            entry_price="100", entry_fee="0",
            stop_price="98", occurred_at=self.now.isoformat(),
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)

        def fail_execution(**kwargs):
            raise RuntimeError("simulated execution failure after stop trigger")

        engine.execution.simulate_market_order = fail_execution
        with self.assertRaisesRegex(RuntimeError, "after stop trigger"):
            engine.process_protective_stops(
                mark_prices={"BTCUSDT": "97.5"},
                books_by_symbol={"BTCUSDT": self.make_book(mark="97.5")},
                market_data_fresh=True,
                at=self.now,
            )

        position = ledger.snapshot({"BTCUSDT": "97.5"})["open_positions"][0]
        self.assertIsNone(position["stop_reason"])
        self.assertEqual(position["remaining_qty"], "1")
        self.assertFalse(any(
            event["event_type"] == "POSITION_STOP_UPDATED"
            and event["payload"].get("reason") == "PROTECTIVE_STOP_TRIGGERED"
            for event in ledger.events()
        ))
        self.assertTrue(ledger.verify_integrity())

    def test_independent_ledger_connections_serialize_protective_stop_book_use(self):
        ledger_a = self.make_ledger("100")
        ledger_a.record_position_open(
            event_id="multi-connection-stop-open",
            position_id="multi-connection-stop-position",
            symbol="BTCUSDT", side="LONG", qty="4",
            entry_price="100", entry_fee="0",
            stop_price="98", occurred_at=self.now.isoformat(),
        )
        ledger_b = AccountingLedger(self.path, "paper-engine-account")
        self.addCleanup(ledger_b.close)
        execution_a = PaperExecutionSimulator(ExecutionConfig(
            max_spread_bps="20", max_slippage_bps="50",
            max_book_age_ms=1000, assumed_latency_ms=0,
            depth_participation_rate="0.25",
        ))
        execution_b = PaperExecutionSimulator(ExecutionConfig(
            max_spread_bps="20", max_slippage_bps="50",
            max_book_age_ms=1000, assumed_latency_ms=0,
            depth_participation_rate="0.25",
        ))
        engine_a = PaperTradingEngine(ledger_a, RiskGovernor(), execution_a)
        engine_b = PaperTradingEngine(ledger_b, RiskGovernor(), execution_b)
        shared_book = self.make_book(
            bids=[("97.95", "4")], asks=[("98.05", "4")], mark="97.5"
        )
        barrier = threading.Barrier(2)

        def sweep(engine):
            barrier.wait()
            return engine.process_protective_stops(
                mark_prices={"BTCUSDT": "97.5"},
                books_by_symbol={"BTCUSDT": shared_book},
                market_data_fresh=True,
                at=self.now,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(sweep, (engine_a, engine_b)))
        close_events = [
            event for event in ledger_a.events()
            if event["event_type"] in ("POSITION_PARTIALLY_CLOSED", "POSITION_CLOSED")
            and event["payload"].get("position_id") == "multi-connection-stop-position"
        ]
        self.assertEqual(len(close_events), 1)
        snapshot = ledger_b.snapshot({"BTCUSDT": "97.5"})
        self.assertEqual(snapshot["open_positions"][0]["remaining_qty"], "3.00")
        self.assertEqual(
            snapshot["open_positions"][0]["stop_reason"],
            "PROTECTIVE_STOP_TRIGGERED",
        )
        self.assertTrue(ledger_a.verify_integrity())
        self.assertTrue(ledger_b.verify_integrity())

    def test_concurrent_protective_stop_sweeps_do_not_reuse_same_book_depth(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="concurrent-stop-open", position_id="concurrent-stop-position",
            symbol="BTCUSDT", side="LONG", qty="4", entry_price="100",
            entry_fee="0.2", stop_price="98", occurred_at=self.now.isoformat(),
        )
        partial_execution = PaperExecutionSimulator(
            ExecutionConfig(
                taker_fee_rate="0.0005", max_spread_bps="20",
                max_slippage_bps="50", max_book_age_ms=1000,
                assumed_latency_ms=0, depth_participation_rate="0.25",
            )
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), partial_execution)
        shared_book = self.make_book(
            bids=[("97.95", "4")], asks=[("98.05", "4")], mark="97.5"
        )
        barrier = threading.Barrier(2)

        def sweep():
            barrier.wait()
            return engine.process_protective_stops(
                mark_prices={"BTCUSDT": "97.5"},
                books_by_symbol={"BTCUSDT": shared_book},
                market_data_fresh=True,
                at=self.now,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: sweep(), range(2)))
        self.assertEqual([len(result) for result in results], [1, 1])
        close_events = [
            event for event in ledger.events()
            if event["event_type"] in ("POSITION_PARTIALLY_CLOSED", "POSITION_CLOSED")
            and event["payload"].get("position_id") == "concurrent-stop-position"
        ]
        trigger_events = [
            event for event in ledger.events()
            if event["event_type"] == "POSITION_STOP_UPDATED"
            and event["payload"].get("position_id") == "concurrent-stop-position"
            and event["payload"].get("reason") == "PROTECTIVE_STOP_TRIGGERED"
        ]
        self.assertEqual(len(close_events), 1)
        self.assertEqual(len(trigger_events), 1)
        self.assertEqual(
            ledger.snapshot({"BTCUSDT": "97.5"})["open_positions"][0]["remaining_qty"],
            "3.00",
        )
        self.assertTrue(ledger.verify_integrity())

    def test_partial_protective_stop_remains_latched_after_price_rebounds(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-open",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="4",
            entry_price="100",
            entry_fee="0.2",
            stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        partial_execution = PaperExecutionSimulator(
            ExecutionConfig(
                taker_fee_rate="0.0005",
                max_spread_bps="20",
                max_slippage_bps="50",
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                depth_participation_rate="0.25",
            )
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), partial_execution)

        first = engine.process_protective_stops(
            mark_prices={"BTCUSDT": "97.5"},
            books_by_symbol={"BTCUSDT": self.make_book(
                bids=[("97.95", "4")], asks=[("98.05", "4")], mark="97.5"
            )},
            market_data_fresh=True,
            at=self.now,
        )
        self.assertEqual(len(first), 1)
        self.assertTrue(first[0].accepted, first[0].reason)
        self.assertEqual(first[0].fill.status, "PARTIAL")
        remaining = ledger.snapshot({"BTCUSDT": "100"})["open_positions"][0]
        self.assertEqual(Decimal(remaining["remaining_qty"]), Decimal("3"))
        self.assertEqual(remaining["stop_reason"], "PROTECTIVE_STOP_TRIGGERED")
        first_close = next(
            event for event in ledger.events()
            if event["event_type"] == "POSITION_PARTIALLY_CLOSED"
            and event["payload"].get("position_id") == "position-1"
        )
        self.assertTrue(first_close["payload"]["close_all"])
        self.assertEqual(Decimal(first_close["payload"]["requested_qty"]), Decimal("4"))

        # Restart after a partial stop fill; the latch and close-all intent must survive.
        engine = PaperTradingEngine(ledger, RiskGovernor(), partial_execution)

        # Price rebounds above the original stop, but the triggered exit remains active.
        second = engine.process_protective_stops(
            mark_prices={"BTCUSDT": "100.5"},
            books_by_symbol={"BTCUSDT": self.make_book(
                bids=[("100.45", "4")], asks=[("100.55", "4")], mark="100.5",
                captured_at=self.now + timedelta(milliseconds=100),
            )},
            market_data_fresh=True,
            at=self.now + timedelta(milliseconds=100),
        )
        self.assertEqual(len(second), 1)
        self.assertTrue(second[0].accepted, second[0].reason)
        self.assertEqual(second[0].fill.status, "PARTIAL")
        remaining = ledger.snapshot({"BTCUSDT": "100.5"})["open_positions"][0]
        self.assertEqual(Decimal(remaining["remaining_qty"]), Decimal("2"))
        self.assertEqual(remaining["stop_reason"], "PROTECTIVE_STOP_TRIGGERED")
        protective_closes = [
            event for event in ledger.events()
            if event["event_type"] in ("POSITION_PARTIALLY_CLOSED", "POSITION_CLOSED")
            and event["payload"].get("position_id") == "position-1"
        ]
        self.assertEqual(
            [Decimal(event["payload"]["requested_qty"]) for event in protective_closes],
            [Decimal("4"), Decimal("3")],
        )
        self.assertTrue(all(event["payload"]["close_all"] for event in protective_closes))

        # Once triggered, a fresh executable book is enough to continue closing;
        # a missing mark feed must not cancel the already-latched exit.
        third = engine.process_protective_stops(
            mark_prices={},
            books_by_symbol={"BTCUSDT": self.make_book(
                bids=[("100.40", "4")], asks=[("100.60", "4")], mark="100.5",
                captured_at=self.now + timedelta(milliseconds=200),
            )},
            market_data_fresh=True,
            at=self.now + timedelta(milliseconds=200),
        )
        self.assertEqual(len(third), 1)
        self.assertTrue(third[0].accepted, third[0].reason)
        remaining = ledger.snapshot({"BTCUSDT": "100.5"})["open_positions"][0]
        self.assertEqual(Decimal(remaining["remaining_qty"]), Decimal("1"))
        protective_closes = [
            event for event in ledger.events()
            if event["event_type"] in ("POSITION_PARTIALLY_CLOSED", "POSITION_CLOSED")
            and event["payload"].get("position_id") == "position-1"
        ]
        self.assertEqual(
            [Decimal(event["payload"]["requested_qty"]) for event in protective_closes],
            [Decimal("4"), Decimal("3"), Decimal("2")],
        )
        self.assertTrue(all(event["payload"]["close_all"] for event in protective_closes))
        with self.assertRaisesRegex(Exception, "protective stop is triggered"):
            engine.update_stop(
                event_id="forbidden-stop-change",
                position_id="position-1",
                new_stop_price="99",
                reason="TRAILING",
                at=self.now + timedelta(milliseconds=100),
            )
        self.assertTrue(ledger.verify_integrity())

    def test_protective_stop_symbol_scope_does_not_touch_other_positions(self):
        ledger = self.make_ledger("100")
        for symbol, position_id in (("BTCUSDT", "btc-position"), ("ETHUSDT", "eth-position")):
            ledger.record_position_open(
                event_id=f"open-{position_id}",
                position_id=position_id,
                symbol=symbol,
                side="LONG",
                qty="1",
                entry_price="100",
                entry_fee="0.01",
                stop_price="98",
                occurred_at=self.now.isoformat(),
            )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        exit_book = self.make_book(
            symbol="BTCUSDT",
            bids=[("97.95", "10")],
            asks=[("98.05", "10")],
            mark="97.5",
        )
        results = engine.process_protective_stops(
            mark_prices={"BTCUSDT": "97.5"},
            books_by_symbol={"BTCUSDT": exit_book},
            market_data_fresh=True,
            at=self.now,
            symbols={"BTCUSDT"},
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].position_id, "btc-position")
        self.assertTrue(results[0].accepted, results[0].reason)
        remaining = ledger.snapshot({})["open_positions"]
        self.assertEqual([p["position_id"] for p in remaining], ["eth-position"])
        self.assertTrue(ledger.verify_integrity())

    def test_partial_market_exit_reduces_position_without_overclosing(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-open",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="2",
            entry_price="100",
            entry_fee="0.1",
            stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        partial_execution = PaperExecutionSimulator(
            ExecutionConfig(
                taker_fee_rate="0.0005",
                max_spread_bps="20",
                max_slippage_bps="50",
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                depth_participation_rate="0.25",
            )
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), partial_execution)
        result = engine.close_position(
            event_id="partial-close",
            position_id="position-1",
            book=self.make_book(
                bids=[("99.95", "4")],
                asks=[("100.05", "4")],
            ),
            mark_prices={"BTCUSDT": "100"},
            quantity="2",
            at=self.now,
        )
        self.assertTrue(result.accepted, result.reason)
        self.assertEqual(result.fill.status, "PARTIAL")
        position = ledger.snapshot({"BTCUSDT": "100"})["open_positions"][0]
        self.assertEqual(Decimal(position["remaining_qty"]), Decimal("1"))
        self.assertTrue(ledger.verify_integrity())

    def test_new_close_event_cannot_reuse_same_captured_book_depth(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="book-reuse-open", position_id="book-reuse-position",
            symbol="BTCUSDT", side="LONG", qty="4", entry_price="100",
            entry_fee="0.2", stop_price="98", occurred_at=self.now.isoformat(),
        )
        execution = PaperExecutionSimulator(ExecutionConfig(
            taker_fee_rate="0.0005",
            max_spread_bps="20",
            max_slippage_bps="50",
            max_book_age_ms=1000,
            assumed_latency_ms=0,
            depth_participation_rate="0.25",
        ))
        engine = PaperTradingEngine(ledger, RiskGovernor(), execution)
        captured_book = self.make_book(
            bids=[("99.95", "4")], asks=[("100.05", "4")], mark="100"
        )

        first = engine.close_position(
            event_id="book-reuse-close-1",
            position_id="book-reuse-position",
            book=captured_book,
            at=self.now,
        )
        self.assertTrue(first.accepted, first.reason)
        self.assertEqual(first.fill.status, "PARTIAL")
        self.assertEqual(
            ledger.snapshot({"BTCUSDT": "100"})["open_positions"][0]["remaining_qty"],
            "3.00",
        )

        reused = engine.close_position(
            event_id="book-reuse-close-2",
            position_id="book-reuse-position",
            book=captured_book,
            at=self.now,
        )
        self.assertFalse(reused.accepted)
        self.assertIn("execution context was already used", reused.reason)
        self.assertEqual(
            ledger.snapshot({"BTCUSDT": "100"})["open_positions"][0]["remaining_qty"],
            "3.00",
        )

        fresh_book = self.make_book(
            bids=[("99.95", "4")], asks=[("100.05", "4")], mark="100",
            captured_at=self.now + timedelta(milliseconds=100),
        )
        fresh = engine.close_position(
            event_id="book-reuse-close-3",
            position_id="book-reuse-position",
            book=fresh_book,
            at=self.now + timedelta(milliseconds=100),
        )
        self.assertTrue(fresh.accepted, fresh.reason)
        self.assertEqual(fresh.fill.status, "PARTIAL")
        self.assertEqual(
            ledger.snapshot({"BTCUSDT": "100"})["open_positions"][0]["remaining_qty"],
            "2.00",
        )
        self.assertTrue(ledger.verify_integrity())

    def test_partial_close_retry_is_idempotent_for_same_requested_quantity(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-open-partial-retry",
            position_id="position-partial-retry",
            symbol="BTCUSDT",
            side="LONG",
            qty="2",
            entry_price="100",
            entry_fee="0.1",
            stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        partial_execution = PaperExecutionSimulator(
            ExecutionConfig(
                taker_fee_rate="0.0005",
                max_spread_bps="20",
                max_slippage_bps="50",
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                depth_participation_rate="0.25",
            )
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), partial_execution)
        close_args = dict(
            event_id="partial-close-retry-key",
            position_id="position-partial-retry",
            book=self.make_book(
                bids=[("99.95", "4")],
                asks=[("100.05", "4")],
            ),
            mark_prices={"BTCUSDT": "100"},
            quantity="2",
            at=self.now,
        )
        first = engine.close_position(**close_args)
        self.assertTrue(first.accepted, first.reason)
        self.assertEqual(first.fill.filled_qty, Decimal("1"))
        self.assertEqual(first.fill.unfilled_qty, Decimal("1"))

        retry = engine.close_position(**close_args)
        self.assertTrue(retry.accepted, retry.reason)
        self.assertEqual(retry.reason, "ALREADY_RECORDED")
        self.assertEqual(
            Decimal(ledger.snapshot({"BTCUSDT": "100"})["open_positions"][0]["remaining_qty"]),
            Decimal("1"),
        )
        self.assertTrue(ledger.verify_integrity())

    def test_partial_close_retry_rejects_changed_close_all_intent(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-open-close-intent",
            position_id="position-close-intent",
            symbol="BTCUSDT",
            side="LONG",
            qty="2",
            entry_price="100",
            entry_fee="0.1",
            stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        partial_execution = PaperExecutionSimulator(
            ExecutionConfig(
                taker_fee_rate="0.0005",
                max_spread_bps="20",
                max_slippage_bps="50",
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                depth_participation_rate="0.25",
            )
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), partial_execution)
        close_args = dict(
            event_id="partial-close-intent-key",
            position_id="position-close-intent",
            book=self.make_book(
                bids=[("99.95", "2")],
                asks=[("100.05", "2")],
            ),
            mark_prices={"BTCUSDT": "100"},
            quantity="1",
            at=self.now,
        )
        first = engine.close_position(**close_args)
        self.assertTrue(first.accepted, first.reason)
        self.assertEqual(first.fill.filled_qty, Decimal("0.5"))

        changed_intent = engine.close_position(**{**close_args, "quantity": None})
        self.assertFalse(changed_intent.accepted)
        self.assertEqual(changed_intent.reason, "EVENT_ID_CONFLICT")
        self.assertEqual(
            Decimal(ledger.snapshot({"BTCUSDT": "100"})["open_positions"][0]["remaining_qty"]),
            Decimal("1.5"),
        )
        self.assertTrue(ledger.verify_integrity())

    def test_entry_close_and_funding_retries_are_idempotent_after_restart(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        entry_args = dict(
            event_id="restart-entry-retry",
            position_id="restart-retry-position",
            book=self.make_book(captured_at=self.now - timedelta(milliseconds=100)),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            requested_notional="100",
            at=self.now,
        )
        entry = engine.open_position(**entry_args)
        self.assertTrue(entry.accepted, entry.reason)

        close_at = self.now + timedelta(seconds=1)
        close_args = dict(
            event_id="restart-close-retry",
            position_id="restart-retry-position",
            book=self.make_book(captured_at=close_at - timedelta(milliseconds=100)),
            mark_prices={"BTCUSDT": "100"},
            at=close_at,
        )
        close = engine.close_position(**close_args)
        self.assertTrue(close.accepted, close.reason)

        funding_at = self.now + timedelta(milliseconds=500)
        funding_args = dict(
            event_id="restart-funding-retry",
            amount="0.05",
            position_id="restart-retry-position",
            at=funding_at,
        )
        self.assertTrue(engine.apply_funding(**funding_args))
        before_retry = ledger.snapshot({})
        self.assertTrue(ledger.verify_integrity())

        recovered = AccountingLedger(self.path, "paper-engine-account")
        self.addCleanup(recovered.close)
        recovered_engine = PaperTradingEngine(recovered, RiskGovernor(), self.execution)
        entry_retry = recovered_engine.open_position(**entry_args)
        self.assertTrue(entry_retry.accepted, entry_retry.reason)
        self.assertEqual(entry_retry.reason, "ALREADY_RECORDED")
        close_retry = recovered_engine.close_position(**close_args)
        self.assertTrue(close_retry.accepted, close_retry.reason)
        self.assertEqual(close_retry.reason, "ALREADY_RECORDED")
        self.assertFalse(recovered_engine.apply_funding(**funding_args))
        with self.assertRaises(LedgerValidationError):
            recovered_engine.apply_funding(**{**funding_args, "amount": "0.10"})

        after_retry = recovered.snapshot({})
        for field in ("cash", "realized_net_pnl", "total_fees", "equity", "total_pnl"):
            self.assertEqual(after_retry[field], before_retry[field])
        self.assertTrue(recovered.verify_integrity())

    def test_legacy_entry_and_close_retries_without_order_fill_metadata_after_restart(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        entry_args = dict(
            event_id="legacy-order-fill-entry",
            position_id="legacy-order-fill-position",
            book=self.make_book(captured_at=self.now - timedelta(milliseconds=100)),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            requested_notional="100",
            at=self.now,
        )
        opened = engine.open_position(**entry_args)
        self.assertTrue(opened.accepted, opened.reason)

        close_at = self.now + timedelta(seconds=1)
        close_args = dict(
            event_id="legacy-order-fill-close",
            position_id="legacy-order-fill-position",
            book=self.make_book(captured_at=close_at - timedelta(milliseconds=100)),
            mark_prices={"BTCUSDT": "100"},
            at=close_at,
        )
        closed = engine.close_position(**close_args)
        self.assertTrue(closed.accepted, closed.reason)
        before = ledger.snapshot({})

        # Emulate ledger events written before per-order fill metadata existed.
        legacy_event_ids = {"legacy-order-fill-entry", "legacy-order-fill-close"}
        with ledger._lock:
            rows = ledger._conn.execute(
                "SELECT event_id, event_type, occurred_at, payload_json "
                "FROM ledger_events ORDER BY sequence"
            ).fetchall()
            legacy_events = []
            for row in rows:
                payload = dict(json.loads(row["payload_json"]))
                if row["event_id"] in legacy_event_ids:
                    payload.pop("execution_order_fills", None)
                    legacy_context = payload.get("execution_context")
                    if legacy_context is not None:
                        legacy_context["model_version"] = "paper-depth-v1"
                        payload["execution_context_fingerprint"] = hashlib.sha256(
                            json.dumps(legacy_context, sort_keys=True, separators=(",", ":")).encode("utf-8")
                        ).hexdigest()
                legacy_events.append(
                    (row["event_id"], row["event_type"], payload, row["occurred_at"])
                )
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_delete")
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_update")
            ledger._conn.execute("BEGIN IMMEDIATE")
            ledger._conn.execute("DELETE FROM ledger_events")
            for event_id, event_type, payload, occurred_at in legacy_events:
                ledger._insert_event_locked(event_id, event_type, payload, occurred_at)
            ledger._conn.execute("COMMIT")
        self.assertTrue(ledger.verify_integrity())

        recovered = AccountingLedger(self.path, "paper-engine-account")
        self.addCleanup(recovered.close)
        recovered_engine = PaperTradingEngine(recovered, RiskGovernor(), self.execution)
        entry_retry = recovered_engine.open_position(**entry_args)
        self.assertTrue(entry_retry.accepted, entry_retry.reason)
        self.assertEqual(entry_retry.reason, "ALREADY_RECORDED")
        close_retry = recovered_engine.close_position(**close_args)
        self.assertTrue(close_retry.accepted, close_retry.reason)
        self.assertEqual(close_retry.reason, "ALREADY_RECORDED")
        after = recovered.snapshot({})
        for field in ("cash", "realized_net_pnl", "total_fees", "equity", "total_pnl"):
            self.assertEqual(after[field], before[field])
        self.assertTrue(recovered.verify_integrity())

    def test_v3_entry_persists_reproducible_risk_decision_evidence(self):
        ledger = self.make_ledger("100")
        self.open_risk_evidence_position(ledger)
        payload = ledger.get_event("risk-evidence-entry")["payload"]
        evidence = payload["risk_decision_context"]
        self.assertEqual(evidence["version"], "risk-decision-v1")
        self.assertTrue(evidence["decision"]["approved"])
        self.assertTrue(evidence["decision"]["capped"])
        self.assertEqual(evidence["decision"]["quantity"], payload["requested_qty"])
        self.assertEqual(evidence["inputs"]["requested_notional"], "50")
        self.assertLess(Decimal(evidence["decision"]["notional_usdt"]), Decimal("50"))
        self.assertTrue(ledger.verify_integrity())

    def test_replay_rejects_rehashed_risk_decision_quantity_tampering(self):
        ledger = self.make_ledger("100")
        self.open_risk_evidence_position(ledger)

        def tamper_decision(payload):
            payload["risk_decision_context"]["decision"]["quantity"] = "999"
            return payload

        self.rewrite_event_payload_and_rebuild_chain(
            ledger, "risk-evidence-entry", tamper_decision
        )
        with self.assertRaisesRegex(
            LedgerIntegrityError, "stored risk decision quantity does not match recomputation"
        ):
            ledger.verify_integrity()

    def test_replay_rejects_rehashed_risk_requested_notional_mismatch(self):
        ledger = self.make_ledger("100")
        self.open_risk_evidence_position(ledger)

        def tamper_requested_notional(payload):
            payload["risk_decision_context"]["inputs"]["requested_notional"] = "1"
            return payload

        self.rewrite_event_payload_and_rebuild_chain(
            ledger, "risk-evidence-entry", tamper_requested_notional
        )
        with self.assertRaisesRegex(
            LedgerIntegrityError, "risk requested notional does not match the position event"
        ):
            ledger.verify_integrity()

    def test_replay_rejects_v3_entry_missing_risk_decision_evidence(self):
        ledger = self.make_ledger("100")
        self.open_risk_evidence_position(ledger)

        def remove_risk_evidence(payload):
            payload.pop("risk_decision_context", None)
            return payload

        self.rewrite_event_payload_and_rebuild_chain(
            ledger, "risk-evidence-entry", remove_risk_evidence
        )
        with self.assertRaisesRegex(
            LedgerIntegrityError, "paper-depth-v3 entry requires risk decision evidence"
        ):
            ledger.verify_integrity()
    def test_replay_rejects_risk_state_different_from_durable_snapshot(self):
        ledger = self.make_ledger("100")
        self.open_risk_evidence_position(ledger)

        def tamper_risk_state(payload):
            payload["risk_decision_context"]["state"]["peak_equity"] = "999"
            return payload

        self.rewrite_event_payload_and_rebuild_chain(
            ledger, "risk-evidence-entry", tamper_risk_state
        )
        with self.assertRaisesRegex(
            LedgerIntegrityError, "risk decision state differs from the durable account risk state"
        ):
            ledger.verify_integrity()

    def test_replay_rejects_risk_configuration_different_from_durable_policy(self):
        ledger = self.make_ledger("100")
        self.open_risk_evidence_position(ledger)

        def tamper_risk_config(payload):
            payload["risk_decision_context"]["config"]["risk_per_trade_pct"] = "0.5"
            return payload

        self.rewrite_event_payload_and_rebuild_chain(
            ledger, "risk-evidence-entry", tamper_risk_config
        )
        with self.assertRaisesRegex(
            LedgerIntegrityError, "risk decision configuration differs from the durable risk policy"
        ):
            ledger.verify_integrity()

    def test_replay_rejects_risk_fee_assumptions_different_from_execution_policy(self):
        ledger = self.make_ledger("100")
        self.open_risk_evidence_position(ledger)

        def tamper_fee_assumptions(payload):
            payload["risk_decision_context"]["inputs"]["estimated_entry_fee_rate"] = "0.0001"
            payload["risk_decision_context"]["inputs"]["estimated_exit_fee_rate"] = "0.0001"
            return payload

        self.rewrite_event_payload_and_rebuild_chain(
            ledger, "risk-evidence-entry", tamper_fee_assumptions
        )
        with self.assertRaisesRegex(
            LedgerIntegrityError, "risk fee assumptions differ from the execution fee policy"
        ):
            ledger.verify_integrity()
    def test_execution_policy_change_conflicts_even_when_replayed_fill_is_identical(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        entry_args = dict(
            event_id="execution-policy-entry",
            position_id="execution-policy-position",
            book=self.make_book(captured_at=self.now - timedelta(milliseconds=100)),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            requested_notional="100",
            at=self.now,
        )
        opened = engine.open_position(**entry_args)
        self.assertTrue(opened.accepted, opened.reason)
        original_payload = ledger.get_event("execution-policy-entry")["payload"]
        self.assertEqual(
            original_payload["execution_context"]["model_version"],
            "paper-depth-v3",
        )

        changed_execution = PaperExecutionSimulator(
            replace(self.execution.config, max_spread_bps="30")
        )
        same_book_fill = changed_execution.simulate_market_order(
            book=entry_args["book"],
            side="BUY",
            quantity=original_payload["executable_qty"],
            now=self.now,
        )
        self.assertTrue(same_book_fill.accepted, same_book_fill.reason)
        self.assertEqual(same_book_fill.filled_qty, Decimal(original_payload["qty"]))
        self.assertEqual(
            same_book_fill.average_price, Decimal(original_payload["entry_price"])
        )
        self.assertEqual(same_book_fill.fee_usdt, Decimal(original_payload["entry_fee"]))

        changed_engine = PaperTradingEngine(
            ledger, RiskGovernor(), changed_execution
        )
        event_count_before_retry = len(ledger.events())
        retry = changed_engine.open_position(**entry_args)
        self.assertFalse(retry.accepted)
        self.assertEqual(retry.reason, "EVENT_ID_CONFLICT")
        self.assertEqual(len(ledger.events()), event_count_before_retry)

        with patch(
            "elite_trader_v10.paper_engine.PAPER_EXECUTION_MODEL_VERSION",
            "paper-depth-v4",
        ):
            version_retry = PaperTradingEngine(
                ledger, RiskGovernor(), self.execution
            ).open_position(**entry_args)
        self.assertFalse(version_retry.accepted)
        self.assertEqual(version_retry.reason, "EVENT_ID_CONFLICT")
        self.assertEqual(len(ledger.events()), event_count_before_retry)
        self.assertTrue(ledger.verify_integrity())

    def test_close_execution_policy_change_conflicts_when_replayed_fill_is_identical(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        entry_args = dict(
            event_id="close-policy-entry",
            position_id="close-policy-position",
            book=self.make_book(captured_at=self.now - timedelta(milliseconds=100)),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            requested_notional="100",
            at=self.now,
        )
        opened = engine.open_position(**entry_args)
        self.assertTrue(opened.accepted, opened.reason)

        close_at = self.now + timedelta(seconds=1)
        close_args = dict(
            event_id="close-policy-close",
            position_id="close-policy-position",
            book=self.make_book(captured_at=close_at - timedelta(milliseconds=100)),
            mark_prices={"BTCUSDT": "100"},
            at=close_at,
        )
        closed = engine.close_position(**close_args)
        self.assertTrue(closed.accepted, closed.reason)
        original_payload = ledger.get_event("close-policy-close")["payload"]
        event_count_before_retry = len(ledger.events())

        changed_execution = PaperExecutionSimulator(
            replace(self.execution.config, max_spread_bps="30")
        )
        same_book_fill = changed_execution.simulate_market_order(
            book=close_args["book"],
            side="SELL",
            quantity=original_payload["executable_qty"],
            now=close_at,
        )
        self.assertTrue(same_book_fill.accepted, same_book_fill.reason)
        self.assertEqual(same_book_fill.filled_qty, Decimal(original_payload["qty"]))
        self.assertEqual(
            same_book_fill.average_price, Decimal(original_payload["exit_price"])
        )
        self.assertEqual(same_book_fill.fee_usdt, Decimal(original_payload["exit_fee"]))

        changed_engine = PaperTradingEngine(
            ledger, RiskGovernor(), changed_execution
        )
        retry = changed_engine.close_position(**close_args)
        self.assertFalse(retry.accepted)
        self.assertEqual(retry.reason, "EVENT_ID_CONFLICT")
        self.assertEqual(len(ledger.events()), event_count_before_retry)
        self.assertTrue(ledger.verify_integrity())

    def test_symbol_filter_change_conflicts_even_when_executable_fill_is_identical(self):
        ledger = self.make_ledger("1000")
        risk_config = RiskConfig(initial_balance="1000")
        original_rules = SymbolTradingRules(
            symbol="BTCUSDT",
            status="TRADING",
            price_tick_size=Decimal("0.05"),
            min_price=Decimal("0"),
            max_price=Decimal("0"),
            market_min_qty=Decimal("0.1"),
            market_max_qty=Decimal("10"),
            market_step_size=Decimal("0.1"),
            min_notional=Decimal("5"),
            fetched_at=self.now - timedelta(milliseconds=100),
        )
        original_execution = PaperExecutionSimulator(
            replace(
                self.execution.config,
                require_symbol_rules=True,
                allow_order_chunking=True,
            ),
            symbol_rules={"BTCUSDT": original_rules},
        )
        engine = PaperTradingEngine(
            ledger, RiskGovernor(risk_config), original_execution
        )
        entry_args = dict(
            event_id="symbol-filter-context-entry",
            position_id="symbol-filter-context-position",
            book=self.make_book(captured_at=self.now - timedelta(milliseconds=100)),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            mark_prices={"BTCUSDT": "100"},
            requested_notional="100",
            at=self.now,
        )
        opened = engine.open_position(**entry_args)
        self.assertTrue(opened.accepted, opened.reason)
        original_payload = ledger.get_event("symbol-filter-context-entry")["payload"]

        refreshed_rules = SymbolTradingRules(
            symbol="BTCUSDT",
            status="TRADING",
            price_tick_size=Decimal("0.05"),
            min_price=Decimal("0"),
            max_price=Decimal("0"),
            market_min_qty=Decimal("0.1"),
            market_max_qty=Decimal("10"),
            market_step_size=Decimal("0.1"),
            min_notional=Decimal("5"),
            fetched_at=self.now,
        )
        refreshed_execution = PaperExecutionSimulator(
            original_execution.config,
            symbol_rules={"BTCUSDT": refreshed_rules},
        )
        refreshed_engine = PaperTradingEngine(
            ledger, RiskGovernor(risk_config), refreshed_execution
        )
        refresh_retry = refreshed_engine.open_position(**entry_args)
        self.assertTrue(refresh_retry.accepted, refresh_retry.reason)
        self.assertEqual(refresh_retry.reason, "ALREADY_RECORDED")

        changed_rules = SymbolTradingRules(
            symbol="BTCUSDT",
            status="TRADING",
            price_tick_size=Decimal("0.05"),
            min_price=Decimal("0"),
            max_price=Decimal("0"),
            market_min_qty=Decimal("0.05"),
            market_max_qty=Decimal("10"),
            market_step_size=Decimal("0.05"),
            min_notional=Decimal("5"),
            fetched_at=self.now - timedelta(milliseconds=100),
        )
        changed_execution = PaperExecutionSimulator(
            original_execution.config,
            symbol_rules={"BTCUSDT": changed_rules},
        )
        same_book_fill = changed_execution.simulate_market_order(
            book=entry_args["book"],
            side="BUY",
            quantity=original_payload["executable_qty"],
            now=self.now,
        )
        self.assertTrue(same_book_fill.accepted, same_book_fill.reason)
        self.assertEqual(same_book_fill.filled_qty, Decimal(original_payload["qty"]))
        self.assertEqual(
            same_book_fill.average_price, Decimal(original_payload["entry_price"])
        )
        self.assertEqual(same_book_fill.fee_usdt, Decimal(original_payload["entry_fee"]))

        changed_engine = PaperTradingEngine(
            ledger, RiskGovernor(risk_config), changed_execution
        )
        retry = changed_engine.open_position(**entry_args)
        self.assertFalse(retry.accepted)
        self.assertEqual(retry.reason, "EVENT_ID_CONFLICT")
        self.assertTrue(ledger.verify_integrity())

    def test_fee_configuration_change_conflicts_with_recorded_entry_and_close_retries(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        entry_args = dict(
            event_id="fee-config-entry",
            position_id="fee-config-position",
            book=self.make_book(captured_at=self.now - timedelta(milliseconds=100)),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            requested_notional="100",
            at=self.now,
        )
        opened = engine.open_position(**entry_args)
        self.assertTrue(opened.accepted, opened.reason)

        close_at = self.now + timedelta(seconds=1)
        close_args = dict(
            event_id="fee-config-close",
            position_id="fee-config-position",
            book=self.make_book(captured_at=close_at - timedelta(milliseconds=100)),
            mark_prices={"BTCUSDT": "100"},
            at=close_at,
        )
        closed = engine.close_position(**close_args)
        self.assertTrue(closed.accepted, closed.reason)
        before = ledger.snapshot({})
        event_count = len(ledger.events())

        changed_execution = PaperExecutionSimulator(
            replace(self.execution.config, taker_fee_rate="0.001")
        )
        changed_engine = PaperTradingEngine(
            ledger, RiskGovernor(), changed_execution
        )
        entry_retry = changed_engine.open_position(**entry_args)
        self.assertFalse(entry_retry.accepted)
        self.assertEqual(entry_retry.reason, "EVENT_ID_CONFLICT")
        close_retry = changed_engine.close_position(**close_args)
        self.assertFalse(close_retry.accepted)
        self.assertEqual(close_retry.reason, "EVENT_ID_CONFLICT")

        after = ledger.snapshot({})
        self.assertEqual(len(ledger.events()), event_count)
        for field in ("cash", "realized_net_pnl", "total_fees", "equity", "total_pnl"):
            self.assertEqual(after[field], before[field])
        self.assertTrue(ledger.verify_integrity())

    def test_engine_rejects_invalid_components_instead_of_silently_using_defaults(self):
        ledger = self.make_ledger("100")
        with self.assertRaisesRegex(TypeError, "risk_governor must be a RiskGovernor"):
            PaperTradingEngine(ledger, risk_governor={})
        with self.assertRaisesRegex(TypeError, "execution must be a PaperExecutionSimulator"):
            PaperTradingEngine(ledger, execution={})
        self.assertIsInstance(PaperTradingEngine(ledger).risk, RiskGovernor)

    def test_close_retry_conflicts_when_unused_orderbook_depth_changes(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="close-full-book-open",
            position_id="close-full-book-position",
            symbol="BTCUSDT", side="LONG", qty="1",
            entry_price="100", entry_fee="0", stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        original_book = self.make_book(
            bids=[("99.95", "20"), ("99.90", "10")],
            asks=[("100.05", "20"), ("100.10", "10")],
        )
        args = dict(
            event_id="close-full-book-context",
            position_id="close-full-book-position",
            book=original_book,
            mark_prices={"BTCUSDT": "100"},
            at=self.now,
        )
        first = engine.close_position(**args)
        self.assertTrue(first.accepted, first.reason)
        event = ledger.get_event("close-full-book-context")
        market_snapshot = event["payload"]["execution_context"]["market_snapshot"]
        self.assertEqual(len(market_snapshot["bids"]), 2)
        self.assertEqual(len(market_snapshot["asks"]), 2)
        changed_book = self.make_book(
            bids=[("99.95", "20"), ("99.85", "50")],
            asks=[("100.05", "20"), ("100.15", "50")],
        )
        retry = engine.close_position(**{**args, "book": changed_book})
        self.assertFalse(retry.accepted)
        self.assertEqual(retry.reason, "EVENT_ID_CONFLICT")
        self.assertEqual(ledger.snapshot({"BTCUSDT": "100"})["open_position_count"], 0)
        self.assertTrue(ledger.verify_integrity())

    def test_close_retry_is_idempotent_after_position_is_closed(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-open",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.01",
            stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        close_args = dict(
            event_id="close-idempotency-key",
            position_id="position-1",
            book=self.make_book(),
            mark_prices={"BTCUSDT": "100"},
            at=self.now,
        )
        first = engine.close_position(**close_args)
        self.assertTrue(first.accepted, first.reason)
        retry = engine.close_position(**close_args)
        self.assertTrue(retry.accepted)
        self.assertEqual(retry.reason, "ALREADY_RECORDED")
        self.assertEqual(ledger.snapshot({})["open_position_count"], 0)
        self.assertTrue(ledger.verify_integrity())

    def test_close_retry_with_changed_timestamp_conflicts(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-open-close-time",
            position_id="position-close-time",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.01",
            stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        args = dict(
            event_id="close-timestamp-conflict",
            position_id="position-close-time",
            book=self.make_book(),
            mark_prices={"BTCUSDT": "100"},
            at=self.now,
        )
        first = engine.close_position(**args)
        self.assertTrue(first.accepted, first.reason)
        retry = engine.close_position(**{
            **args,
            "book": self.make_book(captured_at=self.now + timedelta(milliseconds=500)),
            "at": self.now + timedelta(milliseconds=500),
        })
        self.assertFalse(retry.accepted)
        self.assertEqual(retry.reason, "EVENT_ID_CONFLICT")
        self.assertEqual(ledger.snapshot({})["open_position_count"], 0)
        self.assertTrue(ledger.verify_integrity())

    def test_close_event_id_reuse_with_different_execution_price_conflicts(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-open-price",
            position_id="position-price",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.01",
            stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        first = engine.close_position(
            event_id="close-price-conflict",
            position_id="position-price",
            book=self.make_book(),
            mark_prices={"BTCUSDT": "100"},
            at=self.now,
        )
        self.assertTrue(first.accepted, first.reason)
        changed_book = self.make_book(
            bids=[("99.90", "10")],
            asks=[("100.00", "10")],
            mark="99.95",
        )
        retry = engine.close_position(
            event_id="close-price-conflict",
            position_id="position-price",
            book=changed_book,
            mark_prices={"BTCUSDT": "100"},
            at=self.now,
        )
        self.assertFalse(retry.accepted)
        self.assertEqual(retry.reason, "EVENT_ID_CONFLICT")
        self.assertEqual(ledger.snapshot({})["open_position_count"], 0)
        self.assertTrue(ledger.verify_integrity())

    def test_close_event_id_reuse_with_different_explicit_quantity_conflicts(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-open",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.01",
            stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        close_args = dict(
            event_id="close-quantity-conflict",
            position_id="position-1",
            book=self.make_book(),
            mark_prices={"BTCUSDT": "100"},
            at=self.now,
        )
        first = engine.close_position(**close_args)
        self.assertTrue(first.accepted, first.reason)
        conflict = engine.close_position(**close_args, quantity="0.5")
        self.assertFalse(conflict.accepted)
        self.assertEqual(conflict.reason, "EVENT_ID_CONFLICT")
        self.assertEqual(ledger.snapshot({})["open_position_count"], 0)
        self.assertTrue(ledger.verify_integrity())

    def test_exit_book_must_match_position_symbol(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="existing-open",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.01",
            stop_price="98",
            occurred_at=self.now.isoformat(),
        )
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        result = engine.close_position(
            event_id="close-wrong-book",
            position_id="position-1",
            book=self.make_book(symbol="ETHUSDT"),
            mark_prices={"BTCUSDT": "100"},
            at=self.now,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "ORDER_BOOK_SYMBOL_MISMATCH")
        self.assertEqual(ledger.snapshot({"BTCUSDT": "100"})["open_position_count"], 1)

    def test_concurrent_entries_across_engine_instances_share_portfolio_risk_lock(self):
        ledger = self.make_ledger("100")
        config = RiskConfig(
            initial_balance="100",
            risk_per_trade_pct="0.0035",
            max_portfolio_stop_risk_pct="0.0035",
            max_daily_loss_pct="0.50",
            emergency_drawdown_pct="0.50",
        )
        engines = [
            PaperTradingEngine(ledger, RiskGovernor(config), self.execution)
            for _ in range(2)
        ]
        start = threading.Barrier(2)

        def submit(index):
            start.wait()
            return engines[index].open_position(
                event_id=f"cross-engine-entry-{index}",
                position_id=f"cross-engine-position-{index}",
                book=self.make_book(),
                side="LONG",
                stop_price="98",
                market_data_fresh=True,
                requested_notional="100",
                at=self.now,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, range(2)))
        accepted = [result for result in results if result.accepted]
        snapshot = ledger.snapshot({"BTCUSDT": "100"})
        total_stop_risk = sum(
            (
                Decimal(position["stop_risk_usdt"])
                + Decimal(position["remaining_entry_fee"])
                + Decimal(position["stop_price"])
                * Decimal(position["remaining_qty"])
                * self.execution.config.taker_fee_rate
                for position in snapshot["open_positions"]
            ),
            Decimal("0"),
        )
        self.assertEqual(len(accepted), 1)
        self.assertEqual(snapshot["open_position_count"], 1)
        self.assertLessEqual(total_stop_risk, Decimal("0.35"))
        self.assertTrue(ledger.verify_integrity())

    def test_concurrent_entries_cannot_exceed_portfolio_stop_risk_budget(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        book = self.make_book()

        def submit(index):
            return engine.open_position(
                event_id=f"concurrent-entry-{index}",
                position_id=f"concurrent-position-{index}",
                book=book,
                side="LONG",
                stop_price="98",
                market_data_fresh=True,
                requested_notional="100",
                at=self.now,
            )

        with ThreadPoolExecutor(max_workers=20) as pool:
            results = list(pool.map(submit, range(20)))

        accepted = [result for result in results if result.accepted]
        snapshot = ledger.snapshot({"BTCUSDT": "100"})
        total_stop_risk = sum(
            [
                Decimal(position["stop_risk_usdt"])
                + Decimal(position["remaining_entry_fee"])
                + Decimal(position["stop_price"])
                  * Decimal(position["remaining_qty"])
                  * self.execution.config.taker_fee_rate
                for position in snapshot["open_positions"]
            ],
            Decimal("0"),
        )
        self.assertGreater(len(accepted), 0)
        self.assertLessEqual(total_stop_risk, Decimal("5"))
        self.assertEqual(snapshot["open_position_count"], len(accepted))
        self.assertTrue(ledger.verify_integrity())

    def test_engine_persists_latest_risk_timestamp_for_restart(self):
        ledger = self.make_ledger("100")
        engine = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        engine.mark_to_market({}, market_data_fresh=True, at=self.now)
        newest = self.now + timedelta(seconds=1)
        engine.mark_to_market({}, market_data_fresh=True, at=newest)
        persisted = ledger.latest_risk_state()
        self.assertEqual(
            persisted["last_update_at"],
            newest.isoformat(timespec="microseconds").replace("+00:00", "Z"),
        )

        restarted = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        stale = restarted.risk.update_equity(
            "120", at=self.now + timedelta(milliseconds=500)
        )
        self.assertEqual(stale.current_equity, Decimal("100"))
        self.assertEqual(stale.peak_equity, Decimal("100"))
        self.assertTrue(ledger.verify_integrity())

    def test_emergency_risk_latch_is_restored_by_engine_restart(self):
        ledger = self.make_ledger("100")
        first = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        first.risk.update_equity(
            "85",
            at=self.now,
        )
        first._persist_risk_state_if_changed()

        restarted = PaperTradingEngine(ledger, RiskGovernor(), self.execution)
        self.assertTrue(restarted.risk.emergency_stop_latched)
        result = restarted.open_position(
            event_id="blocked-entry",
            position_id="position-1",
            book=self.make_book(),
            side="LONG",
            stop_price="98",
            market_data_fresh=True,
            at=self.now,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "EMERGENCY_STOP_LATCHED")


def DecimalValue(value):
    from decimal import Decimal
    return Decimal(str(value))


if __name__ == "__main__":
    unittest.main(verbosity=2)
