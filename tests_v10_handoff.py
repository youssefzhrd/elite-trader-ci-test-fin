"""Tests for explicit, fail-closed candidate-to-paper-engine handoff."""
from dataclasses import replace
from datetime import datetime, timezone, timedelta
from decimal import Decimal
import tempfile
import unittest
from pathlib import Path
from types import MappingProxyType

from elite_trader_v10.accounting import AccountingLedger
from elite_trader_v10.execution import ExecutionConfig, OrderBookSnapshot, PaperExecutionSimulator
from elite_trader_v10.handoff import PaperCandidateExecutor, PaperHandoffJournalError
from elite_trader_v10.operator_approval import OperatorApprovalAuthority
from elite_trader_v10.journal import DecisionJournal, JournalAppend
from elite_trader_v10.lifecycle import StrategyLifecycleManager
from elite_trader_v10.strategies import StrategyEvaluator, StrategyRegistry
from elite_trader_v10.validation import StrategyValidationReport, StrategyValidationResult, WalkForwardFold
from elite_trader_v10.paper_engine import PaperTradingEngine
from elite_trader_v10.pipeline import DecisionPipeline
from elite_trader_v10.risk import RiskConfig, RiskGovernor
from tests_v10_intelligence import make_cycle



class _ApprovedTestExecutor(PaperCandidateExecutor):
    """Test adapter that simulates an authenticated operator's explicit approval."""
    def __init__(self, journal, lifecycle_manager=None):
        self.test_authority = OperatorApprovalAuthority(b"integration-test-only-key-material-" * 2)
        self._test_now = datetime.now(timezone.utc)
        super().__init__(
            journal, lifecycle_manager, approval_authority=self.test_authority,
            principal_id="test-operator", session_id="test-session",
            approval_session_validator=lambda principal, session, *, now_ms: True,
            approval_snapshot_validator=lambda snapshot_id, pipeline, candidate_id, *, now_ms: True,
            clock=lambda: self._test_now,
        )

    def execute_selected(self, pipeline_result, candidate_id, engine, **kwargs):
        snapshot_id = kwargs.setdefault("snapshot_id", "test-snapshot")
        event_id = kwargs.get("event_id", "")
        position_id = kwargs.get("position_id", "")
        requested_notional = kwargs.get("requested_notional")
        at = kwargs.get("at") or datetime.now(timezone.utc)
        self._test_now = at
        now_ms = int(at.timestamp() * 1000)
        assertion = None
        try:
            claims = self.build_approval_claims(
                pipeline_result, candidate_id, snapshot_id=snapshot_id,
                event_id=event_id, position_id=position_id,
                requested_notional=requested_notional,
            )
            challenge = self.test_authority.issue_challenge(
                "test-operator", "test-session", claims, now_ms=now_ms,
            )
            assertion = self.test_authority.approve_challenge(
                challenge, "test-operator", "test-session", now_ms=now_ms,
            )
        except (ValueError, TypeError):
            pass
        kwargs["approval_assertion"] = assertion
        return super().execute_selected(pipeline_result, candidate_id, engine, **kwargs)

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
        self.executor = _ApprovedTestExecutor(self.journal)
        selected = [
            x for x in self.pipeline_result.candidate_batch.records
            if x.disposition == "SELECTED"
        ]
        self.assertTrue(selected)
        self.candidate_id = selected[0].candidate_id

    def _ledger_binding(self, engine_event_id=None):
        events = self.ledger.events()
        if engine_event_id is None:
            head_hash = self.ledger.latest_event_hash
        else:
            matching = next(
                (event for event in events if event["event_id"] == engine_event_id),
                None,
            )
            if matching is None:
                raise AssertionError(f"missing ledger event for binding: {engine_event_id}")
            head_hash = matching["prev_hash"]
        return {
            "ledger_identity": self.ledger.ledger_identity,
            "ledger_head_hash": head_hash,
        }

    def tearDown(self):
        try:
            self.journal.close()
        except Exception:
            pass
        self.ledger.close()
        self.temp.cleanup()


    def test_missing_operator_approval_blocks_real_executor_before_engine_call(self):
        raw_executor = PaperCandidateExecutor(self.journal)
        result = raw_executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="missing-operator-approval", position_id="missing-approval-position",
            requested_notional="20", allow_unvalidated_paper=True,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "OPERATOR_APPROVAL_AUTHORITY_UNAVAILABLE")
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)


    def test_assertion_for_another_session_is_rejected_by_executor(self):
        timestamp = self.cycle.created_at
        now_ms = int(timestamp.timestamp() * 1000)
        claims = self.executor.build_approval_claims(
            self.pipeline_result, self.candidate_id, snapshot_id="session-bound-snapshot",
            event_id="session-bound-event", position_id="session-bound-position",
            requested_notional="20",
        )
        challenge = self.executor.test_authority.issue_challenge(
            "test-operator", "test-session", claims, now_ms=now_ms,
        )
        assertion = self.executor.test_authority.approve_challenge(
            challenge, "test-operator", "test-session", now_ms=now_ms,
        )
        wrong_session = PaperCandidateExecutor(
            self.journal, approval_authority=self.executor.test_authority,
            principal_id="test-operator", session_id="different-session",
            approval_session_validator=lambda principal, session, *, now_ms: True,
            approval_snapshot_validator=lambda snapshot_id, pipeline, candidate_id, *, now_ms: True,
        )
        result = wrong_session.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="session-bound-event", position_id="session-bound-position",
            requested_notional="20", snapshot_id="session-bound-snapshot",
            approval_assertion=assertion, allow_unvalidated_paper=True, at=timestamp,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "OPERATOR_APPROVAL_INVALID")
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_approval_consumption_and_request_roll_back_together(self):
        timestamp = self.cycle.created_at
        self.journal._conn.execute(
            "CREATE TRIGGER fail_paper_request BEFORE INSERT ON decision_events "
            "WHEN NEW.event_id = 'paper-request:approval-atomic-failure' "
            "BEGIN SELECT RAISE(ABORT, 'injected request insert failure'); END"
        )
        with self.assertRaises(PaperHandoffJournalError):
            self.executor.execute_selected(
                self.pipeline_result, self.candidate_id, self.engine,
                event_id="approval-atomic-failure", position_id="approval-atomic-position",
                requested_notional="20", allow_unvalidated_paper=True, at=timestamp,
            )
        events = self.journal.read()
        self.assertFalse(any(
            event.event_type == "OPERATOR_APPROVAL_CONSUMED" for event in events
        ))
        self.assertFalse(any(
            event.event_type == "PAPER_EXECUTION_REQUEST"
            and event.payload.get("engine_event_id") == "approval-atomic-failure"
            for event in events
        ))
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)
        self.assertTrue(self.journal.verify_integrity())


    def test_revoked_session_blocks_previously_issued_approval(self):
        timestamp = self.cycle.created_at
        now_ms = int(timestamp.timestamp() * 1000)
        authority = self.executor.test_authority
        claims = self.executor.build_approval_claims(
            self.pipeline_result, self.candidate_id, snapshot_id="revocation-snapshot",
            event_id="revoked-session-event", position_id="revoked-session-position",
            requested_notional="20",
        )
        challenge = authority.issue_challenge(
            "test-operator", "test-session", claims, now_ms=now_ms,
        )
        assertion = authority.approve_challenge(
            challenge, "test-operator", "test-session", now_ms=now_ms,
        )
        revoked_executor = PaperCandidateExecutor(
            self.journal, approval_authority=authority,
            principal_id="test-operator", session_id="test-session",
            approval_session_validator=lambda principal, session, *, now_ms: False,
            approval_snapshot_validator=lambda snapshot_id, pipeline, candidate_id, *, now_ms: True,
            clock=lambda: timestamp,
        )
        result = revoked_executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="revoked-session-event", position_id="revoked-session-position",
            requested_notional="20", snapshot_id="revocation-snapshot",
            approval_assertion=assertion, allow_unvalidated_paper=True, at=timestamp,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "OPERATOR_SESSION_EXPIRED_OR_REVOKED")
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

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

    def test_negative_historical_expectancy_cannot_be_overridden_by_research_opt_in(self):
        selected = next(
            item for item in self.pipeline_result.candidate_batch.records
            if item.candidate_id == self.candidate_id
        )
        evaluations = tuple(
            replace(item, validation_status="NEGATIVE_HISTORICAL_EXPECTANCY")
            if item.evaluation_id == selected.evaluation_id else item
            for item in self.pipeline_result.evaluations
        )
        rejected_pipeline = replace(self.pipeline_result, evaluations=evaluations)
        result = self.executor.execute_selected(
            rejected_pipeline, self.candidate_id, self.engine,
            event_id="negative-expectancy-block", position_id="negative-expectancy-position",
            requested_notional="20", allow_unvalidated_paper=True,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "NEGATIVE_HISTORICAL_EXPECTANCY")
        self.assertIsNone(result.engine_result)
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_selected_candidate_passes_through_independent_paper_engine_risk_gate(self):
        result = self.executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="paper-open-1", position_id="paper-position-1",
            requested_notional="20", allow_unvalidated_paper=True, at=self.cycle.created_at,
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

    def test_delayed_handoff_uses_actual_time_and_rejects_stale_order_book(self):
        stale_at = datetime.now(timezone.utc) - timedelta(seconds=5)
        stale_book = OrderBookSnapshot(
            symbol="BTCUSDT",
            bids=(("114.9", "20"),),
            asks=(("115.1", "20"),),
            mark_price="115",
            captured_at=stale_at,
            mark_price_at=stale_at,
        )
        stale_item = replace(self.cycle.results["BTCUSDT"], order_book=stale_book)
        stale_cycle = replace(
            self.cycle, cycle_id="delayed-stale-book-cycle", created_at=stale_at,
            results=MappingProxyType({"BTCUSDT": stale_item}),
        )
        stale_pipeline = DecisionPipeline(journal=self.journal).run(stale_cycle)
        candidate = next(
            item for item in stale_pipeline.candidate_batch.records
            if item.disposition == "SELECTED"
        )
        result = self.executor.execute_selected(
            stale_pipeline, candidate.candidate_id, self.engine,
            event_id="delayed-stale-book", position_id="delayed-stale-position",
            requested_notional="20", allow_unvalidated_paper=True,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "STALE_ORDER_BOOK")
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_backdated_simulation_timestamp_cannot_extend_operator_approval(self):
        backdated = datetime.now(timezone.utc) - timedelta(minutes=2)
        claims = self.executor.build_approval_claims(
            self.pipeline_result, self.candidate_id, snapshot_id="test-snapshot",
            event_id="backdated-approval", position_id="backdated-position",
            requested_notional="20",
        )
        old_now_ms = int(backdated.timestamp() * 1000)
        challenge = self.executor.test_authority.issue_challenge(
            "test-operator", "test-session", claims, now_ms=old_now_ms,
        )
        expired_assertion = self.executor.test_authority.approve_challenge(
            challenge, "test-operator", "test-session", now_ms=old_now_ms,
        )
        # Bypass the test adapter's simulated clock: a real host uses its own
        # wall clock and must reject this expired assertion despite `at`.
        self.executor._test_now = datetime.now(timezone.utc)
        result = PaperCandidateExecutor.execute_selected(
            self.executor, self.pipeline_result, self.candidate_id, self.engine,
            event_id="backdated-approval", position_id="backdated-position",
            requested_notional="20", allow_unvalidated_paper=True,
            at=backdated, snapshot_id="test-snapshot",
            approval_assertion=expired_assertion,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "OPERATOR_APPROVAL_INVALID")
        self.assertFalse(any(
            event.event_type == "OPERATOR_APPROVAL_CONSUMED"
            for event in self.journal.read()
        ))
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_retired_strategy_cannot_use_a_stale_selected_candidate(self):
        selected_record = next(
            x for x in self.pipeline_result.candidate_batch.records
            if x.candidate_id == self.candidate_id
        )
        evaluation = next(
            x for x in self.pipeline_result.evaluations
            if x.evaluation_id == selected_record.evaluation_id
        )
        manager = StrategyLifecycleManager(self.journal)
        manager.retire(
            evaluation.strategy_id, StrategyRegistry(),
            operator_approval_id="retire-stale-signal",
            reason="Strategy retired after validation review",
            retired_at_ms=int(self.cycle.created_at.timestamp() * 1000) + 1,
        )
        executor = _ApprovedTestExecutor(self.journal, lifecycle_manager=manager)
        result = executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="stale-retired-candidate", position_id="stale-retired-position",
            allow_unvalidated_paper=True,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "STRATEGY_RETIRED")
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_operator_paper_approval_allows_default_paper_handoff(self):
        manager = StrategyLifecycleManager(self.journal)
        registry = StrategyRegistry()
        folds = (
            WalkForwardFold(1, 18, 6, 6, Decimal("0.5"), Decimal("0.4"), Decimal("0.3"), Decimal("2"), Decimal("0.5")),
            WalkForwardFold(2, 30, 6, 6, Decimal("0.5"), Decimal("0.4"), Decimal("0.3"), Decimal("2"), Decimal("0.5")),
            WalkForwardFold(3, 42, 6, 6, Decimal("0.5"), Decimal("0.4"), Decimal("0.3"), Decimal("2"), Decimal("0.5")),
        )
        validation = StrategyValidationResult(
            strategy_id="trend_following", strategy_family="trend",
            symbol="BTCUSDT", timeframe="5m", regime="BULL_TREND",
            sample_count=54, out_of_sample_count=18, folds=folds,
            train_expectancy_r=Decimal("0.5"), validation_expectancy_r=Decimal("0.4"),
            test_expectancy_r=Decimal("0.3"), test_win_rate=Decimal("0.75"),
            test_profit_factor=Decimal("2"), test_max_drawdown_r=Decimal("0.5"),
            raw_p_value=Decimal("0.01"), adjusted_q_value=Decimal("0.02"),
            status="ELIGIBLE_FOR_OPERATOR_REVIEW", rejection_reasons=(),
        )
        report = StrategyValidationReport(
            report_id="approved-validation-report", model_version="test",
            tested_group_count=1, eligible_for_review_count=1, results=(validation,),
            false_discovery_rate=Decimal("0.05"), min_train_count=18,
            min_validation_count=6, min_test_count=6, walk_forward_folds=3,
        )
        manager.promote_for_paper(
            "trend_following", report, validation, registry,
            operator_approval_id="paper-approval-ticket",
            approved_at_ms=int(self.cycle.created_at.timestamp() * 1000) + 1,
        )
        approved_cycle = replace(self.cycle, cycle_id="paper-approved-cycle")
        pipeline_result = DecisionPipeline(
            journal=self.journal,
            strategy_evaluator=StrategyEvaluator(registry=registry, lifecycle_manager=manager),
        ).run(approved_cycle)
        candidate = next(
            x for x in pipeline_result.candidate_batch.records
            if x.disposition == "SELECTED"
        )
        result = _ApprovedTestExecutor(
            self.journal, lifecycle_manager=manager
        ).execute_selected(
            pipeline_result, candidate.candidate_id, self.engine,
            event_id="paper-approved-handoff", position_id="paper-approved-position",
            requested_notional="20",
            at=approved_cycle.created_at,
        )
        self.assertTrue(result.accepted, result.reason)
        self.assertEqual(result.journal_status, "COMPLETE")

    def test_paper_approved_label_without_lifecycle_record_is_rejected(self):
        selected = next(
            x for x in self.pipeline_result.candidate_batch.records
            if x.candidate_id == self.candidate_id
        )
        evaluations = tuple(
            replace(item, validation_status="PAPER_APPROVED")
            if item.evaluation_id == selected.evaluation_id else item
            for item in self.pipeline_result.evaluations
        )
        forged = replace(self.pipeline_result, evaluations=evaluations)
        result = _ApprovedTestExecutor(self.journal).execute_selected(
            forged, self.candidate_id, self.engine,
            event_id="forged-paper-approval", position_id="forged-paper-position",
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "PAPER_APPROVAL_NOT_CURRENT")
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_candidate_must_be_selected_by_ranker(self):
        result = self.executor.execute_selected(
            self.pipeline_result, "not-a-selected-id", self.engine,
            event_id="not-selected", position_id="not-selected-position",
            allow_unvalidated_paper=True,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "CANDIDATE_NOT_SELECTED")
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_preflight_rejection_retry_is_idempotent(self):
        first = self.executor.execute_selected(
            self.pipeline_result, "not-a-selected-id", self.engine,
            event_id="idempotent-preflight", position_id="preflight-position",
            allow_unvalidated_paper=True,
        )
        self.assertFalse(first.accepted)
        self.assertEqual(first.reason, "CANDIDATE_NOT_SELECTED")
        journal_count = len(self.journal.read())
        second = self.executor.execute_selected(
            self.pipeline_result, "not-a-selected-id", self.engine,
            event_id="idempotent-preflight", position_id="preflight-position",
            allow_unvalidated_paper=True,
        )
        self.assertFalse(second.accepted)
        self.assertEqual(second.journal_status, "ALREADY_JOURNALED")
        self.assertEqual(len(self.journal.read()), journal_count)
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_ledger_tampering_after_executor_start_blocks_handoff(self):
        ledger_event = self.ledger.events()[0]
        self.ledger._conn.execute("DROP TRIGGER ledger_events_no_update")
        self.ledger._conn.execute(
            "UPDATE ledger_events SET payload_json = '{}' WHERE event_id = ?",
            (ledger_event["event_id"],),
        )
        ledger_event_count = len(self.ledger.events())
        result = self.executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="blocked-by-ledger-tampering",
            position_id="ledger-tampering-position",
            allow_unvalidated_paper=True,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "LEDGER_INTEGRITY_FAILED")
        self.assertIsNone(result.engine_result)
        self.assertEqual(len(self.ledger.events()), ledger_event_count)

    def test_journal_tampering_after_executor_start_blocks_handoff(self):
        event = self.journal.read(limit=1)[0]
        self.journal._conn.execute("DROP TRIGGER decision_events_no_update")
        self.journal._conn.execute(
            "UPDATE decision_events SET payload_json = '{}' WHERE event_id = ?",
            (event.event_id,),
        )
        with self.assertRaises(PaperHandoffJournalError):
            self.executor.execute_selected(
                self.pipeline_result, self.candidate_id, self.engine,
                event_id="blocked-by-journal-tampering",
                position_id="journal-tampering-position",
                allow_unvalidated_paper=True,
            )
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
            at=self.cycle.created_at,
        )
        self.assertTrue(first.accepted, first.reason)
        ledger_event_count = len(self.ledger.events())
        second = self.executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="idempotent-open", position_id="idempotent-position",
            requested_notional="20", allow_unvalidated_paper=True,
            at=self.cycle.created_at,
        )
        self.assertTrue(second.accepted)
        self.assertEqual(second.journal_status, "ALREADY_JOURNALED")
        self.assertEqual(len(self.ledger.events()), ledger_event_count)
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 1)

    def test_durable_lease_blocks_handoff_from_second_journal_connection(self):
        other_journal = DecisionJournal(self.root / "journal.sqlite3")
        owner = "another-process"
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        try:
            self.assertTrue(other_journal.acquire_lease(
                "paper-handoff", owner, now_ms=now_ms, ttl_ms=300000
            ))
            result = self.executor.execute_selected(
                self.pipeline_result, self.candidate_id, self.engine,
                event_id="blocked-by-durable-lease",
                position_id="durable-lease-position",
                allow_unvalidated_paper=True,
            )
            self.assertFalse(result.accepted)
            self.assertEqual(result.reason, "PAPER_HANDOFF_BUSY")
            self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)
        finally:
            other_journal.release_lease("paper-handoff", owner)
            other_journal.close()

    def test_durable_handoff_lease_is_released_after_completed_attempt(self):
        result = self.executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="lease-release-after-paper-attempt",
            position_id="lease-release-position",
            requested_notional="20",
            allow_unvalidated_paper=True,
            at=self.cycle.created_at,
        )
        self.assertTrue(result.journal_status == "COMPLETE")
        owner = "lease-release-probe"
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        self.assertTrue(self.journal.acquire_lease(
            "paper-handoff", owner, now_ms=now_ms, ttl_ms=300000
        ))
        self.assertTrue(self.journal.release_lease("paper-handoff", owner))

    def test_executor_refreshes_external_pending_journal_state_before_handoff(self):
        self.journal.append(JournalAppend(
            "paper-request:external-pending-after-init", "PAPER_EXECUTION_REQUEST",
            {**self._ledger_binding(), "engine_event_id": "external-pending-after-init", "candidate_id": "other-candidate"},
            int(self.cycle.created_at.timestamp() * 1000),
        ))
        result = self.executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="must-wait-for-external-reconciliation",
            position_id="blocked-by-external-reconciliation",
            allow_unvalidated_paper=True,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "JOURNAL_RECONCILIATION_REQUIRED")
        self.assertTrue(result.reconciliation_required)
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_reconciliation_refreshes_external_pending_journal_state(self):
        self.journal.append(JournalAppend(
            "paper-request:external-pending-for-reconcile", "PAPER_EXECUTION_REQUEST",
            {**self._ledger_binding(), "engine_event_id": "external-pending-for-reconcile", "candidate_id": "other-candidate"},
            int(self.cycle.created_at.timestamp() * 1000),
        ))
        reconciled = self.executor.reconcile_pending(self.engine)
        self.assertEqual(len(reconciled), 1)
        self.assertEqual(reconciled[0]["status"], "NO_LEDGER_EVENT")
        self.assertFalse(self.executor.reconciliation_required)
        result_events = [
            event for event in self.journal.read()
            if event.event_id == "paper-result:external-pending-for-reconcile"
        ]
        self.assertEqual(len(result_events), 1)

    def test_reconciliation_rejects_non_position_ledger_event(self):
        unrelated_ledger_event_id = self.ledger.events()[0]["event_id"]
        self.journal.append(JournalAppend(
            f"paper-request:{unrelated_ledger_event_id}",
            "PAPER_EXECUTION_REQUEST",
            {
                **self._ledger_binding(unrelated_ledger_event_id),
                "engine_event_id": unrelated_ledger_event_id,
                "candidate_id": "recovery-candidate",
                "position_id": "expected-position",
                "symbol": "BTCUSDT",
                "side": "LONG",
            },
            int(self.cycle.created_at.timestamp() * 1000),
        ))

        with self.assertRaisesRegex(
            PaperHandoffJournalError,
            "ledger event does not match the pending paper execution request",
        ):
            self.executor.reconcile_pending(self.engine)

        self.assertTrue(self.executor.reconciliation_required)
        self.assertFalse(any(
            event.event_id == f"paper-result:{unrelated_ledger_event_id}"
            for event in self.journal.read()
        ))
        self.assertTrue(self.journal.verify_integrity())
        self.assertTrue(self.ledger.verify_integrity())

    def test_reconciliation_rejects_mismatched_open_position_identity(self):
        book = self.cycle.results["BTCUSDT"].order_book
        opened = self.engine.open_position(
            event_id="recovery-identity-engine-event",
            position_id="actual-position-id",
            book=book,
            side="LONG",
            stop_price="110",
            market_data_fresh=True,
            mark_prices={"BTCUSDT": "115"},
            requested_notional="20",
            at=self.cycle.created_at,
        )
        self.assertTrue(opened.accepted, opened.reason)

        self.journal.append(JournalAppend(
            "paper-request:recovery-identity-engine-event",
            "PAPER_EXECUTION_REQUEST",
            {
                **self._ledger_binding("recovery-identity-engine-event"),
                "engine_event_id": "recovery-identity-engine-event",
                "candidate_id": "recovery-candidate",
                "position_id": "different-position-id",
                "symbol": "BTCUSDT",
                "side": "LONG",
            },
            int(self.cycle.created_at.timestamp() * 1000),
        ))

        with self.assertRaisesRegex(
            PaperHandoffJournalError,
            "ledger event does not match the pending paper execution request",
        ):
            self.executor.reconcile_pending(self.engine)

        self.assertTrue(self.executor.reconciliation_required)
        self.assertEqual(
            self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 1
        )
        self.assertFalse(any(
            event.event_id == "paper-result:recovery-identity-engine-event"
            for event in self.journal.read()
        ))
        self.assertTrue(self.journal.verify_integrity())
        self.assertTrue(self.ledger.verify_integrity())

    def test_reconciliation_rejects_duplicate_requests_for_engine_event(self):
        engine_event_id = self.ledger.events()[0]["event_id"]
        timestamp_ms = int(self.cycle.created_at.timestamp() * 1000)
        for request_id in ("duplicate-request-a", "duplicate-request-b"):
            self.journal.append(JournalAppend(
                request_id,
                "PAPER_EXECUTION_REQUEST",
                {
                    **self._ledger_binding(engine_event_id),
                    "engine_event_id": engine_event_id,
                    "candidate_id": "duplicate-request-candidate",
                    "position_id": "expected-position",
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                },
                timestamp_ms,
            ))

        with self.assertRaisesRegex(
            PaperHandoffJournalError,
            "pending engine event must have exactly one durable execution request",
        ):
            self.executor.reconcile_pending(self.engine)

        self.assertTrue(self.executor.reconciliation_required)
        self.assertFalse(any(
            event.event_id == f"paper-result:{engine_event_id}"
            for event in self.journal.read()
        ))
        self.assertTrue(self.journal.verify_integrity())

    def test_reconciliation_result_batch_rolls_back_on_publication_failure(self):
        timestamp_ms = int(self.cycle.created_at.timestamp() * 1000)
        for engine_event_id in ("reconcile-a", "reconcile-b"):
            self.journal.append(JournalAppend(
                f"paper-request:{engine_event_id}",
                "PAPER_EXECUTION_REQUEST",
                {
                    **self._ledger_binding(),
                    "engine_event_id": engine_event_id,
                    "candidate_id": "batch-recovery-candidate",
                },
                timestamp_ms,
            ))
        self.journal._conn.execute("""
            CREATE TRIGGER fail_second_reconciliation_result
            BEFORE INSERT ON decision_events
            WHEN NEW.event_id = 'paper-result:reconcile-b'
            BEGIN
                SELECT RAISE(ABORT, 'injected reconciliation publication failure');
            END;
        """)
        event_count_before = self.journal.event_count

        with self.assertRaisesRegex(
            PaperHandoffJournalError,
            "pending handoff reconciliation could not be durably journaled",
        ):
            self.executor.reconcile_pending(self.engine)

        self.assertEqual(self.journal.event_count, event_count_before)
        self.assertTrue(self.executor.reconciliation_required)
        self.assertFalse(any(
            event.event_id in {
                "paper-result:reconcile-a",
                "paper-result:reconcile-b",
            }
            for event in self.journal.read()
        ))
        self.assertTrue(self.journal.verify_integrity())
        self.journal._conn.execute(
            "DROP TRIGGER fail_second_reconciliation_result"
        )

    def test_restart_reconciles_durable_engine_event_once(self):
        engine_event_id = "restart-recovery-engine-event"
        position_id = "restart-recovery-position"
        self.journal.append(JournalAppend(
            f"paper-request:{engine_event_id}",
            "PAPER_EXECUTION_REQUEST",
            {
                **self._ledger_binding(),
                "engine_event_id": engine_event_id,
                "candidate_id": "restart-recovery-candidate",
                "position_id": position_id,
                "symbol": "BTCUSDT",
                "side": "LONG",
            },
            int(self.cycle.created_at.timestamp() * 1000),
        ))

        opened = self.engine.open_position(
            event_id=engine_event_id,
            position_id=position_id,
            book=self.cycle.results["BTCUSDT"].order_book,
            side="LONG",
            stop_price="110",
            market_data_fresh=True,
            mark_prices={"BTCUSDT": "115"},
            requested_notional="20",
            at=self.cycle.created_at,
        )
        self.assertTrue(opened.accepted, opened.reason)

        # A new executor models process restart after the ledger commit but
        # before the journal result was published.
        recovered_executor = _ApprovedTestExecutor(self.journal)
        self.assertTrue(recovered_executor.reconciliation_required)
        reconciled = recovered_executor.reconcile_pending(self.engine)
        self.assertEqual(len(reconciled), 1)
        self.assertEqual(reconciled[0]["status"], "LEDGER_EVENT_FOUND")
        self.assertEqual(
            reconciled[0]["ledger_event"]["payload"]["position_id"], position_id
        )
        self.assertFalse(recovered_executor.reconciliation_required)

        event_count = self.journal.event_count
        restarted_again = _ApprovedTestExecutor(self.journal)
        self.assertFalse(restarted_again.reconciliation_required)
        self.assertEqual(restarted_again.reconcile_pending(self.engine), ())
        self.assertEqual(self.journal.event_count, event_count)
        result_events = [
            event for event in self.journal.read()
            if event.event_id == f"paper-result:{engine_event_id}"
        ]
        self.assertEqual(len(result_events), 1)
        self.assertTrue(self.journal.verify_integrity())
        self.assertTrue(self.ledger.verify_integrity())

    def test_engine_exception_with_failed_result_write_survives_restart(self):
        original_append = self.journal.append

        def fail_result_append(item):
            if item.event_id == "paper-result:engine-exception-recovery":
                raise OSError("injected result journal outage")
            return original_append(item)

        self.journal.append = fail_result_append
        self.engine.open_position = lambda **kwargs: (_ for _ in ()).throw(
            RuntimeError("injected engine exception before ledger mutation")
        )

        with self.assertRaisesRegex(
            PaperHandoffJournalError,
            "engine exception could not be durably journaled",
        ):
            self.executor.execute_selected(
                self.pipeline_result, self.candidate_id, self.engine,
                event_id="engine-exception-recovery",
                position_id="engine-exception-position",
                requested_notional="20",
                allow_unvalidated_paper=True,
                at=self.cycle.created_at,
            )

        self.assertTrue(self.executor.reconciliation_required)
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)
        self.journal.append = original_append

        recovered = _ApprovedTestExecutor(self.journal)
        self.assertTrue(recovered.reconciliation_required)
        outcomes = recovered.reconcile_pending(self.engine)
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0]["status"], "NO_LEDGER_EVENT")
        self.assertFalse(recovered.reconciliation_required)
        result_events = [
            event for event in self.journal.read()
            if event.event_id == "paper-result:engine-exception-recovery"
        ]
        self.assertEqual(len(result_events), 1)
        self.assertTrue(self.journal.verify_integrity())
        self.assertTrue(self.ledger.verify_integrity())

    def test_reconciliation_rejects_a_different_ledger_instance(self):
        self.journal.append(JournalAppend(
            "paper-request:wrong-ledger-instance",
            "PAPER_EXECUTION_REQUEST",
            {
                **self._ledger_binding(),
                "engine_event_id": "wrong-ledger-instance",
                "candidate_id": "wrong-ledger-candidate",
            },
            int(self.cycle.created_at.timestamp() * 1000),
        ))
        other_path = self.root / "other-ledger.sqlite3"
        other_ledger = AccountingLedger(other_path, "handoff-account", "100")
        self.addCleanup(other_ledger.close)
        other_engine = PaperTradingEngine(
            other_ledger,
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
        with self.assertRaisesRegex(
            PaperHandoffJournalError,
            "different or unbound accounting ledger",
        ):
            self.executor.reconcile_pending(other_engine)
        self.assertFalse(any(
            event.event_id == "paper-result:wrong-ledger-instance"
            for event in self.journal.read()
        ))

    def test_reconciliation_fails_closed_if_ledger_head_changed_without_engine_event(self):
        engine_event_id = "orphan-after-unrelated-ledger-write"
        self.journal.append(JournalAppend(
            f"paper-request:{engine_event_id}",
            "PAPER_EXECUTION_REQUEST",
            {
                **self._ledger_binding(),
                "engine_event_id": engine_event_id,
                "candidate_id": "orphan-after-write-candidate",
            },
            int(self.cycle.created_at.timestamp() * 1000),
        ))
        self.ledger.record_position_open(
            event_id="unrelated-ledger-write-after-request",
            position_id="unrelated-ledger-position",
            symbol="BTCUSDT", side="LONG", qty="0.01",
            entry_price="115", entry_fee="0", stop_price="110",
            occurred_at=self.cycle.created_at.isoformat(),
        )
        with self.assertRaisesRegex(
            PaperHandoffJournalError,
            "ledger changed after the pending request",
        ):
            self.executor.reconcile_pending(self.engine)
        self.assertFalse(any(
            event.event_id == f"paper-result:{engine_event_id}"
            for event in self.journal.read()
        ))

    def test_lease_lost_after_ledger_commit_leaves_reconciliation_to_recover(self):
        original_owns = self.journal.owns_lease
        calls = []

        def lose_after_engine_commit(*args, **kwargs):
            calls.append(True)
            if len(calls) == 1:
                return True
            return False

        self.journal.owns_lease = lose_after_engine_commit
        try:
            result = self.executor.execute_selected(
                self.pipeline_result, self.candidate_id, self.engine,
                event_id="lease-lost-after-ledger-commit",
                position_id="lease-lost-after-ledger-position",
                requested_notional="20",
                allow_unvalidated_paper=True,
                at=self.cycle.created_at,
            )
        finally:
            self.journal.owns_lease = original_owns

        self.assertFalse(result.accepted)
        self.assertTrue(result.reconciliation_required)
        self.assertEqual(
            self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 1,
        )
        recovered = self.executor.reconcile_pending(self.engine)
        self.assertEqual(recovered[0]["status"], "LEDGER_EVENT_FOUND")
        self.assertFalse(self.executor.reconciliation_required)

    def test_executor_blocks_orphan_ledger_event_without_journal_request(self):
        event_id = "orphan-ledger-event-without-request"
        self.ledger.record_position_open(
            event_id=event_id,
            position_id="orphan-ledger-position",
            symbol="BTCUSDT", side="LONG", qty="0.01",
            entry_price="115", entry_fee="0", stop_price="110",
            occurred_at=self.cycle.created_at.isoformat(),
        )
        before = len(self.journal.read())
        result = self.executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id=event_id,
            position_id="orphan-ledger-position",
            requested_notional="20",
            allow_unvalidated_paper=True,
            at=self.cycle.created_at,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(
            result.reason, "LEDGER_EVENT_EXISTS_WITHOUT_PENDING_JOURNAL_REQUEST",
        )
        new_events = self.journal.read()[before:]
        self.assertFalse(any(
            event.event_type == "PAPER_EXECUTION_REQUEST"
            and event.payload.get("engine_event_id") == event_id
            for event in new_events
        ))

    def test_engine_pre_execution_fence_rejects_non_boolean_result(self):
        with self.assertRaisesRegex(ValueError, "must return a boolean"):
            self.engine.open_position(
                event_id="invalid-engine-fence-result",
                position_id="invalid-engine-fence-position",
                book=self.cycle.results["BTCUSDT"].order_book,
                side="LONG",
                stop_price="110",
                market_data_fresh=True,
                mark_prices={"BTCUSDT": "115"},
                requested_notional="20",
                at=self.cycle.created_at,
                pre_execution_guard=lambda: "yes",
            )
        self.assertEqual(
            self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0,
        )

    def test_expired_handoff_lease_fences_engine_call(self):
        original_owns = self.journal.owns_lease
        self.journal.owns_lease = lambda *args, **kwargs: False
        try:
            result = self.executor.execute_selected(
                self.pipeline_result, self.candidate_id, self.engine,
                event_id="expired-lease-must-not-execute",
                position_id="expired-lease-position",
                requested_notional="20",
                allow_unvalidated_paper=True,
                at=self.cycle.created_at,
            )
        finally:
            self.journal.owns_lease = original_owns
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "PAPER_HANDOFF_LEASE_LOST")
        self.assertTrue(result.reconciliation_required)
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_reconciliation_fails_closed_if_lease_is_replaced_before_ledger_scan(self):
        engine_event_id = "lease-replaced-during-reconciliation"
        self.journal.append(JournalAppend(
            f"paper-request:{engine_event_id}", "PAPER_EXECUTION_REQUEST",
            {
                **self._ledger_binding(),
                "engine_event_id": engine_event_id,
                "candidate_id": "lease-replaced-candidate",
            },
            int(self.cycle.created_at.timestamp() * 1000),
        ))
        original_renew = self.journal.renew_lease
        self.journal.renew_lease = lambda *args, **kwargs: False
        try:
            with self.assertRaisesRegex(
                PaperHandoffJournalError,
                "lease expired or was replaced",
            ):
                self.executor.reconcile_pending(self.engine)
        finally:
            self.journal.renew_lease = original_renew
        self.assertFalse(any(
            event.event_id == f"paper-result:{engine_event_id}"
            for event in self.journal.read()
        ))
        self.assertTrue(self.executor.reconciliation_required)

    def test_reconciliation_cannot_race_an_active_handoff_lease(self):
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        self.assertTrue(self.journal.acquire_lease(
            "paper-handoff", "active-handoff-test-owner",
            now_ms=now_ms, ttl_ms=300_000,
        ))
        try:
            with self.assertRaisesRegex(
                PaperHandoffJournalError,
                "another paper handoff or reconciliation is active",
            ):
                self.executor.reconcile_pending(self.engine)
        finally:
            self.journal.release_lease(
                "paper-handoff", "active-handoff-test-owner",
            )

    def test_pending_request_blocks_new_candidates_until_reconciled(self):
        self.journal.append(JournalAppend(
            "paper-request:orphan-engine-event", "PAPER_EXECUTION_REQUEST",
            {**self._ledger_binding(), "engine_event_id": "orphan-engine-event", "candidate_id": "old-candidate"},
            int(self.cycle.created_at.timestamp() * 1000),
        ))
        executor = _ApprovedTestExecutor(self.journal)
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
