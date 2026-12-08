"""Tests for the v10 append-only accounting ledger."""
import hashlib
from concurrent.futures import ThreadPoolExecutor
import threading
import json
import os
import sqlite3
import tempfile
import unittest
from decimal import Decimal

from elite_trader_v10.accounting import (
    AccountingLedger,
    LedgerIntegrityError,
    LedgerValidationError,
)
from elite_trader_v10.risk import RiskConfig, RiskGovernor
from datetime import datetime, timedelta, timezone


class AccountingLedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = os.path.join(self.temp.name, "accounting.sqlite3")

    def make_ledger(self, balance="1000"):
        ledger = AccountingLedger(self.path, "paper-account", balance)
        self.addCleanup(ledger.close)
        return ledger

    def rewrite_event_payload_and_rebuild_chain(self, ledger, event_id, mutate):
        events = ledger.events()
        with ledger._lock:
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_delete")
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_update")
            ledger._conn.execute("BEGIN IMMEDIATE")
            ledger._conn.execute("DELETE FROM ledger_events")
            for event in events:
                payload = dict(event["payload"])
                if event["event_id"] == event_id:
                    payload = mutate(payload)
                ledger._insert_event_locked(
                    event["event_id"], event["event_type"],
                    payload, event["occurred_at"],
                )
            ledger._conn.execute("COMMIT")

    def _symbol_execution_context(self, symbol):
        return {
            "model_version": "paper-depth-v1",
            "config": {
                "taker_fee_rate": "0.0005",
                "max_spread_bps": "25",
                "max_slippage_bps": "50",
                "max_book_age_ms": 2000,
                "assumed_latency_ms": 150,
                "depth_participation_rate": "0.25",
                "require_symbol_rules": True,
                "allow_order_chunking": False,
                "max_symbol_rules_age_seconds": "86400",
            },
            "symbol_rules": {
                "symbol": symbol,
                "status": "TRADING",
                "price_tick_size": "0.05",
                "min_price": "0",
                "max_price": "0",
                "market_min_qty": "0.1",
                "market_max_qty": "10",
                "market_step_size": "0.1",
                "min_notional": "5",
            },
        }

    def _book_execution_context(
        self, symbol, captured_at="2026-12-06T16:00:00.000000Z"
    ):
        context = self._symbol_execution_context(symbol)
        context["model_version"] = "paper-depth-v2"
        context["market_snapshot"] = {
            "symbol": symbol,
            "captured_at": captured_at,
            "mark_price": "100",
            "bids": [{"price": "99.95", "quantity": "20"}],
            "asks": [{"price": "100.05", "quantity": "20"}],
        }
        return context
    def _execution_order_fill(self, side, quantity="1", price=None):
        qty = Decimal(quantity)
        price = Decimal(price) if price is not None else (
            Decimal("100.05") if side == "BUY" else Decimal("99.95")
        )
        notional = price * qty
        fee = notional * Decimal("0.0005")
        return [{
            "requested_qty": format(qty, "f"),
            "filled_qty": format(qty, "f"),
            "unfilled_qty": "0",
            "average_price": format(price, "f"),
            "notional_usdt": format(notional, "f"),
            "fee_usdt": format(fee, "f"),
            "status": "FILLED",
            "fills": [{"price": format(price, "f"), "quantity": format(qty, "f")}],
        }]
    @staticmethod
    def _context_fingerprint(context):
        return hashlib.sha256(
            json.dumps(context, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    def test_concurrent_initialization_of_same_new_account_is_serialized(self):
        path = os.path.join(self.temp.name, "concurrent-account-init.sqlite3")
        worker_count = 8
        barrier = threading.Barrier(worker_count)

        def open_and_verify():
            barrier.wait(timeout=5)
            ledger = AccountingLedger(path, "concurrent-paper-account", "250")
            try:
                self.assertTrue(ledger.verify_integrity())
                snapshot = ledger.snapshot({})
                return snapshot["cash"], snapshot["initial_balance"]
            finally:
                ledger.close()

        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            results = tuple(pool.map(lambda _: open_and_verify(), range(worker_count)))
        self.assertEqual(results, (("250", "250"),) * worker_count)

    def test_executable_quantities_are_persisted_and_replayed(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="executable-open",
            position_id="executable-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="0.7",
            entry_price="100",
            entry_fee="0.07",
            stop_price="98",
            requested_qty="1.29",
            executable_qty="1.2",
            execution_chunks=("0.9", "0.3"),
            requested_notional="129",
        )
        opened = ledger.get_event("executable-open")["payload"]
        self.assertEqual(opened["requested_qty"], "1.29")
        self.assertEqual(opened["executable_qty"], "1.2")
        self.assertEqual(opened["execution_chunks"], ["0.9", "0.3"])
        self.assertEqual(opened["unfilled_qty"], "0.59")

        ledger.record_position_close(
            event_id="executable-close",
            position_id="executable-position",
            qty="0.3",
            exit_price="101",
            exit_fee="0.015",
            requested_qty="0.7",
            executable_qty="0.7",
            execution_chunks=("0.4", "0.3"),
            close_all=True,
        )
        closed = ledger.get_event("executable-close")["payload"]
        self.assertEqual(closed["requested_qty"], "0.7")
        self.assertEqual(closed["executable_qty"], "0.7")
        self.assertEqual(closed["execution_chunks"], ["0.4", "0.3"])
        self.assertEqual(closed["unfilled_qty"], "0.4")
        self.assertTrue(ledger.verify_integrity())

    def test_event_id_reuse_with_different_chunk_plan_is_rejected(self):
        ledger = self.make_ledger("100")
        open_args = dict(
            event_id="same-chunk-plan-open",
            position_id="same-chunk-plan-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1.4",
            entry_price="100",
            entry_fee="0",
            stop_price="98",
            requested_qty="1.4",
            executable_qty="1.4",
            execution_chunks=("0.7", "0.7"),
        )
        self.assertTrue(ledger.record_position_open(**open_args))
        with self.assertRaisesRegex(
            LedgerValidationError, "event_id was reused with different event content"
        ):
            ledger.record_position_open(
                **{**open_args, "execution_chunks": ("1.0", "0.4")}
            )

        close_args = dict(
            event_id="same-chunk-plan-close",
            position_id="same-chunk-plan-position",
            qty="1.4",
            exit_price="100",
            exit_fee="0",
            requested_qty="1.4",
            executable_qty="1.4",
            execution_chunks=("0.7", "0.7"),
            close_all=True,
        )
        self.assertTrue(ledger.record_position_close(**close_args))
        with self.assertRaisesRegex(
            LedgerValidationError, "event_id was reused with different event content"
        ):
            ledger.record_position_close(
                **{**close_args, "execution_chunks": ("1.0", "0.4")}
            )
        self.assertTrue(ledger.verify_integrity())

    def test_legacy_open_event_without_execution_chunks_replays_as_single_chunk(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="legacy-single-chunk-open",
            position_id="legacy-single-chunk-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0",
            stop_price="98",
            requested_qty="1.2",
            executable_qty="1.1",
        )
        event = ledger.get_event("legacy-single-chunk-open")
        legacy_payload = dict(event["payload"])
        legacy_payload.pop("execution_chunks", None)
        with ledger._lock:
            # Simulate a historical pre-chunk-metadata database for this migration test.
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_delete")
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_update")
            ledger._conn.execute("BEGIN IMMEDIATE")
            ledger._conn.execute(
                "DELETE FROM ledger_events WHERE event_id = ?",
                ("legacy-single-chunk-open",),
            )
            ledger._insert_event_locked(
                "legacy-single-chunk-open",
                "POSITION_OPENED",
                legacy_payload,
                event["occurred_at"],
            )
            ledger._conn.execute("COMMIT")
        self.assertTrue(ledger.verify_integrity())

    def test_legacy_close_event_without_execution_chunks_replays_as_single_chunk(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="legacy-close-source-open",
            position_id="legacy-close-source-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0",
            stop_price="98",
        )
        ledger.record_position_close(
            event_id="legacy-close-source-close",
            position_id="legacy-close-source-position",
            qty="1",
            exit_price="101",
            exit_fee="0",
            requested_qty="1",
            executable_qty="1",
            close_all=True,
        )
        event = ledger.get_event("legacy-close-source-close")
        legacy_payload = dict(event["payload"])
        legacy_payload.pop("execution_chunks", None)
        with ledger._lock:
            # Simulate a historical pre-chunk-metadata database for this migration test.
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_delete")
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_update")
            ledger._conn.execute("BEGIN IMMEDIATE")
            ledger._conn.execute(
                "DELETE FROM ledger_events WHERE event_id = ?",
                ("legacy-close-source-close",),
            )
            ledger._insert_event_locked(
                "legacy-close-source-close",
                "POSITION_CLOSED",
                legacy_payload,
                event["occurred_at"],
            )
            ledger._conn.execute("COMMIT")
        self.assertTrue(ledger.verify_integrity())

    def test_replay_rejects_per_order_fee_that_does_not_match_aggregate(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="order-fill-replay-source",
            position_id="order-fill-replay-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.1",
            stop_price="98",
            requested_qty="1",
            executable_qty="1",
            execution_chunks=("1",),
            execution_order_fills=[{
                "requested_qty": "1",
                "filled_qty": "1",
                "unfilled_qty": "0",
                "average_price": "100",
                "notional_usdt": "100",
                "fee_usdt": "0.1",
                "status": "FILLED",
                "fills": [{"price": "100", "quantity": "1"}],
            }],
        )
        event = ledger.get_event("order-fill-replay-source")
        invalid_payload = dict(event["payload"])
        invalid_order = dict(invalid_payload["execution_order_fills"][0])
        invalid_order["fee_usdt"] = "0.2"
        invalid_payload["execution_order_fills"] = [invalid_order]
        with ledger._lock:
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_delete")
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_update")
            ledger._conn.execute("BEGIN IMMEDIATE")
            ledger._conn.execute(
                "DELETE FROM ledger_events WHERE event_id = ?",
                ("order-fill-replay-source",),
            )
            ledger._insert_event_locked(
                "order-fill-replay-source",
                "POSITION_OPENED",
                invalid_payload,
                event["occurred_at"],
            )
            ledger._conn.execute("COMMIT")
        with self.assertRaisesRegex(
            LedgerIntegrityError,
            "execution_order_fills do not reconcile with aggregate quantity and fee",
        ):
            ledger.verify_integrity()

    def test_replay_rejects_tampered_per_order_fill_quantity_slice(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="order-slice-replay-source",
            position_id="order-slice-replay-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.1",
            stop_price="98",
            requested_qty="1",
            executable_qty="1",
            execution_chunks=("1",),
            execution_order_fills=[{
                "requested_qty": "1",
                "filled_qty": "1",
                "unfilled_qty": "0",
                "average_price": "100",
                "notional_usdt": "100",
                "fee_usdt": "0.1",
                "status": "FILLED",
                "fills": [{"price": "100", "quantity": "1"}],
            }],
        )
        event = ledger.get_event("order-slice-replay-source")
        invalid_payload = dict(event["payload"])
        invalid_order = dict(invalid_payload["execution_order_fills"][0])
        invalid_order["fills"] = [
            {"price": "100", "quantity": "0.9"}
        ]
        invalid_payload["execution_order_fills"] = [invalid_order]
        with ledger._lock:
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_delete")
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_update")
            ledger._conn.execute("BEGIN IMMEDIATE")
            ledger._conn.execute(
                "DELETE FROM ledger_events WHERE event_id = ?",
                ("order-slice-replay-source",),
            )
            ledger._insert_event_locked(
                "order-slice-replay-source",
                "POSITION_OPENED",
                invalid_payload,
                event["occurred_at"],
            )
            ledger._conn.execute("COMMIT")
        with self.assertRaisesRegex(
            LedgerIntegrityError,
            "execution_order_fills slices do not reconcile with order totals",
        ):
            ledger.verify_integrity()

    def test_replay_rejects_tampered_per_order_fill_price_slice(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="order-price-slice-replay-source",
            position_id="order-price-slice-replay-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.1",
            stop_price="98",
            requested_qty="1",
            executable_qty="1",
            execution_chunks=("1",),
            execution_order_fills=[{
                "requested_qty": "1",
                "filled_qty": "1",
                "unfilled_qty": "0",
                "average_price": "100",
                "notional_usdt": "100",
                "fee_usdt": "0.1",
                "status": "FILLED",
                "fills": [{"price": "100", "quantity": "1"}],
            }],
        )
        event = ledger.get_event("order-price-slice-replay-source")
        invalid_payload = dict(event["payload"])
        invalid_order = dict(invalid_payload["execution_order_fills"][0])
        invalid_order["fills"] = [
            {"price": "101", "quantity": "1"}
        ]
        invalid_payload["execution_order_fills"] = [invalid_order]
        with ledger._lock:
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_delete")
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_update")
            ledger._conn.execute("BEGIN IMMEDIATE")
            ledger._conn.execute(
                "DELETE FROM ledger_events WHERE event_id = ?",
                ("order-price-slice-replay-source",),
            )
            ledger._insert_event_locked(
                "order-price-slice-replay-source",
                "POSITION_OPENED",
                invalid_payload,
                event["occurred_at"],
            )
            ledger._conn.execute("COMMIT")
        with self.assertRaisesRegex(
            LedgerIntegrityError,
            "execution_order_fills slices do not reconcile with order totals",
        ):
            ledger.verify_integrity()

    def test_replay_rejects_unknown_per_order_fill_fields(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="unknown-order-field-source",
            position_id="unknown-order-field-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.1",
            stop_price="98",
            requested_qty="1",
            executable_qty="1",
            execution_chunks=("1",),
            execution_order_fills=[{
                "requested_qty": "1",
                "filled_qty": "1",
                "unfilled_qty": "0",
                "average_price": "100",
                "notional_usdt": "100",
                "fee_usdt": "0.1",
                "status": "FILLED",
                "fills": [{"price": "100", "quantity": "1"}],
            }],
        )
        event = ledger.get_event("unknown-order-field-source")
        invalid_payload = dict(event["payload"])
        invalid_order = dict(invalid_payload["execution_order_fills"][0])
        invalid_order["unreviewed_metadata"] = "unexpected"
        invalid_payload["execution_order_fills"] = [invalid_order]
        with ledger._lock:
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_delete")
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_update")
            ledger._conn.execute("BEGIN IMMEDIATE")
            ledger._conn.execute(
                "DELETE FROM ledger_events WHERE event_id = ?",
                ("unknown-order-field-source",),
            )
            ledger._insert_event_locked(
                "unknown-order-field-source",
                "POSITION_OPENED",
                invalid_payload,
                event["occurred_at"],
            )
            ledger._conn.execute("COMMIT")
        with self.assertRaisesRegex(
            LedgerIntegrityError,
            "execution_order_fills entries contain unknown or missing fields",
        ):
            ledger.verify_integrity()

    def test_replay_rejects_unknown_per_order_fill_slice_fields(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="unknown-slice-field-source",
            position_id="unknown-slice-field-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.1",
            stop_price="98",
            requested_qty="1",
            executable_qty="1",
            execution_chunks=("1",),
            execution_order_fills=[{
                "requested_qty": "1",
                "filled_qty": "1",
                "unfilled_qty": "0",
                "average_price": "100",
                "notional_usdt": "100",
                "fee_usdt": "0.1",
                "status": "FILLED",
                "fills": [{"price": "100", "quantity": "1"}],
            }],
        )
        event = ledger.get_event("unknown-slice-field-source")
        invalid_payload = dict(event["payload"])
        invalid_order = dict(invalid_payload["execution_order_fills"][0])
        invalid_order["fills"] = [{
            "price": "100", "quantity": "1", "source": "unexpected"
        }]
        invalid_payload["execution_order_fills"] = [invalid_order]
        with ledger._lock:
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_delete")
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_update")
            ledger._conn.execute("BEGIN IMMEDIATE")
            ledger._conn.execute(
                "DELETE FROM ledger_events WHERE event_id = ?",
                ("unknown-slice-field-source",),
            )
            ledger._insert_event_locked(
                "unknown-slice-field-source",
                "POSITION_OPENED",
                invalid_payload,
                event["occurred_at"],
            )
            ledger._conn.execute("COMMIT")
        with self.assertRaisesRegex(
            LedgerIntegrityError,
            "execution_order_fills fill slices contain unknown or missing fields",
        ):
            ledger.verify_integrity()

    def test_replay_rejects_per_order_fee_distribution_with_inconsistent_rate(self):
        ledger = self.make_ledger("1000")
        ledger.record_position_open(
            event_id="fee-rate-allocation-source",
            position_id="fee-rate-allocation-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="2",
            entry_price="100",
            entry_fee="0.1",
            stop_price="98",
            requested_qty="2",
            executable_qty="2",
            execution_chunks=("1", "1"),
            execution_order_fills=[
                {
                    "requested_qty": "1",
                    "filled_qty": "1",
                    "unfilled_qty": "0",
                    "average_price": "100",
                    "notional_usdt": "100",
                    "fee_usdt": "0.05",
                    "status": "FILLED",
                    "fills": [{"price": "100", "quantity": "1"}],
                },
                {
                    "requested_qty": "1",
                    "filled_qty": "1",
                    "unfilled_qty": "0",
                    "average_price": "100",
                    "notional_usdt": "100",
                    "fee_usdt": "0.05",
                    "status": "FILLED",
                    "fills": [{"price": "100", "quantity": "1"}],
                },
            ],
        )
        event = ledger.get_event("fee-rate-allocation-source")
        invalid_payload = dict(event["payload"])
        invalid_orders = [
            dict(order) for order in invalid_payload["execution_order_fills"]
        ]
        invalid_orders[0]["fee_usdt"] = "0.09"
        invalid_orders[1]["fee_usdt"] = "0.01"
        invalid_payload["execution_order_fills"] = invalid_orders
        with ledger._lock:
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_delete")
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_update")
            ledger._conn.execute("BEGIN IMMEDIATE")
            ledger._conn.execute(
                "DELETE FROM ledger_events WHERE event_id = ?",
                ("fee-rate-allocation-source",),
            )
            ledger._insert_event_locked(
                "fee-rate-allocation-source",
                "POSITION_OPENED",
                invalid_payload,
                event["occurred_at"],
            )
            ledger._conn.execute("COMMIT")
        with self.assertRaisesRegex(
            LedgerIntegrityError,
            "execution_order_fills fees do not follow a consistent fee rate",
        ):
            ledger.verify_integrity()

    def test_execution_context_fingerprint_is_validated_on_write_and_replay(self):
        ledger = self.make_ledger("100")
        open_args = dict(
            event_id="execution-context-fingerprint-source",
            position_id="execution-context-fingerprint-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.1",
            stop_price="98",
        )
        with self.assertRaisesRegex(
            LedgerValidationError,
            "execution_context_fingerprint must be a lowercase SHA-256 hex digest",
        ):
            ledger.record_position_open(
                **open_args, execution_context_fingerprint="not-a-fingerprint"
            )

        execution_context = {
            "model_version": "paper-depth-v1",
            "config": {
                "taker_fee_rate": "0.0005",
                "max_spread_bps": "25",
                "max_slippage_bps": "50",
                "max_book_age_ms": 2000,
                "assumed_latency_ms": 150,
                "depth_participation_rate": "0.25",
                "require_symbol_rules": False,
                "allow_order_chunking": False,
                "max_symbol_rules_age_seconds": "86400",
            },
            "symbol_rules": None,
        }
        execution_context_fingerprint = hashlib.sha256(
            json.dumps(
                execution_context, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        ).hexdigest()
        ledger.record_position_open(
            **open_args,
            execution_context=execution_context,
            execution_context_fingerprint=execution_context_fingerprint,
        )
        event = ledger.get_event("execution-context-fingerprint-source")
        invalid_payload = dict(event["payload"])
        invalid_payload["execution_context_fingerprint"] = "A" * 64
        with ledger._lock:
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_delete")
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_update")
            ledger._conn.execute("BEGIN IMMEDIATE")
            ledger._conn.execute(
                "DELETE FROM ledger_events WHERE event_id = ?",
                ("execution-context-fingerprint-source",),
            )
            ledger._insert_event_locked(
                "execution-context-fingerprint-source",
                "POSITION_OPENED",
                invalid_payload,
                event["occurred_at"],
            )
            ledger._conn.execute("COMMIT")
        with self.assertRaisesRegex(
            LedgerIntegrityError,
            "execution_context_fingerprint must be a lowercase SHA-256 hex digest",
        ):
            ledger.verify_integrity()

    def test_replay_rejects_execution_context_snapshot_fingerprint_mismatch(self):
        path = os.path.join(self.temp.name, "context-mismatch.sqlite3")
        ledger = AccountingLedger(path, "context-mismatch-account", "100")
        self.addCleanup(ledger.close)
        context = {
            "model_version": "paper-depth-v1",
            "config": {
                "taker_fee_rate": "0.0005",
                "max_spread_bps": "25",
                "max_slippage_bps": "50",
                "max_book_age_ms": 2000,
                "assumed_latency_ms": 150,
                "depth_participation_rate": "0.25",
                "require_symbol_rules": False,
                "allow_order_chunking": False,
                "max_symbol_rules_age_seconds": "86400",
            },
            "symbol_rules": None,
        }
        fingerprint = hashlib.sha256(
            json.dumps(context, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        ledger.record_position_open(
            event_id="context-mismatch-open",
            position_id="context-mismatch-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0",
            stop_price="98",
            execution_context=context,
            execution_context_fingerprint=fingerprint,
        )
        event = ledger.get_event("context-mismatch-open")
        invalid_payload = dict(event["payload"])
        changed_context = dict(invalid_payload["execution_context"])
        changed_config = dict(changed_context["config"])
        changed_config["max_spread_bps"] = "30"
        changed_context["config"] = changed_config
        invalid_payload["execution_context"] = changed_context
        with ledger._lock:
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_delete")
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_update")
            ledger._conn.execute("BEGIN IMMEDIATE")
            ledger._conn.execute(
                "DELETE FROM ledger_events WHERE event_id = ?",
                ("context-mismatch-open",),
            )
            ledger._insert_event_locked(
                "context-mismatch-open",
                "POSITION_OPENED",
                invalid_payload,
                event["occurred_at"],
            )
            ledger._conn.execute("COMMIT")
        with self.assertRaisesRegex(
            LedgerIntegrityError,
            "execution_context_fingerprint does not match execution_context",
        ):
            ledger.verify_integrity()

    def test_execution_context_symbol_rules_must_match_open_and_close_position_symbols(self):
        ledger = self.make_ledger("100")
        eth_context = self._symbol_execution_context("ETHUSDT")
        with self.assertRaisesRegex(
            LedgerValidationError, "symbol rules do not match event symbol"
        ):
            ledger.record_position_open(
                event_id="context-open-symbol-mismatch",
                position_id="context-open-symbol-mismatch-position",
                symbol="BTCUSDT",
                side="LONG",
                qty="1",
                entry_price="100",
                entry_fee="0",
                stop_price="98",
                execution_context=eth_context,
                execution_context_fingerprint=self._context_fingerprint(eth_context),
            )

        ledger.record_position_open(
            event_id="context-close-symbol-source",
            position_id="context-close-symbol-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0",
            stop_price="98",
        )
        with self.assertRaisesRegex(
            LedgerValidationError, "symbol rules do not match event symbol"
        ):
            ledger.record_position_close(
                event_id="context-close-symbol-mismatch",
                position_id="context-close-symbol-position",
                qty="1",
                exit_price="101",
                exit_fee="0",
                execution_context=eth_context,
                execution_context_fingerprint=self._context_fingerprint(eth_context),
                close_all=True,
            )
        self.assertTrue(ledger.verify_integrity())

    def test_replay_rejects_entry_execution_context_symbol_mismatch_even_with_valid_fingerprint(self):
        ledger = self.make_ledger("100")
        context = self._symbol_execution_context("BTCUSDT")
        ledger.record_position_open(
            event_id="context-entry-symbol-replay",
            position_id="context-entry-symbol-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0",
            stop_price="98",
            execution_context=context,
            execution_context_fingerprint=self._context_fingerprint(context),
        )
        event = ledger.get_event("context-entry-symbol-replay")
        payload = dict(event["payload"])
        changed_context = dict(payload["execution_context"])
        changed_rules = dict(changed_context["symbol_rules"])
        changed_rules["symbol"] = "ETHUSDT"
        changed_context["symbol_rules"] = changed_rules
        payload["execution_context"] = changed_context
        payload["execution_context_fingerprint"] = self._context_fingerprint(changed_context)
        with ledger._lock:
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_delete")
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_update")
            ledger._conn.execute("BEGIN IMMEDIATE")
            ledger._conn.execute(
                "DELETE FROM ledger_events WHERE event_id = ?",
                ("context-entry-symbol-replay",),
            )
            ledger._insert_event_locked(
                "context-entry-symbol-replay",
                "POSITION_OPENED",
                payload,
                event["occurred_at"],
            )
            ledger._conn.execute("COMMIT")
        with self.assertRaisesRegex(
            LedgerIntegrityError, "symbol rules do not match event symbol"
        ):
            ledger.verify_integrity()

    def test_replay_rejects_close_execution_context_symbol_mismatch_even_with_valid_fingerprint(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="context-close-symbol-replay-open",
            position_id="context-close-symbol-replay-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0",
            stop_price="98",
        )
        context = self._symbol_execution_context("BTCUSDT")
        ledger.record_position_close(
            event_id="context-close-symbol-replay-close",
            position_id="context-close-symbol-replay-position",
            qty="1",
            exit_price="101",
            exit_fee="0",
            execution_context=context,
            execution_context_fingerprint=self._context_fingerprint(context),
            close_all=True,
        )
        event = ledger.get_event("context-close-symbol-replay-close")
        payload = dict(event["payload"])
        changed_context = dict(payload["execution_context"])
        changed_rules = dict(changed_context["symbol_rules"])
        changed_rules["symbol"] = "ETHUSDT"
        changed_context["symbol_rules"] = changed_rules
        payload["execution_context"] = changed_context
        payload["execution_context_fingerprint"] = self._context_fingerprint(changed_context)
        with ledger._lock:
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_delete")
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_update")
            ledger._conn.execute("BEGIN IMMEDIATE")
            ledger._conn.execute(
                "DELETE FROM ledger_events WHERE event_id = ?",
                ("context-close-symbol-replay-close",),
            )
            ledger._insert_event_locked(
                "context-close-symbol-replay-close",
                "POSITION_CLOSED",
                payload,
                event["occurred_at"],
            )
            ledger._conn.execute("COMMIT")
        with self.assertRaisesRegex(
            LedgerIntegrityError, "symbol rules do not match event symbol"
        ):
            ledger.verify_integrity()

    def test_execution_context_rejects_invalid_config_and_symbol_rule_values(self):
        ledger = self.make_ledger("100")
        config = {
            "taker_fee_rate": "0.0005",
            "max_spread_bps": "25",
            "max_slippage_bps": "50",
            "max_book_age_ms": 2000,
            "assumed_latency_ms": 150,
            "depth_participation_rate": "0.25",
            "require_symbol_rules": False,
            "allow_order_chunking": False,
            "max_symbol_rules_age_seconds": "86400",
        }
        base_args = dict(
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0",
            stop_price="98",
        )
        invalid_integer_context = {
            "model_version": "paper-depth-v1",
            "config": {**config, "max_book_age_ms": True},
            "symbol_rules": None,
        }
        with self.assertRaisesRegex(
            LedgerValidationError,
            "execution_context config max_book_age_ms has an invalid integer value",
        ):
            ledger.record_position_open(
                event_id="invalid-context-integer",
                position_id="invalid-context-integer-position",
                **base_args,
                execution_context=invalid_integer_context,
            )

        rules = {
            "symbol": "BTCUSDT",
            "status": "TRADING",
            "price_tick_size": "0.05",
            "min_price": "0",
            "max_price": "0",
            "market_min_qty": "0.1",
            "market_max_qty": "10",
            "market_step_size": "0",
            "min_notional": "5",
        }
        invalid_rules_context = {
            "model_version": "paper-depth-v1",
            "config": config,
            "symbol_rules": rules,
        }
        with self.assertRaisesRegex(
            LedgerValidationError,
            "execution_context symbol tick and market step must be positive",
        ):
            ledger.record_position_open(
                event_id="invalid-context-rules",
                position_id="invalid-context-rules-position",
                **base_args,
                execution_context=invalid_rules_context,
            )

        required_rules_context = {
            "model_version": "paper-depth-v1",
            "config": {**config, "require_symbol_rules": True},
            "symbol_rules": None,
        }
        with self.assertRaisesRegex(
            LedgerValidationError,
            "execution_context requires symbol rules but none are recorded",
        ):
            ledger.record_position_open(
                event_id="missing-context-rules",
                position_id="missing-context-rules-position",
                **base_args,
                execution_context=required_rules_context,
            )

    def test_replay_rejects_chunk_arrays_that_do_not_sum_to_executable_qty(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="valid-chunk-source",
            position_id="valid-chunk-source-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0",
            stop_price="98",
            requested_qty="1.2",
            executable_qty="1.1",
            execution_chunks=("0.6", "0.5"),
        )
        invalid_payload = dict(
            ledger.get_event("valid-chunk-source")["payload"]
        )
        invalid_payload["position_id"] = "invalid-chunk-replay-position"
        invalid_payload["execution_chunks"] = ["0.5", "0.5"]
        with ledger._lock:
            ledger._insert_event_locked(
                "invalid-chunk-replay",
                "POSITION_OPENED",
                invalid_payload,
                (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat(),
            )
        with self.assertRaisesRegex(
            LedgerIntegrityError, "execution_chunks must be positive and sum"
        ):
            ledger.verify_integrity()

    def test_executable_quantity_must_bound_actual_fill_and_requested_quantity(self):
        ledger = self.make_ledger("100")
        with self.assertRaisesRegex(LedgerValidationError, "execution_chunks must be positive"):
            ledger.record_position_open(
                event_id="bad-chunks-open",
                position_id="bad-chunks-position",
                symbol="BTCUSDT",
                side="LONG",
                qty="1",
                entry_price="100",
                requested_qty="1.2",
                executable_qty="1.1",
                execution_chunks=("0.5", "0.5"),
            )
        with self.assertRaisesRegex(LedgerValidationError, "executable_qty must be between"):
            ledger.record_position_open(
                event_id="bad-executable-open",
                position_id="bad-executable-position",
                symbol="BTCUSDT",
                side="LONG",
                qty="1",
                entry_price="100",
                requested_qty="1.2",
                executable_qty="0.9",
            )
        ledger.record_position_open(
            event_id="valid-executable-open",
            position_id="valid-executable-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            requested_qty="1.2",
            executable_qty="1.1",
        )
        with self.assertRaisesRegex(LedgerValidationError, "executable_qty must be between"):
            ledger.record_position_close(
                event_id="bad-executable-close",
                position_id="valid-executable-position",
                qty="0.5",
                exit_price="101",
                requested_qty="0.7",
                executable_qty="0.8",
            )
        self.assertTrue(ledger.verify_integrity())

    def test_partial_and_final_closes_reconcile_exactly(self):
        ledger = self.make_ledger("1000")
        ledger.record_position_open(
            event_id="open-1",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.1",
        )
        opened = ledger.snapshot({"BTCUSDT": "110"})
        self.assertEqual(opened["cash"], "999.9")
        self.assertEqual(opened["unrealized_net_pnl"], "9.9")
        self.assertEqual(opened["equity"], "1009.9")
        self.assertEqual(opened["total_pnl"], "9.9")

        ledger.record_position_close(
            event_id="close-partial-1",
            position_id="position-1",
            qty="0.5",
            exit_price="110",
            exit_fee="0.055",
        )
        partial = ledger.snapshot({"BTCUSDT": "120"})
        self.assertEqual(partial["realized_net_pnl"], "4.895")
        self.assertEqual(partial["unrealized_net_pnl"], "9.95")
        self.assertEqual(partial["equity"], "1014.845")

        ledger.record_position_close(
            event_id="close-final-1",
            position_id="position-1",
            qty="0.5",
            exit_price="120",
            exit_fee="0.06",
        )
        final = ledger.snapshot({})
        self.assertEqual(final["cash"], "1014.785")
        self.assertEqual(final["realized_net_pnl"], "14.785")
        self.assertEqual(final["unrealized_net_pnl"], "0")
        self.assertEqual(final["equity"], "1014.785")
        self.assertEqual(final["total_pnl"], "14.785")
        self.assertEqual(final["total_fees"], "0.215")
        self.assertEqual(final["open_position_count"], 0)
        self.assertTrue(ledger.verify_integrity())

        close_events = [
            event for event in ledger.events()
            if event["event_type"] in ("POSITION_PARTIALLY_CLOSED", "POSITION_CLOSED")
        ]
        event_pnl = sum(
            (sqlite_decimal(event["payload"]["event_net_pnl"]) for event in close_events),
            sqlite_decimal("0"),
        )
        self.assertEqual(str(event_pnl), "14.785")

    def test_snapshot_uses_one_read_view_during_cross_connection_close(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="snapshot-race-open",
            position_id="snapshot-race-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.1",
        )
        writer = AccountingLedger(self.path, "paper-account")
        self.addCleanup(writer.close)
        committed = []

        def close_between_snapshot_queries(statement):
            if (
                not committed
                and statement.lstrip().upper().startswith("SELECT")
                and "FROM POSITIONS WHERE STATUS = 'OPEN'" in statement.upper()
            ):
                committed.append(writer.record_position_close(
                    event_id="snapshot-race-close",
                    position_id="snapshot-race-position",
                    qty="1",
                    exit_price="110",
                    exit_fee="0.055",
                ))

        ledger._conn.set_trace_callback(close_between_snapshot_queries)
        snapshot = ledger.snapshot({"BTCUSDT": "110"})
        ledger._conn.set_trace_callback(None)

        self.assertEqual(committed, [True])
        # The writer committed after the snapshot's account-state read. Both
        # fields must nevertheless describe the same pre-close database view.
        self.assertEqual(snapshot["cash"], "99.9")
        self.assertEqual(snapshot["open_position_count"], 1)
        self.assertEqual(len(snapshot["open_positions"]), 1)
        self.assertEqual(writer.snapshot({})["open_position_count"], 0)
        self.assertTrue(ledger.verify_integrity())

    def test_integrity_verification_uses_one_read_view_during_cross_connection_write(self):
        ledger = self.make_ledger("100")
        writer = AccountingLedger(self.path, "paper-account")
        self.addCleanup(writer.close)
        committed = []

        def append_between_integrity_queries(statement):
            normalized = statement.lstrip().upper()
            if (
                not committed
                and normalized.startswith("SELECT VALUE FROM META")
            ):
                committed.append(writer.record_position_open(
                    event_id="integrity-race-open",
                    position_id="integrity-race-position",
                    symbol="BTCUSDT",
                    side="LONG",
                    qty="1",
                    entry_price="100",
                    entry_fee="0.1",
                ))

        ledger._conn.set_trace_callback(append_between_integrity_queries)
        result = ledger.verify_integrity()
        ledger._conn.set_trace_callback(None)

        self.assertEqual(committed, [True])
        self.assertTrue(result)
        self.assertEqual(ledger.snapshot({})["open_position_count"], 1)
        self.assertTrue(writer.verify_integrity())

    def test_missing_mark_never_reports_complete_equity(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-1",
            position_id="position-1",
            symbol="ETHUSDT",
            side="SHORT",
            qty="2",
            entry_price="50",
            entry_fee="0.02",
        )
        snapshot = ledger.snapshot({})
        self.assertFalse(snapshot["accounting_complete"])
        self.assertIsNone(snapshot["equity"])
        self.assertIsNone(snapshot["total_pnl"])
        self.assertEqual(snapshot["missing_mark_symbols"], ["ETHUSDT"])

    def test_get_event_reads_persisted_previous_hash_column(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-event",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="10",
        )
        event = ledger.get_event("open-event")
        self.assertIsNotNone(event)
        self.assertEqual(event["previous_hash"], ledger.events()[1]["prev_hash"])
        self.assertEqual(event["event_id"], "open-event")

    def test_duplicate_event_is_idempotent(self):
        ledger = self.make_ledger("100")
        self.assertTrue(ledger.record_position_open(
            event_id="same-event",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="10",
            entry_fee="0.01",
        ))
        self.assertFalse(ledger.record_position_open(
            event_id="same-event",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="10",
            entry_fee="0.01",
        ))
        with self.assertRaises(LedgerValidationError):
            ledger.record_position_open(
                event_id="same-event",
                position_id="position-2",
                symbol="ETHUSDT",
                side="SHORT",
                qty="1",
                entry_price="10",
                entry_fee="0.01",
            )
        snapshot = ledger.snapshot({"BTCUSDT": "10"})
        self.assertEqual(snapshot["open_position_count"], 1)
        self.assertEqual(snapshot["cash"], "99.99")
        self.assertTrue(ledger.verify_integrity())

    def test_close_and_funding_event_ids_are_idempotent_but_conflicts_fail(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-1",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="10",
            entry_fee="0.01",
        )
        self.assertTrue(ledger.record_funding(
            event_id="funding-1", position_id="position-1", amount="-0.1"
        ))
        self.assertFalse(ledger.record_funding(
            event_id="funding-1", position_id="position-1", amount="-0.1"
        ))
        with self.assertRaises(LedgerValidationError):
            ledger.record_funding(
                event_id="funding-1", position_id="position-1", amount="-0.2"
            )

        self.assertTrue(ledger.record_position_close(
            event_id="close-1", position_id="position-1",
            qty="1", exit_price="11", exit_fee="0.01",
        ))
        self.assertFalse(ledger.record_position_close(
            event_id="close-1", position_id="position-1",
            qty="1", exit_price="11", exit_fee="0.01",
        ))
        with self.assertRaises(LedgerValidationError):
            ledger.record_position_close(
                event_id="close-1", position_id="position-1",
                qty="1", exit_price="12", exit_fee="0.01",
            )
        self.assertTrue(ledger.verify_integrity())

    def test_late_funding_after_full_close_is_allocated_and_replayable(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-late-funding",
            position_id="position-late-funding",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="10",
            entry_fee="0.01",
            occurred_at="2026-12-01T00:00:00Z",
        )
        ledger.record_position_close(
            event_id="close-late-funding",
            position_id="position-late-funding",
            qty="1",
            exit_price="11",
            exit_fee="0.01",
            occurred_at="2026-12-01T01:00:00Z",
        )

        self.assertTrue(ledger.record_funding(
            event_id="delayed-funding",
            position_id="position-late-funding",
            amount="0.25",
            occurred_at="2026-12-01T00:30:00Z",
        ))
        self.assertFalse(ledger.record_funding(
            event_id="delayed-funding",
            position_id="position-late-funding",
            amount="0.25",
            occurred_at="2026-12-01T00:30:00Z",
        ))
        with self.assertRaises(LedgerValidationError):
            ledger.record_funding(
                event_id="delayed-funding",
                position_id="position-late-funding",
                amount="0.25",
                occurred_at="2026-12-01T00:45:00Z",
            )
        snapshot = ledger.snapshot({})
        self.assertEqual(snapshot["cash"], "101.23")
        self.assertEqual(snapshot["realized_net_pnl"], "1.23")
        self.assertTrue(ledger.verify_integrity())

        # Reopening the persistent ledger must replay and retain the late allocation.
        recovered = AccountingLedger(self.path, "paper-account")
        self.addCleanup(recovered.close)
        recovered_snapshot = recovered.snapshot({})
        self.assertEqual(recovered_snapshot["cash"], "101.23")
        self.assertEqual(recovered_snapshot["realized_net_pnl"], "1.23")
        self.assertTrue(recovered.verify_integrity())

        with self.assertRaises(LedgerValidationError):
            ledger.record_funding(
                event_id="funding-after-close",
                position_id="position-late-funding",
                amount="0.10",
                occurred_at="2026-12-01T01:00:00.000001Z",
            )
        with self.assertRaises(LedgerValidationError):
            ledger.record_funding(
                event_id="funding-before-open",
                position_id="position-late-funding",
                amount="0.10",
                occurred_at="2026-11-30T23:59:59Z",
            )
        self.assertTrue(ledger.verify_integrity())

    def test_delayed_funding_reconciles_across_partial_and_full_closes(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-partial-funding",
            position_id="position-partial-funding",
            symbol="BTCUSDT",
            side="LONG",
            qty="2",
            entry_price="10",
            entry_fee="0.02",
            occurred_at="2026-12-01T00:00:00Z",
        )
        ledger.record_position_close(
            event_id="partial-close-before-late-funding",
            position_id="position-partial-funding",
            qty="1",
            exit_price="11",
            exit_fee="0.01",
            occurred_at="2026-12-01T01:00:00Z",
        )

        # The later funding timestamp arrives first; the older event is delayed.
        ledger.record_funding(
            event_id="funding-after-partial-close",
            position_id="position-partial-funding",
            amount="0.10",
            occurred_at="2026-12-01T01:30:00Z",
        )
        ledger.record_funding(
            event_id="funding-delayed-before-partial-close",
            position_id="position-partial-funding",
            amount="0.20",
            occurred_at="2026-12-01T00:30:00Z",
        )
        ledger.record_position_close(
            event_id="final-close-partial-funding",
            position_id="position-partial-funding",
            qty="1",
            exit_price="12",
            exit_fee="0.01",
            occurred_at="2026-12-01T02:00:00Z",
        )
        # A funding event for an in-lifetime timestamp may arrive after final close.
        ledger.record_funding(
            event_id="funding-delayed-after-final-close",
            position_id="position-partial-funding",
            amount="0.05",
            occurred_at="2026-12-01T01:45:00Z",
        )

        snapshot = ledger.snapshot({})
        self.assertEqual(snapshot["cash"], "103.31")
        self.assertEqual(snapshot["realized_net_pnl"], "3.31")
        self.assertEqual(snapshot["total_fees"], "0.04")
        self.assertEqual(snapshot["open_position_count"], 0)
        self.assertTrue(ledger.verify_integrity())

        recovered = AccountingLedger(self.path, "paper-account")
        self.addCleanup(recovered.close)
        recovered_snapshot = recovered.snapshot({})
        self.assertEqual(recovered_snapshot["cash"], "103.31")
        self.assertEqual(recovered_snapshot["realized_net_pnl"], "3.31")
        self.assertEqual(recovered_snapshot["total_fees"], "0.04")
        self.assertTrue(recovered.verify_integrity())

    def test_signed_position_quantity_at_funding_time_replays_partial_closes(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="qty-at-open", position_id="qty-at-position",
            symbol="BTCUSDT", side="LONG", qty="2",
            entry_price="100", entry_fee="0",
            occurred_at="2026-12-01T00:00:00Z",
        )
        ledger.record_position_close(
            event_id="qty-at-partial", position_id="qty-at-position",
            qty="0.5", exit_price="101", exit_fee="0",
            occurred_at="2026-12-01T01:00:00Z",
        )
        ledger.record_position_close(
            event_id="qty-at-final", position_id="qty-at-position",
            qty="1.5", exit_price="102", exit_fee="0",
            occurred_at="2026-12-01T03:00:00Z",
        )
        self.assertEqual(
            ledger.signed_position_quantity_at(
                position_id="qty-at-position", at="2026-12-01T00:30:00Z"
            ),
            Decimal("2"),
        )
        self.assertEqual(
            ledger.signed_position_quantity_at(
                position_id="qty-at-position", at="2026-12-01T02:00:00Z"
            ),
            Decimal("1.5"),
        )
        with self.assertRaisesRegex(LedgerValidationError, "not open"):
            ledger.signed_position_quantity_at(
                position_id="qty-at-position", at="2026-12-01T04:00:00Z"
            )
        self.assertTrue(ledger.verify_integrity())

    def test_signed_position_quantity_at_rejects_ambiguous_event_timestamp(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="qty-tie-open", position_id="qty-tie-position",
            symbol="BTCUSDT", side="SHORT", qty="2",
            entry_price="100", entry_fee="0",
            occurred_at="2026-12-01T00:00:00Z",
        )
        ledger.record_position_close(
            event_id="qty-tie-close", position_id="qty-tie-position",
            qty="0.5", exit_price="99", exit_fee="0",
            occurred_at="2026-12-01T01:00:00Z",
        )
        self.assertEqual(
            ledger.signed_position_quantity_at(
                position_id="qty-tie-position", at="2026-12-01T00:30:00Z"
            ),
            Decimal("-2"),
        )
        with self.assertRaisesRegex(LedgerValidationError, "ties a position close"):
            ledger.signed_position_quantity_at(
                position_id="qty-tie-position", at="2026-12-01T01:00:00Z"
            )
        with self.assertRaisesRegex(LedgerValidationError, "ties position open"):
            ledger.signed_position_quantity_at(
                position_id="qty-tie-position", at="2026-12-01T00:00:00Z"
            )

    def test_close_timestamp_cannot_precede_already_recorded_funding(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-time-order",
            position_id="position-time-order",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="10",
            occurred_at="2026-12-01T00:00:00Z",
        )
        ledger.record_funding(
            event_id="funding-time-order",
            position_id="position-time-order",
            amount="0.10",
            occurred_at="2026-12-01T02:00:00Z",
        )
        with self.assertRaises(LedgerValidationError):
            ledger.record_position_close(
                event_id="close-before-funding",
                position_id="position-time-order",
                qty="1",
                exit_price="11",
                occurred_at="2026-12-01T01:00:00Z",
            )
        self.assertEqual(ledger.snapshot({"BTCUSDT": "11"})["open_position_count"], 1)
        ledger.record_position_close(
            event_id="close-after-funding",
            position_id="position-time-order",
            qty="1",
            exit_price="11",
            occurred_at="2026-12-01T03:00:00Z",
        )
        self.assertTrue(ledger.verify_integrity())

    def test_stop_update_timestamps_must_fit_position_lifetime(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-stop-order", position_id="position-stop-order",
            symbol="BTCUSDT", side="LONG", qty="1", entry_price="100",
            entry_fee="0.01", stop_price="98",
            occurred_at="2026-12-05T12:00:00+00:00",
        )
        with self.assertRaisesRegex(LedgerValidationError, "predates position open"):
            ledger.record_position_stop_update(
                event_id="stop-before-open", position_id="position-stop-order",
                new_stop_price="99", reason="trailing",
                occurred_at="2026-12-05T11:59:59+00:00",
            )
        ledger.record_position_stop_update(
            event_id="stop-after-open", position_id="position-stop-order",
            new_stop_price="99", reason="trailing",
            occurred_at="2026-12-05T12:00:10+00:00",
        )
        with self.assertRaisesRegex(LedgerValidationError, "predates a previously recorded stop update"):
            ledger.record_position_stop_update(
                event_id="stop-time-backwards", position_id="position-stop-order",
                new_stop_price="99.5", reason="second trailing update",
                occurred_at="2026-12-05T12:00:09+00:00",
            )
        with self.assertRaisesRegex(LedgerValidationError, "predates an already-recorded stop update"):
            ledger.record_position_close(
                event_id="close-before-stop", position_id="position-stop-order",
                qty="1", exit_price="101", exit_fee="0.01",
                occurred_at="2026-12-05T12:00:05+00:00",
            )
        ledger.record_position_close(
            event_id="close-after-stop", position_id="position-stop-order",
            qty="1", exit_price="101", exit_fee="0.01",
            occurred_at="2026-12-05T12:00:11+00:00",
        )
        self.assertTrue(ledger.verify_integrity())

    def test_stop_update_cannot_be_backdated_before_an_existing_partial_close(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="stop-backdate-open", position_id="stop-backdate-position",
            symbol="BTCUSDT", side="LONG", qty="2", entry_price="100",
            entry_fee="0", stop_price="98",
            occurred_at="2026-12-05T12:00:00Z",
        )
        ledger.record_position_close(
            event_id="stop-backdate-partial-close",
            position_id="stop-backdate-position",
            qty="1", exit_price="101",
            occurred_at="2026-12-05T12:00:20Z",
        )
        with self.assertRaisesRegex(
            LedgerValidationError,
            "stop-update timestamp predates a previously recorded close event",
        ):
            ledger.record_position_stop_update(
                event_id="stop-backdated-after-close",
                position_id="stop-backdate-position",
                new_stop_price="99", reason="trailing",
                occurred_at="2026-12-05T12:00:19Z",
            )
        self.assertTrue(ledger.record_position_stop_update(
            event_id="stop-after-partial-close",
            position_id="stop-backdate-position",
            new_stop_price="99", reason="trailing",
            occurred_at="2026-12-05T12:00:21Z",
        ))
        self.assertTrue(ledger.verify_integrity())

    def test_entry_fee_cannot_overdraw_account_cash(self):
        ledger = self.make_ledger("0.05")
        with self.assertRaises(LedgerValidationError):
            ledger.record_position_open(
                event_id="open-too-expensive",
                position_id="position-1",
                symbol="BTCUSDT",
                side="LONG",
                qty="1",
                entry_price="10",
                entry_fee="0.1",
            )
        snapshot = ledger.snapshot({})
        self.assertEqual(snapshot["cash"], "0.05")
        self.assertEqual(snapshot["open_position_count"], 0)
        self.assertTrue(ledger.verify_integrity())

    def test_over_close_is_rejected_without_mutation(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-1",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="10",
            entry_fee="0.01",
        )
        before = ledger.snapshot({"BTCUSDT": "10"})
        with self.assertRaises(LedgerValidationError):
            ledger.record_position_close(
                event_id="bad-close",
                position_id="position-1",
                qty="1.1",
                exit_price="11",
                exit_fee="0.01",
            )
        after = ledger.snapshot({"BTCUSDT": "10"})
        self.assertEqual(before, after)
        self.assertTrue(ledger.verify_integrity())

    def test_funding_observation_batch_reconciliation_reports_expected_gaps(self):
        ledger = self.make_ledger("100")
        opened = "2026-12-05T12:00:00+00:00"
        ledger.record_position_open(
            event_id="batch-recon-open", position_id="batch-recon-position",
            symbol="BTCUSDT", side="LONG", qty="1", entry_price="100",
            occurred_at=opened,
        )
        base_ms = int(datetime.fromisoformat(opened).timestamp() * 1000)
        observed_times = [base_ms + 1000, base_ms + 2000]
        for event_time in observed_times:
            ledger.record_funding_observation(
                event_id=f"BTCUSDT:{event_time}", symbol="BTCUSDT",
                funding_time_ms=event_time, funding_rate="0.001",
                mark_price="100", rate_type="Regular",
            )
        report = ledger.reconcile_funding_observations(
            symbol="btcusdt",
            start_time_ms=base_ms,
            end_time_ms=base_ms + 3000,
            expected_event_times_ms=[*observed_times, base_ms + 3000],
        )
        self.assertEqual(report["observed_event_count"], 2)
        self.assertEqual(report["duplicate_source_timestamps_ms"], [])
        self.assertEqual(report["missing_expected_timestamps_ms"], [base_ms + 3000])
        self.assertTrue(report["gap_detection_supported"])
        self.assertFalse(report["coverage_complete"])
        self.assertEqual(report["eligible_position_allocations"], 2)
        self.assertFalse(report["accounting_changed"])
        no_expectations = ledger.reconcile_funding_observations(
            symbol="BTCUSDT", start_time_ms=base_ms, end_time_ms=base_ms + 3000
        )
        self.assertIsNone(no_expectations["coverage_complete"])
        self.assertFalse(no_expectations["gap_detection_supported"])

    def test_funding_observation_requires_positive_supported_millisecond_timestamp(self):
        ledger = self.make_ledger("100")
        for invalid in (0, -1, True):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(
                LedgerValidationError, "positive integer"
            ):
                ledger.record_funding_observation(
                    event_id=f"BTCUSDT:{invalid}", symbol="BTCUSDT",
                    funding_time_ms=invalid, funding_rate="0.001",
                    mark_price="100", rate_type="Regular",
                )
        huge = 10 ** 1000
        with self.assertRaisesRegex(LedgerValidationError, "outside the supported timestamp range"):
            ledger.record_funding_observation(
                event_id=f"BTCUSDT:{huge}", symbol="BTCUSDT",
                funding_time_ms=huge, funding_rate="0.001",
                mark_price="100", rate_type="Regular",
            )

    def test_funding_observation_preserves_exact_millisecond_timestamp(self):
        ledger = self.make_ledger("100")
        event_time = datetime(2026, 12, 5, 12, 0, 10, 123000, tzinfo=timezone.utc)
        funding_ms = int(event_time.timestamp() * 1000)
        event_id = f"BTCUSDT:{funding_ms}"
        ledger.record_funding_observation(
            event_id=event_id, symbol="BTCUSDT",
            funding_time_ms=funding_ms, funding_rate="0.001",
            mark_price="100", rate_type="Regular",
        )
        self.assertEqual(
            ledger.get_event(event_id)["occurred_at"],
            "2026-12-05T12:00:10.123000Z",
        )
        self.assertTrue(ledger.verify_integrity())

    def test_legacy_funding_retry_normalizes_equivalent_timezones(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="timezone-funding-open", position_id="timezone-funding-position",
            symbol="BTCUSDT", side="LONG", qty="1", entry_price="100",
            entry_fee="0", occurred_at="2026-12-05T12:00:00Z",
        )
        self.assertTrue(ledger.record_funding(
            event_id="timezone-funding-event", amount="-0.1",
            position_id="timezone-funding-position",
            occurred_at="2026-12-05T14:00:10+02:00",
        ))
        self.assertFalse(ledger.record_funding(
            event_id="timezone-funding-event", amount="-0.1",
            position_id="timezone-funding-position",
            occurred_at="2026-12-05T12:00:10Z",
        ))
        self.assertTrue(ledger.verify_integrity())

    def test_funding_observation_requires_deterministic_source_event_id(self):
        ledger = self.make_ledger("100")
        with self.assertRaisesRegex(LedgerValidationError, "must match SYMBOL:fundingTime"):
            ledger.record_funding_observation(
                event_id="wrong-id", symbol="BTCUSDT",
                funding_time_ms=1796472010000, funding_rate="0.001",
                mark_price="100", rate_type="Regular",
            )

    def test_funding_observation_reconciliation_maps_historical_positions_read_only(self):
        ledger = self.make_ledger("100")
        t0 = "2026-12-05T12:00:00+00:00"
        t5 = "2026-12-05T12:00:05+00:00"
        t10 = "2026-12-05T12:00:10+00:00"
        t15 = "2026-12-05T12:00:15+00:00"
        t20 = "2026-12-05T12:00:20+00:00"
        t30 = "2026-12-05T12:00:30+00:00"
        ledger.record_position_open(
            event_id="recon-long-open", position_id="recon-long",
            symbol="BTCUSDT", side="LONG", qty="3", entry_price="100",
            occurred_at=t0,
        )
        ledger.record_position_close(
            event_id="recon-long-partial", position_id="recon-long",
            qty="1", exit_price="101", occurred_at=t10,
        )
        ledger.record_position_open(
            event_id="recon-short-open", position_id="recon-short",
            symbol="BTCUSDT", side="SHORT", qty="4", entry_price="100",
            occurred_at=t15,
        )
        ledger.record_position_open(
            event_id="recon-closed-open", position_id="recon-closed",
            symbol="BTCUSDT", side="LONG", qty="1", entry_price="100",
            occurred_at=t0,
        )
        ledger.record_position_close(
            event_id="recon-closed-close", position_id="recon-closed",
            qty="1", exit_price="99", occurred_at=t5,
        )
        ledger.record_position_open(
            event_id="recon-future-open", position_id="recon-future",
            symbol="BTCUSDT", side="LONG", qty="2", entry_price="100",
            occurred_at=t30,
        )
        funding_ms = int(datetime.fromisoformat(t20).timestamp() * 1000)
        ledger.record_funding_observation(
            event_id=f"BTCUSDT:{funding_ms}", symbol="BTCUSDT",
            funding_time_ms=funding_ms, funding_rate="0.01",
            mark_price="100", rate_type="Regular",
        )
        before = ledger.snapshot()
        report = ledger.reconcile_funding_observation(f"BTCUSDT:{funding_ms}")
        self.assertEqual(
            report["eligible_positions"],
            [
                {
                    "position_id": "recon-long", "side": "LONG",
                    "signed_position_qty": "2",
                    "expected_cash_flow": "-2.00",
                },
                {
                    "position_id": "recon-short", "side": "SHORT",
                    "signed_position_qty": "-4",
                    "expected_cash_flow": "4.00",
                },
            ],
        )
        self.assertEqual(
            {item["position_id"]: item["reason"] for item in report["excluded_positions"]},
            {
                "recon-closed": "NOT_OPEN_AT_EVENT",
                "recon-future": "NOT_OPEN_YET",
            },
        )
        self.assertFalse(report["accounting_changed"])
        after = ledger.snapshot()
        self.assertEqual(after["cash"], before["cash"])
        self.assertEqual(after["realized_net_pnl"], before["realized_net_pnl"])
        self.assertTrue(ledger.verify_integrity())

    def test_funding_observation_reconciliation_reports_ambiguous_position_boundary(self):
        ledger = self.make_ledger("100")
        event_at = "2026-12-05T12:00:10+00:00"
        funding_ms = int(datetime.fromisoformat(event_at).timestamp() * 1000)
        ledger.record_position_open(
            event_id="recon-tie-open", position_id="recon-tie",
            symbol="BTCUSDT", side="LONG", qty="1", entry_price="100",
            occurred_at=event_at,
        )
        ledger.record_funding_observation(
            event_id=f"BTCUSDT:{funding_ms}", symbol="BTCUSDT",
            funding_time_ms=funding_ms, funding_rate="0.01",
            mark_price="100", rate_type="Regular",
        )
        report = ledger.reconcile_funding_observation(f"BTCUSDT:{funding_ms}")
        self.assertEqual(report["eligible_positions"], [])
        self.assertEqual(
            report["excluded_positions"],
            [{"position_id": "recon-tie", "reason": "AMBIGUOUS_EVENT_TIMESTAMP"}],
        )

    def test_funding_observation_is_idempotent_and_never_changes_accounting(self):
        ledger = self.make_ledger("100")
        before = ledger.snapshot()
        args = {
            "event_id": "BTCUSDT:1796472010000",
            "symbol": "btcusdt",
            "funding_time_ms": 1796472010000,
            "funding_rate": Decimal("0.0001"),
            "mark_price": Decimal("100.25"),
            "rate_type": "Regular",
        }
        self.assertTrue(ledger.record_funding_observation(**args))
        self.assertFalse(ledger.record_funding_observation(**args))
        after = ledger.snapshot()
        for field in ("cash", "realized_net_pnl", "total_pnl", "equity", "total_fees"):
            self.assertEqual(after[field], before[field])
        with self.assertRaisesRegex(LedgerValidationError, "different event content"):
            ledger.record_funding_observation(**{**args, "funding_rate": "0.0002"})
        ledger.close()
        recovered = AccountingLedger(self.path, "paper-account")
        self.addCleanup(recovered.close)
        self.assertTrue(recovered.verify_integrity())
        observations = [
            event for event in recovered.events()
            if event["event_type"] == "FUNDING_EVENT_OBSERVED"
        ]
        self.assertEqual(len(observations), 1)
        self.assertEqual(observations[0]["payload"]["symbol"], "BTCUSDT")

    def test_funding_observation_replay_rejects_timestamp_metadata_mismatch(self):
        ledger = self.make_ledger("100")
        event_id = "ETHUSDT:1796472010000"
        ledger.record_funding_observation(
            event_id=event_id, symbol="ETHUSDT",
            funding_time_ms=1796472010000, funding_rate="0.0001",
            mark_price="100", rate_type="Special",
        )
        event = ledger.get_event(event_id)
        payload = dict(event["payload"])
        payload["funding_time_ms"] += 1000
        with ledger._lock:
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_delete")
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_update")
            ledger._conn.execute("BEGIN IMMEDIATE")
            ledger._conn.execute(
                "DELETE FROM ledger_events WHERE event_id = ?", (event_id,)
            )
            ledger._insert_event_locked(
                event_id, "FUNDING_EVENT_OBSERVED", payload, event["occurred_at"]
            )
            ledger._conn.execute("COMMIT")
        with self.assertRaisesRegex(LedgerIntegrityError, "does not match its source timestamp"):
            ledger.verify_integrity()

    def test_replay_rejects_source_link_tampering_of_rate_mark_and_rate_type(self):
        for field, changed in (
            ("funding_rate", "0.02"),
            ("mark_price", "101"),
            ("rate_type", "Special"),
        ):
            with self.subTest(field=field):
                path = os.path.join(self.temp.name, f"tamper-{field}.sqlite3")
                ledger = AccountingLedger(path, "paper-account", "100")
                self.addCleanup(ledger.close)
                opened_at = "2026-12-05T12:00:00+00:00"
                funding_at = "2026-12-05T12:00:10+00:00"
                ledger.record_position_open(
                    event_id=f"tamper-{field}-open",
                    position_id=f"tamper-{field}-position",
                    symbol="BTCUSDT", side="LONG", qty="1",
                    entry_price="100", entry_fee="0", occurred_at=opened_at,
                )
                funding_ms = int(datetime.fromisoformat(funding_at).timestamp() * 1000)
                source_event_id = f"BTCUSDT:{funding_ms}"
                ledger.record_funding_observation(
                    event_id=source_event_id, symbol="BTCUSDT",
                    funding_time_ms=funding_ms, funding_rate="0.01",
                    mark_price="100", rate_type="Regular",
                )
                ledger.apply_funding_observation(
                    event_id=f"tamper-{field}-application",
                    source_event_id=source_event_id,
                    position_id=f"tamper-{field}-position",
                )
                def mutate(payload, field=field, changed=changed):
                    payload = dict(payload)
                    payload[field] = changed
                    return payload
                self.rewrite_event_payload_and_rebuild_chain(
                    ledger, source_event_id, mutate
                )
                with self.assertRaisesRegex(
                    LedgerIntegrityError, "does not match its source timestamp|does not match its staged source observation"
                ):
                    ledger.verify_integrity()

    def test_replay_rejects_wrong_source_symbol_even_with_rebuilt_hash_chain(self):
        ledger = self.make_ledger("100")
        funding_at = "2026-12-05T12:00:10+00:00"
        funding_ms = int(datetime.fromisoformat(funding_at).timestamp() * 1000)
        source_event_id = f"BTCUSDT:{funding_ms}"
        ledger.record_funding_observation(
            event_id=source_event_id, symbol="BTCUSDT",
            funding_time_ms=funding_ms, funding_rate="0.01",
            mark_price="100", rate_type="Regular",
        )
        self.rewrite_event_payload_and_rebuild_chain(
            ledger, source_event_id,
            lambda payload: {**payload, "symbol": "ETHUSDT"},
        )
        with self.assertRaisesRegex(LedgerIntegrityError, "source timestamp"):
            ledger.verify_integrity()

    def test_replay_rejects_same_source_position_applied_under_another_event_id(self):
        ledger = self.make_ledger("100")
        opened_at = "2026-12-05T12:00:00+00:00"
        funding_at = "2026-12-05T12:00:10+00:00"
        ledger.record_position_open(
            event_id="duplicate-source-open", position_id="duplicate-source-position",
            symbol="BTCUSDT", side="LONG", qty="1", entry_price="100",
            entry_fee="0", occurred_at=opened_at,
        )
        funding_ms = int(datetime.fromisoformat(funding_at).timestamp() * 1000)
        source_event_id = f"BTCUSDT:{funding_ms}"
        ledger.record_funding_observation(
            event_id=source_event_id, symbol="BTCUSDT",
            funding_time_ms=funding_ms, funding_rate="0.01",
            mark_price="100", rate_type="Regular",
        )
        ledger.apply_funding_observation(
            event_id="duplicate-source-application-one",
            source_event_id=source_event_id,
            position_id="duplicate-source-position",
        )
        applied = ledger.get_event("duplicate-source-application-one")
        with ledger._lock:
            ledger._insert_event_locked(
                "duplicate-source-application-two", "FUNDING_APPLIED",
                applied["payload"], applied["occurred_at"],
            )
        with self.assertRaisesRegex(LedgerIntegrityError, "applied more than once"):
            ledger.verify_integrity()

    def test_protective_stop_trigger_event_retry_is_idempotent_across_timestamps(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="stop-trigger-idempotent-open",
            position_id="stop-trigger-idempotent-position",
            symbol="BTCUSDT", side="LONG", qty="1",
            entry_price="100", entry_fee="0", stop_price="98",
            occurred_at="2026-12-05T12:00:00Z",
        )
        self.assertTrue(ledger.record_position_stop_update(
            event_id="protective-stop-trigger:stop-trigger-idempotent-position",
            position_id="stop-trigger-idempotent-position",
            new_stop_price="98", reason="PROTECTIVE_STOP_TRIGGERED",
            occurred_at="2026-12-05T12:00:10Z",
        ))
        self.assertFalse(ledger.record_position_stop_update(
            event_id="protective-stop-trigger:stop-trigger-idempotent-position",
            position_id="stop-trigger-idempotent-position",
            new_stop_price="98", reason="PROTECTIVE_STOP_TRIGGERED",
            occurred_at="2026-12-05T12:00:11Z",
        ))
        event = ledger.get_event(
            "protective-stop-trigger:stop-trigger-idempotent-position"
        )
        self.assertEqual(event["occurred_at"], "2026-12-05T12:00:10.000000Z")
        self.assertTrue(ledger.verify_integrity())

    def test_execution_context_rejects_mark_book_timestamp_skew(self):
        ledger = self.make_ledger("100")
        context = {
            "model_version": "paper-execution-v1",
            "config": {
                "taker_fee_rate": "0.0005",
                "max_spread_bps": "20",
                "max_slippage_bps": "50",
                "max_book_age_ms": 1000,
                "assumed_latency_ms": 0,
                "depth_participation_rate": "1",
                "require_symbol_rules": False,
                "allow_order_chunking": False,
                "max_symbol_rules_age_seconds": "30",
            },
            "symbol_rules": None,
            "market_snapshot": {
                "symbol": "BTCUSDT",
                "captured_at": "2026-12-05T12:00:00Z",
                "mark_price_at": "2026-12-05T12:00:03Z",
                "mark_price": "100",
                "bids": [{"price": "99.95", "quantity": "1"}],
                "asks": [{"price": "100.05", "quantity": "1"}],
            },
        }
        with self.assertRaisesRegex(LedgerValidationError, "timestamp skew is too large"):
            ledger.record_position_open(
                event_id="skewed-market-snapshot-open",
                position_id="skewed-market-snapshot-position",
                symbol="BTCUSDT", side="LONG", qty="1",
                entry_price="100", entry_fee="0", stop_price="98",
                execution_context=context,
            )

    def test_execution_context_rejects_unsorted_orderbook_snapshot(self):
        ledger = self.make_ledger("100")
        context = {
            "model_version": "paper-execution-v1",
            "config": {
                "taker_fee_rate": "0.0005",
                "max_spread_bps": "20",
                "max_slippage_bps": "50",
                "max_book_age_ms": 1000,
                "assumed_latency_ms": 0,
                "depth_participation_rate": "1",
                "require_symbol_rules": False,
                "allow_order_chunking": False,
                "max_symbol_rules_age_seconds": "30",
            },
            "symbol_rules": None,
            "market_snapshot": {
                "symbol": "BTCUSDT",
                "captured_at": "2026-12-05T12:00:00Z",
                "mark_price": "100",
                "bids": [
                    {"price": "99", "quantity": "1"},
                    {"price": "99.5", "quantity": "1"},
                ],
                "asks": [{"price": "100.05", "quantity": "1"}],
            },
        }
        with self.assertRaisesRegex(LedgerValidationError, "strictly price-sorted"):
            ledger.record_position_open(
                event_id="invalid-market-snapshot-open",
                position_id="invalid-market-snapshot-position",
                symbol="BTCUSDT", side="LONG", qty="1",
                entry_price="100", entry_fee="0", stop_price="98",
                execution_context=context,
            )

    def test_risk_state_rejects_daily_baseline_above_peak_on_write_and_replay(self):
        ledger = self.make_ledger("100")
        valid_state = {
            "current_equity": "90",
            "peak_equity": "100",
            "daily_start_equity": "80",
            "utc_day": "2026-12-05",
            "last_update_at": "2026-12-05T12:00:00Z",
            "emergency_stop_latched": False,
            "daily_loss_paused": False,
        }
        invalid_state = {**valid_state, "daily_start_equity": "101"}
        with self.assertRaisesRegex(LedgerValidationError, "equity references are invalid"):
            ledger.record_risk_state(
                event_id="risk-invalid-write", state=invalid_state,
                occurred_at="2026-12-05T12:00:00Z",
            )
        ledger.record_risk_state(
            event_id="risk-valid-write", state=valid_state,
            occurred_at="2026-12-05T12:00:00Z",
        )
        self.rewrite_event_payload_and_rebuild_chain(
            ledger, "risk-valid-write",
            lambda payload: {
                **payload,
                "state": {**payload["state"], "daily_start_equity": "101"},
            },
        )
        with self.assertRaisesRegex(LedgerIntegrityError, "equity references are invalid"):
            ledger.verify_integrity()

    def test_mixed_multi_position_funding_reconciles_accounting_after_restart(self):
        ledger = self.make_ledger("1000")
        opened_at = "2026-12-05T12:00:00+00:00"
        close_a_at = "2026-12-05T12:00:10+00:00"
        funding_a_at = "2026-12-05T12:00:15+00:00"
        close_b_at = "2026-12-05T12:00:20+00:00"
        funding_b_at = "2026-12-05T12:00:30+00:00"
        ledger.record_position_open(
            event_id="mixed-long-open", position_id="mixed-long",
            symbol="BTCUSDT", side="LONG", qty="2", entry_price="100",
            entry_fee="0.2", occurred_at=opened_at,
        )
        ledger.record_position_open(
            event_id="mixed-short-open", position_id="mixed-short",
            symbol="BTCUSDT", side="SHORT", qty="3", entry_price="100",
            entry_fee="0.3", occurred_at=opened_at,
        )
        ledger.record_position_close(
            event_id="mixed-long-partial-close", position_id="mixed-long",
            qty="1", exit_price="110", exit_fee="0.1", occurred_at=close_a_at,
        )
        ledger.record_position_close(
            event_id="mixed-short-partial-close", position_id="mixed-short",
            qty="1", exit_price="90", exit_fee="0.1", occurred_at=close_b_at,
        )

        funding_a_ms = int(datetime.fromisoformat(funding_a_at).timestamp() * 1000)
        funding_a_id = f"BTCUSDT:{funding_a_ms}"
        ledger.record_funding_observation(
            event_id=funding_a_id, symbol="BTCUSDT",
            funding_time_ms=funding_a_ms, funding_rate="0.001",
            mark_price="100", rate_type="Regular",
        )
        funding_b_ms = int(datetime.fromisoformat(funding_b_at).timestamp() * 1000)
        funding_b_id = f"BTCUSDT:{funding_b_ms}"
        ledger.record_funding_observation(
            event_id=funding_b_id, symbol="BTCUSDT",
            funding_time_ms=funding_b_ms, funding_rate="-0.002",
            mark_price="105", rate_type="Special",
        )

        ledger.apply_funding_observation(
            event_id="mixed-long-funding-a", source_event_id=funding_a_id,
            position_id="mixed-long",
        )
        ledger.apply_funding_observation(
            event_id="mixed-short-funding-a", source_event_id=funding_a_id,
            position_id="mixed-short",
        )
        ledger.apply_funding_observation(
            event_id="mixed-short-funding-b", source_event_id=funding_b_id,
            position_id="mixed-short",
        )

        audit_a = ledger.audit_funding_observation_applications(funding_a_id)
        audit_b = ledger.audit_funding_observation_applications(funding_b_id)
        self.assertEqual(audit_a["applied_position_count"], 2)
        self.assertEqual(audit_a["unapplied_position_count"], 0)
        self.assertEqual(audit_a["applied_cash_flow_total"], "0.200")
        self.assertEqual(audit_b["applied_position_count"], 1)
        self.assertEqual(audit_b["unapplied_position_count"], 1)
        self.assertEqual(audit_b["applied_cash_flow_total"], "-0.420")
        self.assertEqual(audit_b["unapplied_expected_cash_flow_total"], "0.210")

        before = ledger.snapshot({"BTCUSDT": "105"})
        self.assertEqual(before["cash"], "1019.080")
        self.assertEqual(before["realized_net_pnl"], "19.380")
        self.assertEqual(before["total_fees"], "0.7")
        self.assertEqual(before["open_position_count"], 2)
        self.assertEqual(
            Decimal(before["total_pnl"]),
            Decimal(before["realized_net_pnl"])
            + Decimal(before["unrealized_net_pnl"]),
        )
        self.assertEqual(
            Decimal(before["equity"]),
            Decimal(before["cash"])
            + Decimal(before["unrealized_gross_pnl"]),
        )
        self.assertEqual(
            Decimal(before["equity"]),
            Decimal(before["initial_balance"])
            + Decimal(before["total_pnl"]),
        )
        self.assertTrue(ledger.verify_integrity())

        ledger.close()
        recovered = AccountingLedger(self.path, "paper-account")
        self.addCleanup(recovered.close)
        after = recovered.snapshot({"BTCUSDT": "105"})
        for field in (
            "cash", "realized_net_pnl", "unrealized_net_pnl",
            "unrealized_gross_pnl", "total_fees", "equity", "total_pnl",
            "open_position_count",
        ):
            self.assertEqual(after[field], before[field])
        self.assertEqual(
            recovered.audit_funding_observation_applications(funding_a_id), audit_a
        )
        self.assertEqual(
            recovered.audit_funding_observation_applications(funding_b_id), audit_b
        )
        self.assertTrue(recovered.verify_integrity())

    def test_funding_application_audit_reports_applied_and_unapplied_positions_after_restart(self):
        ledger = self.make_ledger("100")
        opened_at = "2026-12-05T12:00:00+00:00"
        funding_at = "2026-12-05T12:00:10+00:00"
        for position_id in ("audit-position-a", "audit-position-b"):
            ledger.record_position_open(
                event_id=f"{position_id}-open", position_id=position_id,
                symbol="BTCUSDT", side="LONG", qty="1", entry_price="100",
                entry_fee="0", occurred_at=opened_at,
            )
        funding_ms = int(datetime.fromisoformat(funding_at).timestamp() * 1000)
        source_event_id = f"BTCUSDT:{funding_ms}"
        ledger.record_funding_observation(
            event_id=source_event_id, symbol="BTCUSDT",
            funding_time_ms=funding_ms, funding_rate="0.01",
            mark_price="100", rate_type="Regular",
        )
        ledger.apply_funding_observation(
            event_id="audit-application-a",
            source_event_id=source_event_id,
            position_id="audit-position-a",
        )
        before_audit = ledger.snapshot()
        report = ledger.audit_funding_observation_applications(source_event_id)
        self.assertEqual(report["eligible_position_count"], 2)
        self.assertEqual(report["applied_position_count"], 1)
        self.assertEqual(report["unapplied_position_count"], 1)
        self.assertEqual(report["applied_cash_flow_total"], "-1.00")
        self.assertEqual(report["unapplied_expected_cash_flow_total"], "-1.00")
        self.assertEqual(report["unapplied"], [{
            "position_id": "audit-position-b", "expected_cash_flow": "-1.00"
        }])
        self.assertFalse(report["accounting_changed"])
        self.assertEqual(ledger.snapshot()["cash"], before_audit["cash"])

        ledger.close()
        recovered = AccountingLedger(self.path, "paper-account")
        self.addCleanup(recovered.close)
        self.assertTrue(recovered.verify_integrity())
        after_restart = recovered.audit_funding_observation_applications(source_event_id)
        self.assertEqual(after_restart, report)
        recovered.apply_funding_observation(
            event_id="audit-application-b",
            source_event_id=source_event_id,
            position_id="audit-position-b",
        )
        complete = recovered.audit_funding_observation_applications(source_event_id)
        self.assertEqual(complete["applied_position_count"], 2)
        self.assertEqual(complete["unapplied_position_count"], 0)
        self.assertEqual(complete["applied_cash_flow_total"], "-2.00")
        self.assertEqual(complete["unapplied_expected_cash_flow_total"], "0")
        self.assertTrue(recovered.verify_integrity())

    def test_funding_application_audit_flags_legacy_unlinked_cashflow(self):
        ledger = self.make_ledger("100")
        opened_at = "2026-12-05T12:00:00+00:00"
        funding_at = "2026-12-05T12:00:10+00:00"
        ledger.record_position_open(
            event_id="audit-unlinked-open", position_id="audit-unlinked-position",
            symbol="BTCUSDT", side="LONG", qty="1", entry_price="100",
            entry_fee="0", occurred_at=opened_at,
        )
        funding_ms = int(datetime.fromisoformat(funding_at).timestamp() * 1000)
        source_event_id = f"BTCUSDT:{funding_ms}"
        ledger.record_funding_observation(
            event_id=source_event_id, symbol="BTCUSDT",
            funding_time_ms=funding_ms, funding_rate="0.01",
            mark_price="100", rate_type="Regular",
        )
        ledger.record_funding(
            event_id="audit-unlinked-legacy",
            amount="-1", position_id="audit-unlinked-position",
            occurred_at=funding_at,
        )
        report = ledger.audit_funding_observation_applications(source_event_id)
        self.assertEqual(report["applied_position_count"], 0)
        self.assertEqual(report["unapplied_position_count"], 0)
        self.assertEqual(report["unlinked_applications"], [{
            "position_id": "audit-unlinked-position",
            "event_id": "audit-unlinked-legacy",
            "reason": "APPLICATION_MISSING_SOURCE_LINK",
        }])

    def test_nested_risk_and_position_savepoints_do_not_leak_or_commit_partial_state(self):
        ledger = self.make_ledger("100")
        risk_state = RiskGovernor().state_dict()
        with ledger.atomic_write():
            self.assertTrue(ledger.record_risk_state(
                event_id="nested-risk-state", state=risk_state
            ))
            self.assertFalse(ledger.record_risk_state(
                event_id="nested-risk-state", state=risk_state
            ))
            with self.assertRaisesRegex(
                LedgerValidationError, "Entry fee would make account cash negative"
            ):
                ledger.record_position_open(
                    event_id="nested-invalid-position",
                    position_id="nested-invalid-position",
                    symbol="BTCUSDT", side="LONG", qty="1",
                    entry_price="100", entry_fee="200", stop_price="98",
                )
            self.assertTrue(ledger.record_position_open(
                event_id="nested-valid-position",
                position_id="nested-valid-position",
                symbol="BTCUSDT", side="LONG", qty="1",
                entry_price="100", entry_fee="0", stop_price="98",
            ))
        snapshot = ledger.snapshot({"BTCUSDT": "100"})
        self.assertEqual(snapshot["open_position_count"], 1)
        self.assertEqual(snapshot["cash"], "100")
        event_ids = {event["event_id"] for event in ledger.events()}
        self.assertNotIn("nested-invalid-position", event_ids)
        self.assertIn("nested-valid-position", event_ids)
        self.assertTrue(ledger.verify_integrity())

    def test_atomic_write_reservation_serializes_independent_ledger_connections(self):
        first = self.make_ledger("100")
        second = AccountingLedger(self.path, "paper-account")
        self.addCleanup(second.close)
        first_acquired = threading.Event()
        release_first = threading.Event()
        second_acquired = threading.Event()

        def hold_first():
            with first.atomic_write():
                first_acquired.set()
                if not release_first.wait(timeout=5):
                    raise TimeoutError("test did not release first ledger reservation")

        def acquire_second():
            if not first_acquired.wait(timeout=2):
                raise TimeoutError("first ledger reservation was not acquired")
            with second.atomic_write():
                second_acquired.set()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first_future = pool.submit(hold_first)
            second_future = pool.submit(acquire_second)
            self.assertTrue(first_acquired.wait(timeout=2))
            self.assertFalse(second_acquired.wait(timeout=0.1))
            release_first.set()
            first_future.result(timeout=3)
            second_future.result(timeout=3)
        self.assertTrue(second_acquired.is_set())

    def test_concurrent_close_and_later_funding_application_are_serialized_across_connections(self):
        ledger = self.make_ledger("100")
        opened_at = "2026-12-05T12:00:00+00:00"
        close_at = "2026-12-05T12:00:10+00:00"
        funding_at = "2026-12-05T12:00:20+00:00"
        ledger.record_position_open(
            event_id="race-funding-open", position_id="race-funding-position",
            symbol="BTCUSDT", side="LONG", qty="1", entry_price="100",
            entry_fee="0", occurred_at=opened_at,
        )
        funding_ms = int(datetime.fromisoformat(funding_at).timestamp() * 1000)
        source_event_id = f"BTCUSDT:{funding_ms}"
        ledger.record_funding_observation(
            event_id=source_event_id, symbol="BTCUSDT",
            funding_time_ms=funding_ms, funding_rate="0.01",
            mark_price="100", rate_type="Regular",
        )
        second_connection = AccountingLedger(self.path, "paper-account")
        self.addCleanup(second_connection.close)
        barrier = threading.Barrier(2)

        def close_position():
            barrier.wait()
            try:
                ledger.record_position_close(
                    event_id="race-funding-close",
                    position_id="race-funding-position",
                    qty="1", exit_price="100", exit_fee="0",
                    occurred_at=close_at,
                )
                return "closed"
            except LedgerValidationError:
                return "rejected"

        def apply_funding():
            barrier.wait()
            try:
                second_connection.apply_funding_observation(
                    event_id="race-funding-application",
                    source_event_id=source_event_id,
                    position_id="race-funding-position",
                )
                return "applied"
            except LedgerValidationError:
                return "rejected"

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda fn: fn(), (close_position, apply_funding)))
        self.assertEqual(outcomes.count("rejected"), 1)
        self.assertEqual(outcomes.count("closed") + outcomes.count("applied"), 1)
        events = ledger.events()
        close_count = sum(
            event["event_type"] in ("POSITION_PARTIALLY_CLOSED", "POSITION_CLOSED")
            and event["payload"].get("position_id") == "race-funding-position"
            for event in events
        )
        funding_count = sum(
            event["event_type"] == "FUNDING_APPLIED"
            and event["payload"].get("source_event_id") == source_event_id
            for event in events
        )
        self.assertEqual(close_count + funding_count, 1)
        self.assertTrue(ledger.verify_integrity())
        self.assertTrue(second_connection.verify_integrity())

    def test_explicit_funding_observation_application_is_atomic_idempotent_and_replayed(self):
        ledger = self.make_ledger("100")
        opened_at = "2026-12-05T12:00:00+00:00"
        partial_at = "2026-12-05T12:00:10+00:00"
        funding_at = "2026-12-05T12:00:20+00:00"
        ledger.record_position_open(
            event_id="apply-source-open", position_id="apply-source-position",
            symbol="BTCUSDT", side="LONG", qty="2", entry_price="100",
            entry_fee="0", occurred_at=opened_at,
        )
        ledger.record_position_close(
            event_id="apply-source-partial", position_id="apply-source-position",
            qty="1", exit_price="100", exit_fee="0", occurred_at=partial_at,
        )
        funding_ms = int(datetime.fromisoformat(funding_at).timestamp() * 1000)
        source_event_id = f"BTCUSDT:{funding_ms}"
        ledger.record_funding_observation(
            event_id=source_event_id, symbol="BTCUSDT",
            funding_time_ms=funding_ms, funding_rate="0.01",
            mark_price="100", rate_type="Special",
        )
        self.assertTrue(ledger.apply_funding_observation(
            event_id="apply-source-position-funding",
            source_event_id=source_event_id,
            position_id="apply-source-position",
        ))
        self.assertFalse(ledger.apply_funding_observation(
            event_id="apply-source-position-funding",
            source_event_id=source_event_id,
            position_id="apply-source-position",
        ))
        with self.assertRaisesRegex(LedgerValidationError, "already applied"):
            ledger.apply_funding_observation(
                event_id="second-application-id",
                source_event_id=source_event_id,
                position_id="apply-source-position",
            )
        applied = ledger.get_event("apply-source-position-funding")
        self.assertEqual(applied["payload"]["source_event_id"], source_event_id)
        self.assertEqual(
            applied["payload"]["settlement_details"]["signed_position_qty"], "1"
        )
        self.assertEqual(applied["payload"]["amount"], "-1.00")
        snapshot = ledger.snapshot({"BTCUSDT": "100"})
        self.assertEqual(snapshot["cash"], "99.00")
        self.assertEqual(snapshot["open_positions"][0]["funding_total"], "-1.00")
        ledger.close()
        recovered = AccountingLedger(self.path, "paper-account")
        self.addCleanup(recovered.close)
        self.assertTrue(recovered.verify_integrity())
        self.assertEqual(recovered.snapshot({"BTCUSDT": "100"})["cash"], "99.00")

    def test_explicit_funding_application_rejects_wrong_symbol_and_ineligible_position(self):
        ledger = self.make_ledger("100")
        funding_at = "2026-12-05T12:00:10+00:00"
        funding_ms = int(datetime.fromisoformat(funding_at).timestamp() * 1000)
        ledger.record_position_open(
            event_id="apply-wrong-symbol-open", position_id="apply-wrong-symbol",
            symbol="ETHUSDT", side="LONG", qty="1", entry_price="100",
            occurred_at="2026-12-05T12:00:00+00:00",
        )
        source_event_id = f"BTCUSDT:{funding_ms}"
        ledger.record_funding_observation(
            event_id=source_event_id, symbol="BTCUSDT",
            funding_time_ms=funding_ms, funding_rate="0.01",
            mark_price="100", rate_type="Regular",
        )
        with self.assertRaisesRegex(LedgerValidationError, "staged source event"):
            ledger.apply_funding_observation(
                event_id="apply-wrong-symbol-event",
                source_event_id=source_event_id,
                position_id="apply-wrong-symbol",
            )
        self.assertFalse(any(
            event["event_type"] == "FUNDING_APPLIED" for event in ledger.events()
        ))

    def test_settled_funding_metadata_uses_historical_quantity_and_replays_after_restart(self):
        ledger = self.make_ledger("100")
        opened_at = "2026-12-05T12:00:00+00:00"
        funding_at = "2026-12-05T12:00:10+00:00"
        closed_at = "2026-12-05T12:00:20+00:00"
        ledger.record_position_open(
            event_id="settled-open", position_id="settled-position",
            symbol="BTCUSDT", side="LONG", qty="3", entry_price="100",
            entry_fee="0", occurred_at=opened_at,
        )
        ledger.record_position_close(
            event_id="settled-partial-close", position_id="settled-position",
            qty="1", exit_price="101", exit_fee="0", occurred_at=closed_at,
        )
        details = {
            "funding_rate": "0.01",
            "mark_price": "100",
            "rate_type": "Regular",
            "signed_position_qty": "3",
            "cash_flow": "-3",
        }
        self.assertTrue(ledger.record_funding(
            event_id="settled-funding-event", position_id="settled-position",
            amount="-3", occurred_at=funding_at, settlement_details=details,
        ))
        self.assertFalse(ledger.record_funding(
            event_id="settled-funding-event", position_id="settled-position",
            amount="-3", occurred_at=funding_at, settlement_details=details,
        ))
        self.assertEqual(
            ledger.get_event("settled-funding-event")["payload"]["settlement_details"],
            details,
        )
        ledger.close()
        recovered = AccountingLedger(self.path, "paper-account")
        self.addCleanup(recovered.close)
        self.assertTrue(recovered.verify_integrity())
        snapshot = recovered.snapshot({"BTCUSDT": "100"})
        position = snapshot["open_positions"][0]
        self.assertEqual(position["remaining_qty"], "2")
        self.assertEqual(position["funding_total"], "-3")
        self.assertEqual(snapshot["cash"], "98")

    def test_settled_funding_rejects_quantity_rate_mark_and_cashflow_mismatch(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="settled-validation-open", position_id="settled-validation-position",
            symbol="BTCUSDT", side="SHORT", qty="2", entry_price="100",
            entry_fee="0", occurred_at="2026-12-05T12:00:00+00:00",
        )
        base = {
            "funding_rate": "0.01",
            "mark_price": "100",
            "rate_type": "Special",
            "signed_position_qty": "-2",
            "cash_flow": "2",
        }
        args = dict(
            event_id="settled-validation-funding",
            position_id="settled-validation-position",
            amount="2",
            occurred_at="2026-12-05T12:00:10+00:00",
        )
        self.assertTrue(ledger.record_funding(
            **args, settlement_details=base
        ))
        for changed in (
            {**base, "signed_position_qty": "-1"},
            {**base, "funding_rate": "0.02"},
            {**base, "mark_price": "0"},
            {**base, "rate_type": "UNKNOWN"},
            {**base, "cash_flow": "1"},
        ):
            with self.assertRaises(LedgerValidationError):
                ledger.record_funding(
                    event_id="settled-funding-invalid-" + str(len(str(changed))),
                    position_id="settled-validation-position",
                    amount="2", occurred_at="2026-12-05T12:00:10+00:00",
                    settlement_details=changed,
                )
        self.assertTrue(ledger.verify_integrity())

    def test_settled_funding_replay_rejects_rehashed_metadata_tampering(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="settled-tamper-open", position_id="settled-tamper-position",
            symbol="BTCUSDT", side="LONG", qty="2", entry_price="100",
            entry_fee="0", occurred_at="2026-12-05T12:00:00+00:00",
        )
        ledger.record_funding(
            event_id="settled-tamper-funding",
            position_id="settled-tamper-position", amount="-2",
            occurred_at="2026-12-05T12:00:10+00:00",
            settlement_details={
                "funding_rate": "0.01", "mark_price": "100",
                "rate_type": "Regular", "signed_position_qty": "2",
                "cash_flow": "-2",
            },
        )
        event = ledger.get_event("settled-tamper-funding")
        payload = dict(event["payload"])
        payload["settlement_details"] = {
            **payload["settlement_details"], "funding_rate": "0.02"
        }
        with ledger._lock:
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_delete")
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_update")
            ledger._conn.execute("BEGIN IMMEDIATE")
            ledger._conn.execute(
                "DELETE FROM ledger_events WHERE event_id = ?",
                ("settled-tamper-funding",),
            )
            ledger._insert_event_locked(
                "settled-tamper-funding", "FUNDING_APPLIED",
                payload, event["occurred_at"],
            )
            ledger._conn.execute("COMMIT")
        with self.assertRaisesRegex(LedgerIntegrityError, "cash flow does not reconcile"):
            ledger.verify_integrity()

    def test_settled_funding_retry_rejects_changed_metadata(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="settled-retry-open", position_id="settled-retry-position",
            symbol="BTCUSDT", side="LONG", qty="1", entry_price="100",
            entry_fee="0", occurred_at="2026-12-05T12:00:00+00:00",
        )
        details = {
            "funding_rate": "0.01", "mark_price": "100",
            "rate_type": "Regular", "signed_position_qty": "1",
            "cash_flow": "-1",
        }
        args = dict(
            event_id="settled-retry-funding", position_id="settled-retry-position",
            amount="-1", occurred_at="2026-12-05T12:00:10+00:00",
            settlement_details=details,
        )
        self.assertTrue(ledger.record_funding(**args))
        decimal_details = {
            "funding_rate": Decimal("0.01"),
            "mark_price": Decimal("100"),
            "rate_type": "Regular",
            "signed_position_qty": Decimal("1"),
            "cash_flow": Decimal("-1"),
        }
        self.assertFalse(ledger.record_funding(
            **{**args, "amount": Decimal("-1"), "settlement_details": decimal_details}
        ))
        with self.assertRaisesRegex(LedgerValidationError, "different event content"):
            ledger.record_funding(
                **{**args, "settlement_details": {**details, "rate_type": "Special"}}
            )
        self.assertTrue(ledger.verify_integrity())

    def test_funding_is_reconciled_to_cash_and_realized_pnl(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-1",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="10",
            entry_fee="0.1",
        )
        ledger.record_funding(
            event_id="funding-1",
            position_id="position-1",
            amount="-0.5",
        )
        snapshot = ledger.snapshot({"BTCUSDT": "10"})
        self.assertEqual(snapshot["cash"], "99.4")
        self.assertEqual(snapshot["realized_net_pnl"], "-0.5")
        self.assertEqual(snapshot["unrealized_net_pnl"], "-0.1")
        position = snapshot["open_positions"][0]
        self.assertEqual(position["realized_net_pnl"], "-0.6")
        self.assertEqual(position["lifetime_net_pnl"], "-0.6")
        self.assertEqual(position["funding_total"], "-0.5")
        self.assertEqual(snapshot["equity"], "99.4")
        self.assertEqual(snapshot["total_pnl"], "-0.6")
        self.assertTrue(ledger.verify_integrity())

    def test_duplicate_position_events_reject_changed_explicit_timestamps(self):
        ledger = self.make_ledger("100")
        opened_at = "2026-12-05T12:00:00+00:00"
        ledger.record_position_open(
            event_id="timestamped-open", position_id="timestamped-position",
            symbol="BTCUSDT", side="LONG", qty="1", entry_price="100",
            entry_fee="0.01", stop_price="98", occurred_at=opened_at,
        )
        with self.assertRaisesRegex(LedgerValidationError, "entry timestamp"):
            ledger.record_position_open(
                event_id="timestamped-open", position_id="timestamped-position",
                symbol="BTCUSDT", side="LONG", qty="1", entry_price="100",
                entry_fee="0.01", stop_price="98",
                occurred_at="2026-12-05T12:00:01+00:00",
            )
        closed_at = "2026-12-05T12:01:00+00:00"
        ledger.record_position_close(
            event_id="timestamped-close", position_id="timestamped-position",
            qty="1", exit_price="101", exit_fee="0.01", occurred_at=closed_at,
        )
        with self.assertRaisesRegex(LedgerValidationError, "close timestamp"):
            ledger.record_position_close(
                event_id="timestamped-close", position_id="timestamped-position",
                qty="1", exit_price="101", exit_fee="0.01",
                occurred_at="2026-12-05T12:01:01+00:00",
            )
        self.assertTrue(ledger.verify_integrity())

    def test_stop_and_risk_state_retries_reject_changed_explicit_timestamps(self):
        ledger = self.make_ledger("100")
        opened_at = "2026-12-05T12:00:00+00:00"
        ledger.record_position_open(
            event_id="open-stop-time", position_id="position-stop-time",
            symbol="BTCUSDT", side="LONG", qty="1", entry_price="100",
            entry_fee="0.01", stop_price="98", occurred_at=opened_at,
        )
        stop_at = "2026-12-05T12:00:10+00:00"
        stop_args = dict(
            event_id="stop-time-key", position_id="position-stop-time",
            new_stop_price="99", reason="trailing", occurred_at=stop_at,
        )
        self.assertTrue(ledger.record_position_stop_update(**stop_args))
        with self.assertRaisesRegex(LedgerValidationError, "stop-update timestamp"):
            ledger.record_position_stop_update(
                **{**stop_args, "occurred_at": "2026-12-05T12:00:11+00:00"}
            )

        state = RiskGovernor().state_dict()
        risk_at = "2026-12-05T12:00:20+00:00"
        self.assertTrue(ledger.record_risk_state(
            event_id="risk-time-key", state=state, occurred_at=risk_at
        ))
        with self.assertRaisesRegex(LedgerValidationError, "risk-state timestamp"):
            ledger.record_risk_state(
                event_id="risk-time-key", state=state,
                occurred_at="2026-12-05T12:00:21+00:00",
            )
        self.assertTrue(ledger.verify_integrity())

    def test_event_timestamps_require_timezone_and_normalize_to_utc(self):
        ledger = self.make_ledger("100")
        with self.assertRaises(LedgerValidationError):
            ledger.record_position_open(
                event_id="bad-time-text", position_id="bad-1",
                symbol="BTCUSDT", side="LONG", qty="1", entry_price="10",
                occurred_at="tomorrow",
            )
        with self.assertRaises(LedgerValidationError):
            ledger.record_position_open(
                event_id="naive-time", position_id="bad-2",
                symbol="BTCUSDT", side="LONG", qty="1", entry_price="10",
                occurred_at="2026-12-05T07:00:00",
            )
        ledger.record_position_open(
            event_id="valid-time", position_id="valid-1",
            symbol="BTCUSDT", side="LONG", qty="1", entry_price="10",
            occurred_at="2026-12-05T07:00:00+02:00",
        )
        event = ledger.get_event("valid-time")
        self.assertEqual(event["occurred_at"], "2026-12-05T05:00:00.000000Z")
        self.assertTrue(ledger.verify_integrity())

    def test_hash_chain_detects_event_tampering(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-1",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="10",
            entry_fee="0.01",
        )
        ledger._conn.execute("DROP TRIGGER ledger_events_no_update")
        ledger._conn.execute(
            "UPDATE ledger_events SET payload_json = '{}' WHERE event_id = 'open-1'"
        )
        with self.assertRaises(LedgerIntegrityError):
            ledger.verify_integrity()

    def test_projection_tampering_is_detected_by_event_replay(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-1",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="10",
            entry_fee="0.01",
        )
        ledger._conn.execute(
            "UPDATE positions SET remaining_qty = '0.5' WHERE position_id = 'position-1'"
        )
        with self.assertRaises(LedgerIntegrityError):
            ledger.verify_integrity()

    def test_long_protective_stop_risk_and_tightening_are_persisted(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-1",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="2",
            entry_price="100",
            entry_fee="0.1",
            stop_price="98",
        )
        initial = ledger.snapshot({"BTCUSDT": "100"})
        self.assertEqual(initial["open_positions"][0]["stop_risk_usdt"], "4")
        self.assertEqual(initial["open_positions"][0]["stop_price"], "98")

        self.assertTrue(ledger.record_position_stop_update(
            event_id="stop-1",
            position_id="position-1",
            new_stop_price="99",
            reason="trailing stop tightened",
        ))
        tightened = ledger.snapshot({"BTCUSDT": "100"})
        self.assertEqual(tightened["open_positions"][0]["stop_risk_usdt"], "2")
        self.assertEqual(tightened["open_positions"][0]["stop_reason"], "trailing stop tightened")
        self.assertFalse(ledger.record_position_stop_update(
            event_id="stop-1",
            position_id="position-1",
            new_stop_price="99",
            reason="trailing stop tightened",
        ))
        with self.assertRaises(LedgerValidationError):
            ledger.record_position_stop_update(
                event_id="stop-loosen",
                position_id="position-1",
                new_stop_price="98",
                reason="invalid loosening",
            )
        self.assertTrue(ledger.verify_integrity())

    def test_short_protective_stop_tightens_downward(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-short",
            position_id="short-1",
            symbol="ETHUSDT",
            side="SHORT",
            qty="2",
            entry_price="100",
            stop_price="102",
        )
        self.assertEqual(
            ledger.snapshot({"ETHUSDT": "100"})["open_positions"][0]["stop_risk_usdt"],
            "4",
        )
        ledger.record_position_stop_update(
            event_id="short-stop-1",
            position_id="short-1",
            new_stop_price="101",
            reason="short trail",
        )
        self.assertEqual(
            ledger.snapshot({"ETHUSDT": "100"})["open_positions"][0]["stop_risk_usdt"],
            "2",
        )
        with self.assertRaises(LedgerValidationError):
            ledger.record_position_stop_update(
                event_id="short-stop-loosen",
                position_id="short-1",
                new_stop_price="102",
                reason="invalid loosening",
            )
        self.assertTrue(ledger.verify_integrity())

    def test_open_position_rejects_initial_stop_on_wrong_side(self):
        ledger = self.make_ledger("100")
        with self.assertRaises(LedgerValidationError):
            ledger.record_position_open(
                event_id="bad-open",
                position_id="position-1",
                symbol="BTCUSDT",
                side="LONG",
                qty="1",
                entry_price="100",
                stop_price="101",
            )
        self.assertEqual(ledger.snapshot({})["open_position_count"], 0)
        self.assertTrue(ledger.verify_integrity())

    def test_reopen_replays_persisted_account_and_position_state(self):
        ledger = self.make_ledger("250")
        ledger.record_position_open(
            event_id="open-1",
            position_id="position-1",
            symbol="BTCUSDT",
            side="SHORT",
            qty="2",
            entry_price="100",
            entry_fee="0.2",
            stop_price="102",
        )
        ledger.record_position_close(
            event_id="close-1",
            position_id="position-1",
            qty="1",
            exit_price="90",
            exit_fee="0.09",
        )

        reopened = AccountingLedger(self.path, "paper-account")
        self.addCleanup(reopened.close)
        snapshot = reopened.snapshot({"BTCUSDT": "95"})
        self.assertTrue(reopened.verify_integrity())
        self.assertEqual(snapshot["open_position_count"], 1)
        self.assertEqual(snapshot["open_positions"][0]["stop_price"], "102")
        self.assertEqual(snapshot["open_positions"][0]["stop_risk_usdt"], "2")
        self.assertEqual(snapshot["cash"], "259.71")
        self.assertEqual(snapshot["realized_net_pnl"], "9.81")
        self.assertEqual(snapshot["unrealized_net_pnl"], "4.9")
        self.assertEqual(snapshot["equity"], "264.71")
        self.assertEqual(snapshot["total_pnl"], "14.71")

    def test_risk_latch_snapshot_is_durable_and_idempotent(self):
        ledger = self.make_ledger("100")
        governor = RiskGovernor()
        governor.update_equity(
            "85",
            at=datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc),
        )
        state = governor.state_dict()
        self.assertTrue(ledger.record_risk_state(
            event_id="risk-state-1", state=state
        ))
        self.assertFalse(ledger.record_risk_state(
            event_id="risk-state-1", state=state
        ))
        conflicting = dict(state)
        conflicting["emergency_stop_latched"] = False
        with self.assertRaises(LedgerValidationError):
            ledger.record_risk_state(
                event_id="risk-state-1", state=conflicting
            )

        persisted = ledger.latest_risk_state()
        self.assertEqual(persisted, state)
        reopened = AccountingLedger(self.path, "paper-account")
        self.addCleanup(reopened.close)
        restored = RiskGovernor()
        restored.restore_state(reopened.latest_risk_state())
        status = restored.update_equity(
            "100",
            at=datetime(2026, 12, 5, 13, 0, tzinfo=timezone.utc),
        )
        self.assertTrue(status.emergency_stop_latched)
        self.assertTrue(reopened.verify_integrity())

    def test_risk_state_timestamp_cannot_regress_or_become_unknown(self):
        ledger = self.make_ledger("100")
        newest = RiskGovernor()
        newest.update_equity(
            "95", at=datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        )
        newest_state = newest.state_dict()
        self.assertTrue(ledger.record_risk_state(
            event_id="risk-state-newest", state=newest_state
        ))

        older = RiskGovernor()
        older.update_equity(
            "99", at=datetime(2026, 12, 5, 11, 59, tzinfo=timezone.utc)
        )
        with self.assertRaisesRegex(LedgerValidationError, "cannot move backwards"):
            ledger.record_risk_state(
                event_id="risk-state-stale", state=older.state_dict()
            )

        with self.assertRaisesRegex(LedgerValidationError, "cannot become unknown"):
            ledger.record_risk_state(
                event_id="risk-state-unknown-time", state=RiskGovernor().state_dict()
            )

        # An exact retry remains idempotent even after later state has been persisted.
        self.assertFalse(ledger.record_risk_state(
            event_id="risk-state-newest", state=newest_state
        ))
        self.assertEqual(ledger.latest_risk_state(), newest_state)
        self.assertTrue(ledger.verify_integrity())

    def test_risk_state_utc_day_cannot_become_unknown_without_timestamps(self):
        ledger = self.make_ledger("100")
        state = {
            "current_equity": "100",
            "peak_equity": "100",
            "daily_start_equity": "100",
            "utc_day": "2026-12-05",
            "last_update_at": None,
            "emergency_stop_latched": False,
            "daily_loss_paused": False,
        }
        self.assertTrue(ledger.record_risk_state(
            event_id="risk-day-known-first", state=state
        ))
        self.assertTrue(ledger.record_risk_state(
            event_id="risk-day-known-second", state=state
        ))

        unknown_day = dict(state)
        unknown_day["utc_day"] = None
        with self.assertRaisesRegex(
            LedgerValidationError, "UTC day cannot become unknown"
        ):
            ledger.record_risk_state(
                event_id="risk-day-becomes-unknown", state=unknown_day
            )
        self.assertTrue(ledger.verify_integrity())

        def remove_day(payload):
            payload["state"]["utc_day"] = None
            return payload

        self.rewrite_event_payload_and_rebuild_chain(
            ledger, "risk-day-known-second", remove_day
        )
        with self.assertRaisesRegex(
            LedgerIntegrityError, "UTC day cannot become unknown after being established"
        ):
            ledger.verify_integrity()
    def test_risk_state_daily_baseline_cannot_change_without_timestamps(self):
        ledger = self.make_ledger("100")
        state = {
            "current_equity": "100",
            "peak_equity": "100",
            "daily_start_equity": "100",
            "utc_day": "2026-12-05",
            "last_update_at": None,
            "emergency_stop_latched": False,
            "daily_loss_paused": False,
        }
        self.assertTrue(ledger.record_risk_state(
            event_id="risk-baseline-first", state=state
        ))
        self.assertTrue(ledger.record_risk_state(
            event_id="risk-baseline-second", state=state
        ))

        changed = dict(state)
        changed["daily_start_equity"] = "90"
        with self.assertRaisesRegex(
            LedgerValidationError, "daily baseline cannot change within a UTC day"
        ):
            ledger.record_risk_state(
                event_id="risk-baseline-changed", state=changed
            )
        self.assertTrue(ledger.verify_integrity())

        def change_daily_baseline(payload):
            payload["state"]["daily_start_equity"] = "90"
            return payload

        self.rewrite_event_payload_and_rebuild_chain(
            ledger, "risk-baseline-second", change_daily_baseline
        )
        with self.assertRaisesRegex(
            LedgerIntegrityError, "daily baseline cannot change within a UTC day"
        ):
            ledger.verify_integrity()
    def test_risk_state_without_timestamps_cannot_improve_equity(self):
        ledger = self.make_ledger("100")
        state = {
            "current_equity": "100",
            "peak_equity": "100",
            "daily_start_equity": "100",
            "utc_day": "2026-12-05",
            "last_update_at": None,
            "emergency_stop_latched": False,
            "daily_loss_paused": False,
        }
        ledger.record_risk_state(event_id="risk-no-time-first", state=state)
        ledger.record_risk_state(event_id="risk-no-time-second", state=state)

        improved = dict(state)
        improved["current_equity"] = "101"
        improved["peak_equity"] = "101"
        with self.assertRaisesRegex(
            LedgerValidationError, "same-timestamp risk-state equity cannot improve"
        ):
            ledger.record_risk_state(
                event_id="risk-no-time-improvement", state=improved
            )
        self.assertTrue(ledger.verify_integrity())

        def improve_equity(payload):
            payload["state"]["current_equity"] = "101"
            payload["state"]["peak_equity"] = "101"
            return payload

        self.rewrite_event_payload_and_rebuild_chain(
            ledger, "risk-no-time-second", improve_equity
        )
        with self.assertRaisesRegex(
            LedgerIntegrityError, "same-timestamp risk-state equity cannot improve"
        ):
            ledger.verify_integrity()
    def test_same_timestamp_risk_snapshots_cannot_improve_across_instances(self):
        ledger = self.make_ledger("100")
        timestamp = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)

        first = RiskGovernor()
        first.update_equity("95", at=timestamp)
        self.assertTrue(ledger.record_risk_state(
            event_id="risk-same-time-first", state=first.state_dict()
        ))

        more_conservative = RiskGovernor()
        more_conservative.update_equity("90", at=timestamp)
        self.assertTrue(ledger.record_risk_state(
            event_id="risk-same-time-lower", state=more_conservative.state_dict()
        ))
        self.assertEqual(
            ledger.latest_risk_state()["current_equity"], "90"
        )

        stale_instance = RiskGovernor()
        stale_instance.update_equity("92", at=timestamp)
        with self.assertRaisesRegex(
            LedgerValidationError, "same-timestamp risk-state equity cannot improve"
        ):
            ledger.record_risk_state(
                event_id="risk-same-time-improvement",
                state=stale_instance.state_dict(),
            )
        self.assertEqual(ledger.latest_risk_state()["current_equity"], "90")
        self.assertTrue(ledger.verify_integrity())

    def test_same_timestamp_risk_snapshot_cannot_clear_persisted_latches(self):
        ledger = self.make_ledger("100")
        governor = RiskGovernor()
        timestamp = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        governor.update_equity("85", at=timestamp)
        state = governor.state_dict()
        self.assertTrue(state["emergency_stop_latched"])
        self.assertTrue(ledger.record_risk_state(
            event_id="risk-latched-first", state=state
        ))

        attempted_clear = dict(state)
        attempted_clear["emergency_stop_latched"] = False
        with self.assertRaisesRegex(
            LedgerValidationError, "emergency stop cannot be cleared without operator approval"
        ):
            ledger.record_risk_state(
                event_id="risk-latched-clear-at-same-time",
                state=attempted_clear,
            )
        self.assertTrue(ledger.latest_risk_state()["emergency_stop_latched"])
        self.assertTrue(ledger.verify_integrity())

    def test_emergency_latch_cannot_clear_on_a_later_snapshot_without_approval(self):
        ledger = self.make_ledger("100")
        timestamp = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        latched = RiskGovernor(RiskConfig(
            initial_balance="100", emergency_drawdown_pct="0.10",
            max_daily_loss_pct="0.50",
        ))
        latched.update_equity("85", at=timestamp)
        self.assertTrue(ledger.record_risk_state(
            event_id="risk-cross-time-latched", state=latched.state_dict()
        ))

        stale_instance = RiskGovernor(RiskConfig(
            initial_balance="100", emergency_drawdown_pct="0.10",
            max_daily_loss_pct="0.50",
        ))
        stale_instance.update_equity("95", at=timestamp + timedelta(seconds=1))
        with self.assertRaisesRegex(
            LedgerValidationError, "cannot be cleared without operator approval"
        ):
            ledger.record_risk_state(
                event_id="risk-cross-time-clear",
                state=stale_instance.state_dict(),
            )
        self.assertTrue(ledger.latest_risk_state()["emergency_stop_latched"])

    def test_lifetime_risk_peak_cannot_decrease_across_instances(self):
        ledger = self.make_ledger("100")
        timestamp = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        first = RiskGovernor()
        first.update_equity("100", at=timestamp)
        self.assertTrue(ledger.record_risk_state(
            event_id="risk-peak-first", state=first.state_dict()
        ))

        stale_instance = RiskGovernor(RiskConfig(initial_balance="90"))
        stale_instance.update_equity("90", at=timestamp + timedelta(seconds=1))
        with self.assertRaisesRegex(
            LedgerValidationError, "lifetime peak equity cannot decrease"
        ):
            ledger.record_risk_state(
                event_id="risk-peak-regression",
                state=stale_instance.state_dict(),
            )

    def test_daily_loss_pause_can_clear_only_on_positive_new_utc_day_baseline(self):
        ledger = self.make_ledger("100")
        config = RiskConfig(
            initial_balance="100", emergency_drawdown_pct="0.50",
            max_daily_loss_pct="0.10",
        )
        first = RiskGovernor(config)
        first.update_equity(
            "85", at=datetime(2026, 12, 5, 23, 59, tzinfo=timezone.utc)
        )
        self.assertTrue(first.daily_loss_paused)
        self.assertTrue(ledger.record_risk_state(
            event_id="risk-daily-pause-first", state=first.state_dict()
        ))

        first.update_equity(
            "95", at=datetime(2026, 12, 6, 0, 1, tzinfo=timezone.utc)
        )
        self.assertFalse(first.daily_loss_paused)
        self.assertEqual(first.daily_start_equity, Decimal("95"))
        self.assertTrue(ledger.record_risk_state(
            event_id="risk-daily-pause-reset", state=first.state_dict()
        ))
        self.assertFalse(ledger.latest_risk_state()["daily_loss_paused"])
        self.assertTrue(ledger.verify_integrity())

    def test_close_transaction_rolls_back_event_and_projection_after_commit_failure(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="close-rollback-open", position_id="close-rollback-position",
            symbol="BTCUSDT", side="LONG", qty="1",
            entry_price="100", entry_fee="0.1",
            occurred_at="2026-12-05T12:00:00Z",
        )
        before = ledger.snapshot({"BTCUSDT": "100"})
        original_commit = ledger._commit_write_locked

        def fail_close_commit(nested, savepoint):
            if savepoint == "position_close_write":
                raise RuntimeError("injected close commit failure")
            return original_commit(nested, savepoint)

        ledger._commit_write_locked = fail_close_commit
        with self.assertRaisesRegex(RuntimeError, "injected close commit failure"):
            ledger.record_position_close(
                event_id="close-rollback-event",
                position_id="close-rollback-position",
                qty="1", exit_price="101", exit_fee="0.01",
                occurred_at="2026-12-05T12:00:10Z",
            )
        ledger._commit_write_locked = original_commit

        after = ledger.snapshot({"BTCUSDT": "100"})
        self.assertEqual(after["cash"], before["cash"])
        self.assertEqual(after["realized_net_pnl"], before["realized_net_pnl"])
        self.assertEqual(after["open_position_count"], 1)
        self.assertEqual(
            after["open_positions"][0]["remaining_qty"],
            before["open_positions"][0]["remaining_qty"],
        )
        self.assertIsNone(ledger.get_event("close-rollback-event"))
        self.assertTrue(ledger.verify_integrity())

    def test_replay_rejects_invalid_position_side_even_with_rebuilt_hash_chain(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="invalid-side-open", position_id="invalid-side-position",
            symbol="BTCUSDT", side="LONG", qty="1", entry_price="100",
            entry_fee="0", stop_price="98",
        )
        self.rewrite_event_payload_and_rebuild_chain(
            ledger, "invalid-side-open",
            lambda payload: {**payload, "side": "SIDEWAYS"},
        )
        with self.assertRaisesRegex(
            LedgerIntegrityError, "Position-open side must be LONG or SHORT"
        ):
            ledger.verify_integrity()
    def test_v2_execution_write_requires_book_snapshot_and_order_fill_evidence(self):
        ledger = self.make_ledger("1000")
        missing_book = self._symbol_execution_context("BTCUSDT")
        missing_book["model_version"] = "paper-depth-v2"
        with self.assertRaisesRegex(
            LedgerValidationError, "requires a captured market snapshot"
        ):
            ledger.record_position_open(
                event_id="v2-missing-book", position_id="v2-missing-book-position",
                symbol="BTCUSDT", side="LONG", qty="1", entry_price="100",
                entry_fee="0", stop_price="98",
                execution_context=missing_book,
                execution_context_fingerprint=self._context_fingerprint(missing_book),
            )
        captured_book = self._book_execution_context("BTCUSDT")
        with self.assertRaisesRegex(
            LedgerValidationError, "requires per-order fill slices"
        ):
            ledger.record_position_open(
                event_id="v2-missing-fills", position_id="v2-missing-fills-position",
                symbol="BTCUSDT", side="LONG", qty="1", entry_price="100.05",
                entry_fee="0.050025", stop_price="98",
                occurred_at="2026-12-06T16:00:00.100000Z",
                execution_context=captured_book,
                execution_context_fingerprint=self._context_fingerprint(captured_book),
            )
        self.assertEqual(ledger.snapshot({})["open_position_count"], 0)
        self.assertTrue(ledger.verify_integrity())
    def test_open_write_rejects_fill_price_absent_from_captured_ask_book(self):
        ledger = self.make_ledger("1000")
        context = self._book_execution_context("BTCUSDT")
        fingerprint = self._context_fingerprint(context)
        order_fill = self._execution_order_fill("BUY", price="100.10")
        with self.assertRaisesRegex(
            LedgerValidationError, "recorded fill price is absent from the executable book side"
        ):
            ledger.record_position_open(
                event_id="off-book-entry", position_id="off-book-position",
                symbol="BTCUSDT", side="LONG", qty="1", entry_price="100.10",
                entry_fee=order_fill[0]["fee_usdt"], stop_price="98",
                occurred_at="2026-12-06T16:00:00.100000Z",
                execution_order_fills=order_fill, execution_context=context,
                execution_context_fingerprint=fingerprint,
            )
        self.assertEqual(ledger.snapshot({})["open_position_count"], 0)
        self.assertTrue(ledger.verify_integrity())

    def test_replay_rejects_rehashed_entry_fill_price_absent_from_captured_book(self):
        ledger = self.make_ledger("1000")
        context = self._book_execution_context("BTCUSDT")
        fingerprint = self._context_fingerprint(context)
        ledger.record_position_open(
            event_id="replay-off-book-entry", position_id="replay-off-book-position",
            symbol="BTCUSDT", side="LONG", qty="1", entry_price="100.05",
            entry_fee="0.050025", stop_price="98",
            occurred_at="2026-12-06T16:00:00.100000Z",
            execution_order_fills=self._execution_order_fill("BUY"),
            execution_context=context, execution_context_fingerprint=fingerprint,
        )
        bad_fill = self._execution_order_fill("BUY", price="100.10")[0]

        def move_entry_off_book(payload):
            payload["entry_price"] = "100.10"
            payload["entry_fee"] = bad_fill["fee_usdt"]
            payload["cash_delta"] = "-" + bad_fill["fee_usdt"]
            payload["execution_order_fills"] = [bad_fill]
            return payload

        self.rewrite_event_payload_and_rebuild_chain(
            ledger, "replay-off-book-entry", move_entry_off_book
        )
        with self.assertRaisesRegex(
            LedgerIntegrityError, "recorded fill price is absent from the executable book side"
        ):
            ledger.verify_integrity()

    def test_replay_rejects_rehashed_entry_fill_exceeding_depth_participation(self):
        ledger = self.make_ledger("1000")
        context = self._book_execution_context("BTCUSDT")
        fingerprint = self._context_fingerprint(context)
        ledger.record_position_open(
            event_id="replay-over-depth-entry", position_id="replay-over-depth-position",
            symbol="BTCUSDT", side="LONG", qty="1", entry_price="100.05",
            entry_fee="0.050025", stop_price="98",
            occurred_at="2026-12-06T16:00:00.100000Z",
            execution_order_fills=self._execution_order_fill("BUY"),
            execution_context=context, execution_context_fingerprint=fingerprint,
        )
        bad_fills = [
            self._execution_order_fill("BUY", quantity="3")[0],
            self._execution_order_fill("BUY", quantity="3")[0],
        ]
        context["config"]["allow_order_chunking"] = True

        def exceed_depth(payload):
            payload["qty"] = "6"
            payload["requested_qty"] = "6"
            payload["executable_qty"] = "6"
            payload["execution_chunks"] = ["3", "3"]
            payload["unfilled_qty"] = "0"
            payload["entry_price"] = "100.05"
            total_fee = sum((Decimal(item["fee_usdt"]) for item in bad_fills), Decimal("0"))
            payload["entry_fee"] = format(total_fee, "f")
            payload["cash_delta"] = "-" + format(total_fee, "f")
            payload["execution_order_fills"] = bad_fills
            payload["execution_context"] = context
            payload["execution_context_fingerprint"] = self._context_fingerprint(context)
            return payload

        self.rewrite_event_payload_and_rebuild_chain(
            ledger, "replay-over-depth-entry", exceed_depth
        )
        with self.assertRaisesRegex(
            LedgerIntegrityError, "recorded fills exceed captured depth participation"
        ):
            ledger.verify_integrity()

    def test_replay_rejects_skipping_better_priced_available_book_depth(self):
        ledger = self.make_ledger("1000")
        context = self._book_execution_context("BTCUSDT")
        context["market_snapshot"]["asks"].append(
            {"price": "100.10", "quantity": "20"}
        )
        fingerprint = self._context_fingerprint(context)
        ledger.record_position_open(
            event_id="skip-depth-entry", position_id="skip-depth-position",
            symbol="BTCUSDT", side="LONG", qty="1", entry_price="100.05",
            entry_fee="0.050025", stop_price="98",
            occurred_at="2026-12-06T16:00:00.100000Z",
            execution_order_fills=self._execution_order_fill("BUY"),
            execution_context=context, execution_context_fingerprint=fingerprint,
        )
        worse_fill = self._execution_order_fill("BUY", price="100.10")[0]

        def skip_best_level(payload):
            payload["entry_price"] = "100.10"
            payload["entry_fee"] = worse_fill["fee_usdt"]
            payload["cash_delta"] = "-" + worse_fill["fee_usdt"]
            payload["execution_order_fills"] = [worse_fill]
            return payload

        self.rewrite_event_payload_and_rebuild_chain(
            ledger, "skip-depth-entry", skip_best_level
        )
        with self.assertRaisesRegex(
            LedgerIntegrityError, "skipped available better-priced book depth"
        ):
            ledger.verify_integrity()
    def test_replay_rejects_fill_that_violates_captured_execution_policy(self):
        cases = (
            ("max_spread_bps", "5", "book wider than the configured spread limit"),
            ("max_slippage_bps", "1", "exceeds the configured slippage limit"),
            ("max_book_age_ms", 200, "beyond its freshness limit"),
            ("taker_fee_rate", "0.0006", "fees do not match the captured execution policy"),
        )
        for index, (field, value, expected_error) in enumerate(cases):
            with self.subTest(field=field):
                path = os.path.join(self.temp.name, f"execution-policy-fill-{index}.sqlite3")
                ledger = AccountingLedger(path, "paper-account", "1000")
                self.addCleanup(ledger.close)
                context = self._book_execution_context("BTCUSDT")
                fingerprint = self._context_fingerprint(context)
                event_id = f"execution-policy-fill-{index}"
                ledger.record_position_open(
                    event_id=event_id, position_id=f"execution-policy-position-{index}",
                    symbol="BTCUSDT", side="LONG", qty="1", entry_price="100.05",
                    entry_fee="0.050025", stop_price="98",
                    occurred_at="2026-12-06T16:00:00.100000Z",
                    execution_order_fills=self._execution_order_fill("BUY"),
                    execution_context=context, execution_context_fingerprint=fingerprint,
                )

                def tamper_policy(payload):
                    payload["execution_context"]["config"][field] = value
                    payload["execution_context_fingerprint"] = self._context_fingerprint(
                        payload["execution_context"]
                    )
                    return payload

                self.rewrite_event_payload_and_rebuild_chain(ledger, event_id, tamper_policy)
                with self.assertRaisesRegex(LedgerIntegrityError, expected_error):
                    ledger.verify_integrity()
    def test_replay_rejects_rehashed_close_fill_from_wrong_book_side(self):
        ledger = self.make_ledger("1000")
        ledger.record_position_open(
            event_id="wrong-side-close-open", position_id="wrong-side-close-position",
            symbol="BTCUSDT", side="LONG", qty="1", entry_price="100",
            entry_fee="0", stop_price="98",
            occurred_at="2026-12-06T15:59:59.000000Z",
        )
        context = self._book_execution_context("BTCUSDT")
        fingerprint = self._context_fingerprint(context)
        ledger.record_position_close(
            event_id="wrong-side-close", position_id="wrong-side-close-position",
            qty="1", exit_price="99.95", exit_fee="0.049975",
            occurred_at="2026-12-06T16:00:00.100000Z",
            execution_order_fills=self._execution_order_fill("SELL"),
            execution_context=context, execution_context_fingerprint=fingerprint,
        )
        bad_fill = self._execution_order_fill("SELL", price="100.05")[0]

        def move_close_to_ask(payload):
            payload["exit_price"] = "100.05"
            payload["exit_fee"] = bad_fill["fee_usdt"]
            payload["execution_order_fills"] = [bad_fill]
            return payload

        self.rewrite_event_payload_and_rebuild_chain(
            ledger, "wrong-side-close", move_close_to_ask
        )
        with self.assertRaisesRegex(
            LedgerIntegrityError, "recorded fill price is absent from the executable book side"
        ):
            ledger.verify_integrity()
    def test_open_write_rejects_reusing_book_side_when_execution_policy_changes(self):
        ledger = self.make_ledger("1000")
        first_context = self._book_execution_context("BTCUSDT")
        first_fingerprint = self._context_fingerprint(first_context)
        ledger.record_position_open(
            event_id="book-side-open-a", position_id="book-side-position-a",
            symbol="BTCUSDT", side="LONG", qty="1", entry_price="100.05",
            entry_fee="0.050025", stop_price="98",
            occurred_at="2026-12-06T16:00:00.100000Z",
            execution_order_fills=self._execution_order_fill("BUY"),
            execution_context=first_context,
            execution_context_fingerprint=first_fingerprint,
        )
        changed_policy = self._book_execution_context("BTCUSDT")
        changed_policy["config"]["max_book_age_ms"] = 3000
        changed_fingerprint = self._context_fingerprint(changed_policy)
        with self.assertRaisesRegex(
            LedgerValidationError, "captured order-book side was already used"
        ):
            ledger.record_position_open(
                event_id="book-side-open-b", position_id="book-side-position-b",
                symbol="BTCUSDT", side="LONG", qty="1", entry_price="100.05",
                entry_fee="0.050025", stop_price="98",
                occurred_at="2026-12-06T16:00:00.100000Z",
                execution_order_fills=self._execution_order_fill("BUY"),
                execution_context=changed_policy,
                execution_context_fingerprint=changed_fingerprint,
            )
        # The same captured book has separate bid and ask liquidity; an opposite
        # execution side is allowed once, rather than globally blacklisting it.
        ledger.record_position_open(
            event_id="book-side-open-short", position_id="book-side-position-short",
            symbol="BTCUSDT", side="SHORT", qty="1", entry_price="99.95",
            entry_fee="0.049975", stop_price="102",
            occurred_at="2026-12-06T16:00:00.100000Z",
            execution_order_fills=self._execution_order_fill("SELL"),
            execution_context=first_context,
            execution_context_fingerprint=first_fingerprint,
        )
        self.assertEqual(ledger.snapshot({})["open_position_count"], 2)
        self.assertTrue(ledger.verify_integrity())

    def test_concurrent_entries_across_connections_cannot_reuse_book_side(self):
        ledger_a = self.make_ledger("1000")
        ledger_b = AccountingLedger(self.path, "paper-account", "1000")
        self.addCleanup(ledger_b.close)
        context = self._book_execution_context("BTCUSDT")
        fingerprint = self._context_fingerprint(context)
        barrier = threading.Barrier(2)

        def attempt(ledger, suffix):
            barrier.wait(timeout=5)
            try:
                inserted = ledger.record_position_open(
                    event_id=f"concurrent-book-open-{suffix}",
                    position_id=f"concurrent-book-position-{suffix}",
                    symbol="BTCUSDT", side="LONG", qty="1",
                    entry_price="100.05", entry_fee="0.050025", stop_price="98",
                    occurred_at="2026-12-06T16:00:00.100000Z",
                    execution_order_fills=self._execution_order_fill("BUY"),
                    execution_context=context,
                    execution_context_fingerprint=fingerprint,
                )
                return ("OPENED" if inserted else "DUPLICATE", "")
            except LedgerValidationError as exc:
                return ("BLOCKED", str(exc))

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = tuple(pool.map(
                lambda item: attempt(*item),
                ((ledger_a, "a"), (ledger_b, "b")),
            ))
        self.assertEqual(sorted(result[0] for result in results), ["BLOCKED", "OPENED"])
        self.assertTrue(all(
            "captured order-book side was already used" in message
            for status, message in results if status == "BLOCKED"
        ))
        self.assertEqual(ledger_a.snapshot({})["open_position_count"], 1)
        self.assertTrue(ledger_a.verify_integrity())
        self.assertTrue(ledger_b.verify_integrity())
    def test_replay_rejects_reuse_of_one_open_book_side_across_policy_changes(self):
        ledger = self.make_ledger("1000")
        first_context = self._book_execution_context("BTCUSDT")
        second_context = self._book_execution_context(
            "BTCUSDT", captured_at="2026-12-06T16:00:01.000000Z"
        )
        second_context["config"]["max_book_age_ms"] = 3000
        first_fingerprint = self._context_fingerprint(first_context)
        second_fingerprint = self._context_fingerprint(second_context)
        for event_id, position_id, context, fingerprint, occurred_at in (
            ("replay-book-open-a", "replay-book-position-a", first_context, first_fingerprint, "2026-12-06T16:00:00.100000Z"),
            ("replay-book-open-b", "replay-book-position-b", second_context, second_fingerprint, "2026-12-06T16:00:01.100000Z"),
        ):
            ledger.record_position_open(
                event_id=event_id, position_id=position_id, symbol="BTCUSDT",
                side="LONG", qty="1", entry_price="100.05", entry_fee="0.050025",
                stop_price="98", occurred_at=occurred_at,
                execution_order_fills=self._execution_order_fill("BUY"),
                execution_context=context,
                execution_context_fingerprint=fingerprint,
            )
        self.assertTrue(ledger.verify_integrity())

        def reuse_first_book(payload):
            payload["execution_context"] = first_context
            payload["execution_context_fingerprint"] = first_fingerprint
            return payload

        self.rewrite_event_payload_and_rebuild_chain(
            ledger, "replay-book-open-b", reuse_first_book
        )
        with self.assertRaisesRegex(
            LedgerIntegrityError, "Captured order-book side was reused"
        ):
            ledger.verify_integrity()

    def test_replay_rejects_reuse_of_one_close_book_side_across_policy_changes(self):
        ledger = self.make_ledger("1000")
        for position_id in ("replay-close-side-a", "replay-close-side-b"):
            ledger.record_position_open(
                event_id=f"{position_id}-open", position_id=position_id,
                symbol="BTCUSDT", side="LONG", qty="1", entry_price="100",
                entry_fee="0", stop_price="98",
                occurred_at="2026-12-06T15:59:59.000000Z",
            )
        first_context = self._book_execution_context("BTCUSDT")
        second_context = self._book_execution_context(
            "BTCUSDT", captured_at="2026-12-06T16:00:01.000000Z"
        )
        second_context["config"]["max_book_age_ms"] = 3000
        first_fingerprint = self._context_fingerprint(first_context)
        second_fingerprint = self._context_fingerprint(second_context)
        ledger.record_position_close(
            event_id="replay-close-side-a-close", position_id="replay-close-side-a",
            qty="1", exit_price="99.95", exit_fee="0.049975",
            occurred_at="2026-12-06T16:00:00.100000Z",
            execution_order_fills=self._execution_order_fill("SELL"),
            execution_context=first_context,
            execution_context_fingerprint=first_fingerprint,
        )
        ledger.record_position_close(
            event_id="replay-close-side-b-close", position_id="replay-close-side-b",
            qty="1", exit_price="99.95", exit_fee="0.049975",
            occurred_at="2026-12-06T16:00:01.100000Z",
            execution_order_fills=self._execution_order_fill("SELL"),
            execution_context=second_context,
            execution_context_fingerprint=second_fingerprint,
        )
        self.assertTrue(ledger.verify_integrity())

        def reuse_first_book(payload):
            payload["execution_context"] = first_context
            payload["execution_context_fingerprint"] = first_fingerprint
            return payload

        self.rewrite_event_payload_and_rebuild_chain(
            ledger, "replay-close-side-b-close", reuse_first_book
        )
        with self.assertRaisesRegex(
            LedgerIntegrityError, "Captured order-book side was reused"
        ):
            ledger.verify_integrity()
    def test_close_write_rejects_reusing_book_side_when_policy_changes(self):
        ledger = self.make_ledger("1000")
        for position_id in ("book-close-side-a", "book-close-side-b"):
            ledger.record_position_open(
                event_id=f"{position_id}-open", position_id=position_id,
                symbol="BTCUSDT", side="LONG", qty="1", entry_price="100",
                entry_fee="0", stop_price="98",
                occurred_at="2026-12-06T15:59:59.000000Z",
            )
        first_context = self._book_execution_context("BTCUSDT")
        first_fingerprint = self._context_fingerprint(first_context)
        ledger.record_position_close(
            event_id="book-close-side-a-close", position_id="book-close-side-a",
            qty="1", exit_price="99.95", exit_fee="0.049975",
            occurred_at="2026-12-06T16:00:00.100000Z",
            execution_order_fills=self._execution_order_fill("SELL"),
            execution_context=first_context,
            execution_context_fingerprint=first_fingerprint,
        )
        changed_policy = self._book_execution_context("BTCUSDT")
        changed_policy["config"]["max_book_age_ms"] = 3000
        with self.assertRaisesRegex(
            LedgerValidationError, "captured order-book side was already used"
        ):
            ledger.record_position_close(
                event_id="book-close-side-b-close", position_id="book-close-side-b",
                qty="1", exit_price="99.95", exit_fee="0.049975",
                occurred_at="2026-12-06T16:00:00.100000Z",
                execution_order_fills=self._execution_order_fill("SELL"),
                execution_context=changed_policy,
                execution_context_fingerprint=self._context_fingerprint(changed_policy),
            )
        self.assertEqual(ledger.snapshot({})["open_position_count"], 1)
        self.assertTrue(ledger.verify_integrity())
    def test_close_write_rejects_reusing_captured_book_context_across_positions(self):
        ledger = self.make_ledger("1000")
        for position_id in ("write-context-a", "write-context-b"):
            ledger.record_position_open(
                event_id=f"{position_id}-open",
                position_id=position_id,
                symbol="BTCUSDT", side="LONG", qty="1",
                entry_price="100", entry_fee="0", stop_price="98",
            )
        context = self._symbol_execution_context("BTCUSDT")
        fingerprint = self._context_fingerprint(context)
        ledger.record_position_close(
            event_id="write-context-a-close",
            position_id="write-context-a",
            qty="1", exit_price="99.95", exit_fee="0",
            execution_context=context,
            execution_context_fingerprint=fingerprint,
        )
        with self.assertRaisesRegex(
            LedgerValidationError,
            "execution context was already used for a close on this symbol",
        ):
            ledger.record_position_close(
                event_id="write-context-b-close",
                position_id="write-context-b",
                qty="1", exit_price="99.95", exit_fee="0",
                execution_context=context,
                execution_context_fingerprint=fingerprint,
            )
        snapshot = ledger.snapshot({"BTCUSDT": "100"})
        self.assertEqual(snapshot["open_position_count"], 1)
        self.assertEqual(
            snapshot["open_positions"][0]["position_id"],
            "write-context-b",
        )
        self.assertTrue(ledger.verify_integrity())

    def test_replay_rejects_reuse_of_one_close_execution_context_across_positions(self):
        ledger = self.make_ledger("1000")
        for position_id in ("close-context-a", "close-context-b"):
            ledger.record_position_open(
                event_id=f"{position_id}-open",
                position_id=position_id,
                symbol="BTCUSDT", side="LONG", qty="1",
                entry_price="100", entry_fee="0", stop_price="98",
            )
        first_context = self._symbol_execution_context("BTCUSDT")
        second_context = self._symbol_execution_context("BTCUSDT")
        second_context["config"]["max_book_age_ms"] = 2001
        first_fingerprint = self._context_fingerprint(first_context)
        second_fingerprint = self._context_fingerprint(second_context)
        ledger.record_position_close(
            event_id="close-context-a-close",
            position_id="close-context-a",
            qty="1", exit_price="99.95", exit_fee="0",
            execution_context=first_context,
            execution_context_fingerprint=first_fingerprint,
        )
        ledger.record_position_close(
            event_id="close-context-b-close",
            position_id="close-context-b",
            qty="1", exit_price="99.95", exit_fee="0",
            execution_context=second_context,
            execution_context_fingerprint=second_fingerprint,
        )
        self.assertTrue(ledger.verify_integrity())

        def reuse_first_context(payload):
            payload["execution_context"] = first_context
            payload["execution_context_fingerprint"] = first_fingerprint
            return payload

        self.rewrite_event_payload_and_rebuild_chain(
            ledger, "close-context-b-close", reuse_first_context
        )
        with self.assertRaisesRegex(
            LedgerIntegrityError, "execution context was reused for multiple closes"
        ):
            ledger.verify_integrity()

    def test_risk_state_write_must_latch_threshold_breaches_under_durable_policy(self):
        ledger = self.make_ledger("100")
        ledger.record_risk_policy_config(
            event_id="risk-threshold-policy",
            config={
                "initial_balance": "100",
                "risk_per_trade_pct": "0.0035",
                "max_portfolio_stop_risk_pct": "0.05",
                "max_daily_loss_pct": "0.50",
                "emergency_drawdown_pct": "0.15",
                "max_leverage": "3",
                "min_notional": "5",
                "max_daily_trades": 0,
                "max_same_symbol": 0,
                "correlation_limit": 0,
            },
        )
        invalid_state = {
            "current_equity": "80",
            "peak_equity": "100",
            "daily_start_equity": "100",
            "utc_day": "2026-12-05",
            "last_update_at": "2026-12-05T12:00:00Z",
            "emergency_stop_latched": False,
            "daily_loss_paused": False,
        }
        with self.assertRaisesRegex(
            LedgerValidationError, "emergency latch is inconsistent"
        ):
            ledger.record_risk_state(
                event_id="risk-threshold-invalid-state",
                state=invalid_state,
                occurred_at="2026-12-05T12:00:00Z",
            )
        self.assertIsNone(ledger.get_event("risk-threshold-invalid-state"))
        self.assertTrue(ledger.verify_integrity())

    def test_replay_rejects_risk_state_missing_a_hard_threshold_latch(self):
        ledger = self.make_ledger("100")
        config = {
            "initial_balance": "100",
            "risk_per_trade_pct": "0.0035",
            "max_portfolio_stop_risk_pct": "0.05",
            "max_daily_loss_pct": "0.50",
            "emergency_drawdown_pct": "0.15",
            "max_leverage": "3",
            "min_notional": "5",
            "max_daily_trades": 0,
            "max_same_symbol": 0,
            "correlation_limit": 0,
        }
        ledger.record_risk_policy_config(
            event_id="risk-replay-threshold-policy", config=config,
        )
        ledger.record_risk_state(
            event_id="risk-replay-threshold-state",
            state={
                "current_equity": "95",
                "peak_equity": "100",
                "daily_start_equity": "100",
                "utc_day": "2026-12-05",
                "last_update_at": "2026-12-05T12:00:00Z",
                "emergency_stop_latched": False,
                "daily_loss_paused": False,
            },
            occurred_at="2026-12-05T12:00:00Z",
        )
        self.assertTrue(ledger.verify_integrity())

        def tamper_state(payload):
            payload["state"]["current_equity"] = "80"
            return payload

        self.rewrite_event_payload_and_rebuild_chain(
            ledger, "risk-replay-threshold-state", tamper_state
        )
        with self.assertRaisesRegex(
            LedgerIntegrityError, "emergency latch is inconsistent"
        ):
            ledger.verify_integrity()

    def test_risk_policy_is_idempotent_immutable_and_replay_verified(self):
        ledger = self.make_ledger("100")
        config = {
            "initial_balance": "100",
            "risk_per_trade_pct": "0.0035",
            "max_portfolio_stop_risk_pct": "0.05",
            "max_daily_loss_pct": "0.50",
            "emergency_drawdown_pct": "0.15",
            "max_leverage": "3",
            "min_notional": "5",
            "max_daily_trades": 10,
            "max_same_symbol": 2,
            "correlation_limit": 0,
        }
        self.assertTrue(ledger.record_risk_policy_config(
            event_id="risk-policy-config:v1", config=config,
        ))
        self.assertFalse(ledger.record_risk_policy_config(
            event_id="risk-policy-config:v1", config=config,
        ))
        changed = dict(config)
        changed["max_leverage"] = "2"
        with self.assertRaisesRegex(
            LedgerValidationError, "risk policy configuration conflicts"
        ):
            ledger.record_risk_policy_config(
                event_id="risk-policy-config:v1", config=changed,
            )
        self.assertTrue(ledger.verify_integrity())

        def tamper_policy(payload):
            payload["config"]["max_daily_loss_pct"] = "0.9"
            return payload

        self.rewrite_event_payload_and_rebuild_chain(
            ledger, "risk-policy-config:v1", tamper_policy
        )
        with self.assertRaisesRegex(
            LedgerIntegrityError, "Risk policy fingerprint mismatch"
        ):
            ledger.verify_integrity()

    def test_correlation_policy_is_idempotent_immutable_and_replay_verified(self):
        ledger = self.make_ledger("100")
        groups = {"BTCUSDT": "MAJOR", "ETHUSDT": "MAJOR"}
        self.assertTrue(ledger.record_correlation_policy_config(
            event_id="correlation-policy-config:v1",
            correlation_limit=2,
            groups=groups,
        ))
        self.assertFalse(ledger.record_correlation_policy_config(
            event_id="correlation-policy-config:v1",
            correlation_limit=2,
            groups=groups,
        ))
        with self.assertRaisesRegex(
            LedgerValidationError, "correlation policy configuration conflicts"
        ):
            ledger.record_correlation_policy_config(
                event_id="correlation-policy-config:v1",
                correlation_limit=2,
                groups={"BTCUSDT": "ALT", "ETHUSDT": "MAJOR"},
            )
        self.assertTrue(ledger.verify_integrity())

        def tamper_group(payload):
            payload["groups"]["BTCUSDT"] = "ALT"
            return payload

        self.rewrite_event_payload_and_rebuild_chain(
            ledger, "correlation-policy-config:v1", tamper_group
        )
        with self.assertRaisesRegex(
            LedgerIntegrityError, "Correlation policy fingerprint mismatch"
        ):
            ledger.verify_integrity()

    def test_risk_state_schema_is_validated_before_append(self):
        ledger = self.make_ledger("100")
        missing_equity = RiskGovernor().state_dict()
        del missing_equity["peak_equity"]
        with self.assertRaisesRegex(LedgerValidationError, "risk peak_equity"):
            ledger.record_risk_state(
                event_id="risk-state-missing-equity", state=missing_equity
            )

        invalid_latch = RiskGovernor().state_dict()
        invalid_latch["daily_loss_paused"] = "false"
        with self.assertRaisesRegex(LedgerValidationError, "latch values must be booleans"):
            ledger.record_risk_state(
                event_id="risk-state-invalid-latch", state=invalid_latch
            )
        self.assertEqual(len(ledger.events()), 1)
        self.assertTrue(ledger.verify_integrity())

    def test_risk_state_replay_rejects_timestamp_regression(self):
        ledger = self.make_ledger("100")
        newest = RiskGovernor()
        newest.update_equity(
            "95", at=datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        )
        ledger.record_risk_state(
            event_id="risk-replay-newest", state=newest.state_dict()
        )
        older = RiskGovernor()
        older.update_equity(
            "99", at=datetime(2026, 12, 5, 11, 59, tzinfo=timezone.utc)
        )
        with ledger._lock:
            ledger._conn.execute("BEGIN IMMEDIATE")
            ledger._insert_event_locked(
                "risk-replay-stale-bypass",
                "RISK_STATE_SNAPSHOT",
                {"state": older.state_dict()},
                "2026-12-05T12:01:00+00:00",
            )
            ledger._conn.execute("COMMIT")
        with self.assertRaisesRegex(LedgerIntegrityError, "timestamps moved backwards"):
            ledger.verify_integrity()

    def test_risk_state_replay_rejects_same_timestamp_risk_improvement(self):
        ledger = self.make_ledger("100")
        timestamp = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        first = RiskGovernor()
        first.update_equity("95", at=timestamp)
        ledger.record_risk_state(
            event_id="risk-replay-same-time-first", state=first.state_dict()
        )

        stale_instance = RiskGovernor()
        stale_instance.update_equity("99", at=timestamp)
        with ledger._lock:
            ledger._conn.execute("BEGIN IMMEDIATE")
            ledger._insert_event_locked(
                "risk-replay-same-time-improvement",
                "RISK_STATE_SNAPSHOT",
                {"state": stale_instance.state_dict()},
                "2026-12-05T12:00:01+00:00",
            )
            ledger._conn.execute("COMMIT")
        with self.assertRaisesRegex(
            LedgerIntegrityError, "same-timestamp risk-state equity cannot improve"
        ):
            ledger.verify_integrity()

    def test_risk_state_utc_day_is_checked_after_timezone_normalization(self):
        ledger = self.make_ledger("100")
        governor = RiskGovernor()
        governor.update_equity(
            "95", at=datetime(2026, 12, 4, 23, 0, tzinfo=timezone.utc)
        )
        state = governor.state_dict()
        state["last_update_at"] = "2026-12-05T01:00:00+02:00"
        self.assertTrue(ledger.record_risk_state(
            event_id="risk-state-offset-valid", state=state
        ))
        self.assertTrue(ledger.verify_integrity())

        bad_state = dict(state)
        bad_state["utc_day"] = "2026-12-05"
        with self.assertRaisesRegex(LedgerValidationError, "UTC day does not match"):
            ledger.record_risk_state(
                event_id="risk-state-offset-invalid", state=bad_state
            )

    def test_close_request_cannot_exceed_remaining_or_mislabel_close_all(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="close-request-validation-open",
            position_id="close-request-validation-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="2",
            entry_price="100",
            entry_fee="0",
            stop_price="99",
        )
        with self.assertRaisesRegex(LedgerValidationError, "requested close quantity exceeds"):
            ledger.record_position_close(
                event_id="close-request-too-large",
                position_id="close-request-validation-position",
                qty="1",
                requested_qty="3",
                exit_price="100",
                exit_fee="0",
            )
        with self.assertRaisesRegex(LedgerValidationError, "close_all requested quantity must equal"):
            ledger.record_position_close(
                event_id="close-all-request-too-small",
                position_id="close-request-validation-position",
                qty="1",
                requested_qty="1",
                close_all=True,
                exit_price="100",
                exit_fee="0",
            )
        snapshot = ledger.snapshot({"BTCUSDT": "100"})
        self.assertEqual(snapshot["open_positions"][0]["remaining_qty"], "2")
        self.assertEqual(snapshot["cash"], "100")
        self.assertTrue(ledger.verify_integrity())

    def test_replay_rejects_stop_update_timestamp_backdated_before_close(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="replay-stop-order-open",
            position_id="replay-stop-order-position",
            symbol="BTCUSDT", side="LONG", qty="2",
            entry_price="100", entry_fee="0", stop_price="98",
            occurred_at="2026-12-05T12:00:00Z",
        )
        ledger.record_position_close(
            event_id="replay-stop-order-close",
            position_id="replay-stop-order-position",
            qty="1", exit_price="101",
            occurred_at="2026-12-05T12:00:20Z",
        )
        ledger.record_position_stop_update(
            event_id="replay-stop-order-update",
            position_id="replay-stop-order-position",
            new_stop_price="99", reason="trailing",
            occurred_at="2026-12-05T12:00:21Z",
        )
        event = ledger.get_event("replay-stop-order-update")
        invalid_payload = dict(event["payload"])
        with ledger._lock:
            ledger._conn.execute("DROP TRIGGER IF EXISTS ledger_events_no_delete")
            ledger._conn.execute("BEGIN IMMEDIATE")
            ledger._conn.execute(
                "DELETE FROM ledger_events WHERE event_id = ?",
                ("replay-stop-order-update",),
            )
            ledger._insert_event_locked(
                "replay-stop-order-update",
                "POSITION_STOP_UPDATED",
                invalid_payload,
                "2026-12-05T12:00:19.000000Z",
            )
            ledger._conn.execute("COMMIT")
        with self.assertRaisesRegex(
            LedgerIntegrityError,
            "Stop-update timestamp predates a close event",
        ):
            ledger.verify_integrity()

    def test_replay_rejects_close_request_larger_than_remaining_quantity(self):
        ledger = self.make_ledger("100")
        opened_at = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        ledger.record_position_open(
            event_id="replay-close-request-open",
            position_id="replay-close-request-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="2",
            entry_price="100",
            entry_fee="0",
            stop_price="99",
            occurred_at=opened_at.isoformat(),
        )
        invalid_payload = {
            "position_id": "replay-close-request-position",
            "qty": "1",
            "requested_qty": "3",
            "unfilled_qty": "2",
            "close_all": False,
            "exit_price": "100",
            "gross_pnl": "0",
            "exit_fee": "0",
            "entry_fee_allocated": "0",
            "event_net_pnl": "0",
            "cash_delta": "0",
            "remaining_qty_after": "1",
            "remaining_entry_fee_after": "0",
            "closed": False,
        }
        with ledger._lock:
            ledger._conn.execute("BEGIN IMMEDIATE")
            ledger._insert_event_locked(
                "replay-close-request-invalid",
                "POSITION_PARTIALLY_CLOSED",
                invalid_payload,
                (opened_at + timedelta(seconds=1)).isoformat(),
            )
            ledger._conn.execute("COMMIT")
        with self.assertRaisesRegex(
            LedgerIntegrityError, "requested quantity exceeds remaining"
        ):
            ledger.verify_integrity()

    def test_external_cash_reconciliation_reports_difference(self):
        ledger = self.make_ledger("100")
        ledger.record_position_open(
            event_id="open-1",
            position_id="position-1",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="10",
            entry_fee="0.1",
        )
        matched = ledger.reconcile_cash("99.9")
        mismatched = ledger.reconcile_cash("99.8")
        self.assertTrue(matched["matches"])
        self.assertFalse(mismatched["matches"])
        self.assertEqual(mismatched["difference"], "-0.1")

    def test_schema_v1_migrates_protective_stop_columns(self):
        ledger = AccountingLedger(self.path, "paper-account", "100")
        ledger.record_position_open(
            event_id="legacy-open",
            position_id="legacy-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="1",
            entry_price="100",
            entry_fee="0.01",
        )
        ledger.close()

        connection = sqlite3.connect(self.path)
        try:
            connection.execute("ALTER TABLE positions DROP COLUMN stop_reason")
            connection.execute("ALTER TABLE positions DROP COLUMN stop_price")
            connection.execute(
                "UPDATE meta SET value = '1' WHERE key = 'schema_version'"
            )
            connection.commit()
        finally:
            connection.close()

        migrated = AccountingLedger(self.path, "paper-account")
        self.addCleanup(migrated.close)
        snapshot = migrated.snapshot({"BTCUSDT": "100"})
        self.assertEqual(snapshot["open_position_count"], 1)
        self.assertIsNone(snapshot["open_positions"][0]["stop_price"])
        self.assertTrue(migrated.verify_integrity())

    def test_initial_balance_cannot_be_silently_changed(self):
        ledger = self.make_ledger("100")
        with self.assertRaises(LedgerValidationError):
            AccountingLedger(self.path, "paper-account", "200")

    def test_ledger_events_are_append_only(self):
        ledger = self.make_ledger("100")
        with self.assertRaises(sqlite3.IntegrityError):
            ledger._conn.execute(
                "UPDATE ledger_events SET payload_json = '{}' WHERE event_id LIKE 'account-init:%'"
            )
        with self.assertRaises(sqlite3.IntegrityError):
            ledger._conn.execute(
                "DELETE FROM ledger_events WHERE event_id LIKE 'account-init:%'"
            )


def sqlite_decimal(value):
    from decimal import Decimal
    return Decimal(str(value))


if __name__ == "__main__":
    unittest.main(verbosity=2)
