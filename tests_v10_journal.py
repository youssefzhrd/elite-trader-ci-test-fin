"""Tests for the append-only hash-chained decision journal."""
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

from elite_trader_v10.journal import (
    DecisionJournal, JournalAppend, JournalConflictError,
    JournalIntegrityError, JournalValidationError,
)


class DecisionJournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "decisions.sqlite3"
        self.journal = DecisionJournal(self.path)

    def tearDown(self):
        self.journal.close()
        self.temp.cleanup()

    def test_append_and_verify_hash_chain(self):
        first = self.journal.append(JournalAppend(
            "scan-1", "SCAN_CYCLE", {"cycle": "c1", "equity": Decimal("100.25")}, 1000
        ))
        second = self.journal.append(JournalAppend(
            "candidate-1", "CANDIDATE_BATCH", {"selected": ["cand-1"]}, 2000
        ))
        self.assertEqual(first.sequence, 1)
        self.assertEqual(second.sequence, 2)
        self.assertEqual(second.prev_hash, first.event_hash)
        self.assertTrue(self.journal.verify_integrity())
        self.assertEqual(first.payload["equity"], "100.25")

    def test_idempotent_retry_returns_original_event(self):
        item = JournalAppend("same-id", "SYSTEM_ERROR", {"code": "E1"})
        first = self.journal.append(item)
        retry = self.journal.append(item)
        self.assertEqual(first, retry)
        self.assertEqual(self.journal.event_count, 1)

    def test_idempotent_retry_ignores_generated_timestamp(self):
        first = self.journal.append(JournalAppend("same-time", "SCAN_CYCLE", {"cycle": 1}))
        retry = self.journal.append(JournalAppend("same-time", "SCAN_CYCLE", {"cycle": 1}))
        self.assertEqual(first.event_hash, retry.event_hash)

    def test_reusing_event_id_with_changed_payload_is_rejected(self):
        self.journal.append(JournalAppend("fixed", "SCAN_CYCLE", {"cycle": 1}, 100))
        with self.assertRaises(JournalConflictError):
            self.journal.append(JournalAppend("fixed", "SCAN_CYCLE", {"cycle": 2}, 100))

    def test_append_batch_is_atomic_on_conflict(self):
        self.journal.append(JournalAppend("existing", "SCAN_CYCLE", {"cycle": "original"}, 100))
        with self.assertRaises(JournalConflictError):
            self.journal.append_batch((
                JournalAppend("new-first", "REGIME_ASSESSMENT", {"regime": "BULL"}, 200),
                JournalAppend("existing", "SCAN_CYCLE", {"cycle": "changed"}, 100),
            ))
        self.assertEqual(self.journal.event_count, 1)
        self.assertEqual([x.event_id for x in self.journal.read()], ["existing"])

    def test_append_batch_commits_in_order(self):
        events = self.journal.append_batch((
            JournalAppend("one", "MARKET_CONTEXT", {"symbol": "BTCUSDT"}, 100),
            JournalAppend("two", "REGIME_ASSESSMENT", {"regime": "SIDEWAYS"}, 200),
            JournalAppend("three", "STRATEGY_EVALUATION", {"action": "NO_SIGNAL"}, 300),
        ))
        self.assertEqual([x.sequence for x in events], [1, 2, 3])
        self.assertTrue(self.journal.verify_integrity())

    def test_read_supports_pagination(self):
        self.journal.append_batch(tuple(
            JournalAppend(f"event-{i}", "SCAN_CYCLE", {"i": i}, 1000 + i)
            for i in range(5)
        ))
        page = self.journal.read(after_sequence=2, limit=2)
        self.assertEqual([x.sequence for x in page], [3, 4])

    def test_sqlite_triggers_block_update_and_delete(self):
        event = self.journal.append(JournalAppend("immutable", "SCAN_CYCLE", {"cycle": "c"}, 100))
        with self.assertRaises(Exception):
            self.journal._conn.execute(
                "UPDATE decision_events SET payload_json = '{}' WHERE event_id = ?", (event.event_id,)
            )
        with self.assertRaises(Exception):
            self.journal._conn.execute(
                "DELETE FROM decision_events WHERE event_id = ?", (event.event_id,)
            )
        self.assertTrue(self.journal.verify_integrity())

    def test_hash_chain_detects_payload_tampering_even_if_trigger_removed(self):
        event = self.journal.append(JournalAppend("tamper", "SCAN_CYCLE", {"cycle": "safe"}, 100))
        self.journal._conn.execute("DROP TRIGGER decision_events_no_update")
        self.journal._conn.execute(
            "UPDATE decision_events SET payload_json = '{}' WHERE event_id = ?", (event.event_id,)
        )
        with self.assertRaises(JournalIntegrityError):
            self.journal.verify_integrity()

    def test_reopen_preserves_and_revalidates_history(self):
        self.journal.append(JournalAppend("persist", "PAPER_OUTCOME", {"pnl": Decimal("1.5")}, 100))
        self.journal.close()
        self.journal = DecisionJournal(self.path)
        self.assertEqual(self.journal.event_count, 1)
        self.assertTrue(self.journal.verify_integrity())

    def test_wrong_journal_identity_fails_closed(self):
        self.journal.append(JournalAppend("persist", "SCAN_CYCLE", {"cycle": "x"}, 100))
        self.journal.close()
        with self.assertRaises(JournalIntegrityError):
            DecisionJournal(self.path, journal_id="different-journal")
        self.journal = DecisionJournal(self.path)

    def test_rejects_unknown_event_type_and_noncanonical_float(self):
        with self.assertRaises(JournalValidationError):
            self.journal.append(JournalAppend("bad-type", "ORDER_SENT", {}, 100))
        with self.assertRaises(JournalValidationError):
            self.journal.append(JournalAppend("bad-float", "SCAN_CYCLE", {"value": 1.25}, 100))

    def test_rejects_duplicate_ids_inside_one_batch(self):
        with self.assertRaises(JournalValidationError):
            self.journal.append_batch((
                JournalAppend("dup", "SCAN_CYCLE", {}, 100),
                JournalAppend("dup", "SCAN_CYCLE", {}, 100),
            ))

    def test_corrections_are_new_events_not_rewrites(self):
        original = self.journal.append(JournalAppend("decision-1", "RISK_DECISION", {"status": "REJECTED"}, 100))
        correction = self.journal.append(JournalAppend(
            "correction-1", "CORRECTION",
            {"corrects_event_id": original.event_id, "reason": "operator annotation"}, 200,
        ))
        self.assertEqual(self.journal.read()[0].event_hash, original.event_hash)
        self.assertEqual(correction.sequence, 2)
        self.assertTrue(self.journal.verify_integrity())

    def test_consistent_dashboard_snapshot_keeps_journal_head_and_events_on_one_read_view(self):
        self.journal.append(JournalAppend(
            "initial-dashboard-event", "SCAN_CYCLE", {"cycle": "first"}, 1000
        ))
        writer = DecisionJournal(self.path)
        self.addCleanup(writer.close)
        captured = threading.Event()
        release = threading.Event()
        original_read = self.journal.read

        def paused_read(*, after_sequence=0, limit=1000):
            result = original_read(after_sequence=after_sequence, limit=limit)
            captured.set()
            if not release.wait(timeout=5):
                raise TimeoutError("test did not release consistent journal snapshot")
            return result

        self.journal.read = paused_read
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.journal.read_consistent_snapshot, recent_limit=10)
            self.assertTrue(captured.wait(timeout=5))
            writer.append(JournalAppend(
                "concurrent-dashboard-event", "SCAN_CYCLE", {"cycle": "second"}, 2000
            ))
            release.set()
            view = future.result(timeout=5)

        self.assertTrue(view["integrity"])
        self.assertEqual(view["event_count"], 1)
        self.assertEqual(view["head_sequence"], 1)
        self.assertEqual(tuple(event.event_id for event in view["recent_events"]), (
            "initial-dashboard-event",
        ))
        after = self.journal.read_consistent_snapshot(recent_limit=10)
        self.assertEqual(after["event_count"], 2)
        self.assertEqual(after["head_sequence"], 2)
        self.assertEqual(after["recent_events"][-1].event_id, "concurrent-dashboard-event")
        self.assertTrue(after["integrity"])

    def test_duplicate_engine_event_id_requests_fail_closed(self):
        self.journal.append_batch((
            JournalAppend(
                "paper-request:duplicate-engine-id",
                "PAPER_EXECUTION_REQUEST",
                {"engine_event_id": "duplicate-engine-id"},
                1000,
            ),
            JournalAppend(
                "paper-request:duplicate-engine-id-alias",
                "PAPER_EXECUTION_REQUEST",
                {"engine_event_id": "duplicate-engine-id"},
                2000,
            ),
        ))
        with self.assertRaises(JournalIntegrityError):
            self.journal.unresolved_paper_execution_requests()
        with self.assertRaises(JournalIntegrityError):
            self.journal.reserve_paper_execution_request(JournalAppend(
                "paper-request:new-engine-id",
                "PAPER_EXECUTION_REQUEST",
                {"engine_event_id": "new-engine-id"},
                3000,
            ))

    def test_malformed_paper_request_identity_fails_closed(self):
        self.journal.append(JournalAppend(
            "paper-request:missing-engine-id",
            "PAPER_EXECUTION_REQUEST",
            {"candidate_id": "candidate-without-engine-id"},
            1000,
        ))
        with self.assertRaises(JournalIntegrityError):
            self.journal.unresolved_paper_execution_requests()

    def test_concurrent_appends_remain_sequential_and_valid(self):
        def append_one(index):
            return self.journal.append(JournalAppend(
                f"thread-{index}", "STRATEGY_EVALUATION", {"index": index}, 1000 + index
            ))
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(append_one, range(32)))
        self.assertEqual(self.journal.event_count, 32)
        self.assertTrue(self.journal.verify_integrity())


if __name__ == "__main__":
    unittest.main()
