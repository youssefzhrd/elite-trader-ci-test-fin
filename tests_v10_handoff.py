"""Tests for explicit, fail-closed candidate-to-paper-engine handoff."""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import tempfile
import unittest
from pathlib import Path
from types import MappingProxyType

from elite_trader_v10.accounting import AccountingLedger
from elite_trader_v10.execution import ExecutionConfig, OrderBookSnapshot, PaperExecutionSimulator
from elite_trader_v10.handoff import PaperCandidateExecutor, PaperHandoffJournalError
from elite_trader_v10.journal import DecisionJournal, JournalAppend
from elite_trader_v10.paper_engine import PaperTradingEngine
from elite_trader_v10.pipeline import DecisionPipeline
from elite_trader_v10.risk import RiskConfig, RiskGovernor
from tests_v10_intelligence import make_cycle


class FailResultJournal(DecisionJournal):
    def __init__(self, path):
        self.fail_result_events = False
        super().__init__(path)

    def append(self, item):
        return DecisionJournal.append_batch(self, (item,))[0]

    def append_batch(self, items):
        entries = tuple(items)
        if self.fail_result_events and any(
            item.event_type in ("RISK_DECISION", "PAPER_EXECUTION_RESULT")
            for item in entries
        ):
            raise RuntimeError("simulated result-journal outage")
        return DecisionJournal.append_batch(self, entries)


class PaperCandidateExecutorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.journal = DecisionJournal(self.root / "journal.sqlite3")
        self.ledger = AccountingLedger(self.root / "ledger.sqlite3", "handoff-account", "100")
        self.engine = PaperTradingEngine(
            self.ledger,
            RiskGovernor(RiskConfig(
                initial_balance="100",
                risk_per_trade_pct="0.01",
                max_portfolio_stop_risk_pct="0.05",
                max_daily_loss_pct="0.50",
                emergency_drawdown_pct="0.50",
            )),
            PaperExecutionSimulator(ExecutionConfig(
                max_spread_bps="30",
                max_slippage_bps="50",
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                depth_participation_rate="1",
            )),
        )
        cycle, item = make_cycle("BTCUSDT", kind="bull")
        book = OrderBookSnapshot(
            symbol="BTCUSDT",
            bids=(("114.9", "20"),),
            asks=(("115.1", "20"),),
            mark_price="115",
            captured_at=cycle.created_at,
            mark_price_at=cycle.created_at,
        )
        item = replace(item, order_book=book)
        self.cycle = replace(cycle, results=MappingProxyType({"BTCUSDT": item}))
        self.pipeline_result = DecisionPipeline(journal=self.journal).run(self.cycle)
        self.executor = PaperCandidateExecutor(self.journal)
        selected = [
            x for x in self.pipeline_result.candidate_batch.records
            if x.disposition == "SELECTED"
        ]
        self.assertTrue(selected)
        self.candidate_id = selected[0].candidate_id

    def tearDown(self):
        try:
            self.journal.close()
        except Exception:
            pass
        self.ledger.close()
        self.temp.cleanup()

    def test_unvalidated_candidate_requires_explicit_paper_research_opt_in(self):
        result = self.executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="blocked-unvalidated", position_id="blocked-position",
            requested_notional="20",
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "STRATEGY_NOT_VALIDATED")
        self.assertIsNone(result.engine_result)
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_selected_candidate_passes_through_independent_paper_engine_risk_gate(self):
        result = self.executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="paper-open-1", position_id="paper-position-1",
            requested_notional="20", allow_unvalidated_paper=True,
        )
        self.assertTrue(result.accepted, result.reason)
        self.assertEqual(result.journal_status, "COMPLETE")
        self.assertIsNotNone(result.engine_result.risk_decision)
        self.assertTrue(result.engine_result.risk_decision.approved)
        snapshot = self.ledger.snapshot({"BTCUSDT": "115"})
        self.assertEqual(snapshot["open_position_count"], 1)
        self.assertTrue(self.ledger.verify_integrity())
        event_types = [x.event_type for x in self.journal.read()]
        self.assertIn("PAPER_EXECUTION_REQUEST", event_types)
        self.assertIn("RISK_DECISION", event_types)
        self.assertIn("PAPER_EXECUTION_RESULT", event_types)

    def test_candidate_must_be_selected_by_ranker(self):
        result = self.executor.execute_selected(
            self.pipeline_result, "not-a-selected-id", self.engine,
            event_id="not-selected", position_id="not-selected-position",
            allow_unvalidated_paper=True,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "CANDIDATE_NOT_SELECTED")
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_journal_request_failure_prevents_engine_call(self):
        self.journal.close()
        with self.assertRaises(PaperHandoffJournalError):
            self.executor.execute_selected(
                self.pipeline_result, self.candidate_id, self.engine,
                event_id="journal-down", position_id="journal-down-position",
                allow_unvalidated_paper=True,
            )
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_successful_retry_does_not_duplicate_position(self):
        first = self.executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="idempotent-open", position_id="idempotent-position",
            requested_notional="20", allow_unvalidated_paper=True,
        )
        self.assertTrue(first.accepted, first.reason)
        ledger_event_count = len(self.ledger.events())
        second = self.executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="idempotent-open", position_id="idempotent-position",
            requested_notional="20", allow_unvalidated_paper=True,
        )
        self.assertTrue(second.accepted)
        self.assertEqual(second.journal_status, "ALREADY_JOURNALED")
        self.assertEqual(len(self.ledger.events()), ledger_event_count)
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 1)

    def test_restart_reconciles_position_when_result_journaling_failed_after_engine_open(self):
        failing_journal = FailResultJournal(self.root / "recovery-journal.sqlite3")
        pipeline_result = DecisionPipeline(journal=failing_journal).run(self.cycle)
        executor = PaperCandidateExecutor(failing_journal)
        failing_journal.fail_result_events = True
        result = executor.execute_selected(
            pipeline_result, self.candidate_id, self.engine,
            event_id="crash-window-open", position_id="crash-window-position",
            requested_notional="20", allow_unvalidated_paper=True,
        )
        self.assertTrue(result.accepted, result.reason)
        self.assertTrue(result.reconciliation_required)
        self.assertEqual(result.journal_status, "RECONCILIATION_REQUIRED")
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 1)

        # Simulate a process restart: pending state must be reconstructed from durable journal events.
        failing_journal.fail_result_events = False
        restarted = PaperCandidateExecutor(failing_journal)
        self.assertTrue(restarted.reconciliation_required)
        reconciled = restarted.reconcile_pending(self.engine)
        self.assertEqual(reconciled[0]["status"], "LEDGER_EVENT_FOUND")
        self.assertFalse(restarted.reconciliation_required)
        self.assertTrue(failing_journal.verify_integrity())
        failing_journal.close()

    def test_pending_request_blocks_new_candidates_until_reconciled(self):
        self.journal.append(JournalAppend(
            "paper-request:orphan-engine-event", "PAPER_EXECUTION_REQUEST",
            {"engine_event_id": "orphan-engine-event", "candidate_id": "old-candidate"},
            int(self.cycle.created_at.timestamp() * 1000),
        ))
        executor = PaperCandidateExecutor(self.journal)
        self.assertTrue(executor.reconciliation_required)
        blocked = executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="new-event", position_id="new-position",
            allow_unvalidated_paper=True,
        )
        self.assertFalse(blocked.accepted)
        self.assertEqual(blocked.reason, "JOURNAL_RECONCILIATION_REQUIRED")
        reconciled = executor.reconcile_pending(self.engine)
        self.assertEqual(reconciled[0]["status"], "NO_LEDGER_EVENT")
        self.assertFalse(executor.reconciliation_required)
        self.assertTrue(self.journal.verify_integrity())


if __name__ == "__main__":
    unittest.main()
