"""Tests for the append-only hash-chained decision journal."""
import tempfile
import sqlite3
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

    def test_guarded_append_serializes_cross_connection_pending_handoff_reservations(self):
        first = DecisionJournal(self.path)
        second = DecisionJournal(self.path)
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        barrier = __import__("threading").Barrier(2)
        outcomes = []
        outcomes_lock = __import__("threading").Lock()

        def reserve(journal, event_id):
            item = JournalAppend(
                f"paper-request:{event_id}",
                "PAPER_EXECUTION_REQUEST",
                {"engine_event_id": event_id, "candidate_id": event_id},
            )
            barrier.wait(timeout=5)

            def reject_if_pending(events):
                requests = {
                    event.payload.get("engine_event_id")
                    for event in events
                    if event.event_type == "PAPER_EXECUTION_REQUEST"
                }
                results = {
                    event.payload.get("engine_event_id")
                    for event in events
                    if event.event_type == "PAPER_EXECUTION_RESULT"
                }
                if requests - results:
                    raise JournalConflictError("pending handoff")

            try:
                journal.append_batch_guarded((item,), guard=reject_if_pending)
                outcome = "reserved"
            except JournalConflictError:
                outcome = "blocked"
            with outcomes_lock:
                outcomes.append(outcome)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(reserve, first, "parallel-a"),
                pool.submit(reserve, second, "parallel-b"),
            ]
            for future in futures:
                future.result(timeout=10)
        self.assertCountEqual(outcomes, ["reserved", "blocked"])
        requests = [
            event for event in first.read()
            if event.event_type == "PAPER_EXECUTION_REQUEST"
        ]
        self.assertEqual(len(requests), 1)
        self.assertTrue(first.verify_integrity())
    def test_concurrent_initialization_of_same_new_database_is_serialized(self):
        path = Path(self.temp.name) / "concurrent-init.sqlite3"
        barrier = __import__("threading").Barrier(2)

        def open_and_verify():
            barrier.wait(timeout=5)
            journal = DecisionJournal(path)
            try:
                return journal.verify_integrity(), journal.event_count, journal.journal_instance_id
            finally:
                journal.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = tuple(pool.map(lambda _: open_and_verify(), range(2)))
        self.assertEqual(results[0][:2], (True, 0))
        self.assertEqual(results[1][:2], (True, 0))
        self.assertEqual(results[0][2], results[1][2])

    def test_read_transaction_keeps_event_count_and_head_on_one_snapshot(self):
        self.journal.append(JournalAppend("before-read", "SCAN_CYCLE", {"cycle": "before"}, 100))
        writer = DecisionJournal(self.path)
        self.addCleanup(writer.close)
        with self.journal.read_transaction():
            count_before = self.journal.event_count
            head_before = self.journal.event_head_hash
            writer.append(JournalAppend("during-read", "SCAN_CYCLE", {"cycle": "during"}, 200))
            events_during = self.journal.read(after_sequence=0, limit=10000)
            self.assertEqual(len(events_during), count_before)
            self.assertEqual(self.journal.event_count, count_before)
            self.assertEqual(self.journal.event_head_hash, head_before)
        self.assertEqual(self.journal.event_count, count_before + 1)
        self.assertNotEqual(self.journal.event_head_hash, head_before)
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

    def test_journal_instance_identity_is_stable_across_reopen(self):
        instance_id = self.journal.journal_instance_id
        self.journal.append(JournalAppend("persist-instance", "SCAN_CYCLE", {"cycle": "x"}, 100))
        self.journal.close()
        self.journal = DecisionJournal(self.path)
        self.assertEqual(self.journal.journal_instance_id, instance_id)
        self.assertTrue(self.journal.verify_integrity())

    def test_independent_journal_databases_have_distinct_instance_identity(self):
        other = DecisionJournal(Path(self.temp.name) / "other.sqlite3")
        self.addCleanup(other.close)
        self.assertNotEqual(self.journal.journal_instance_id, other.journal_instance_id)

    def test_schema_v1_migration_adds_instance_identity_without_rewriting_history(self):
        original = self.journal.append(JournalAppend("legacy-v1-event", "SCAN_CYCLE", {"cycle": "legacy"}, 100))
        self.journal.close()
        conn = sqlite3.connect(self.path)
        try:
            conn.execute("DELETE FROM journal_meta WHERE key = 'journal_instance_id'")
            conn.execute(
                "UPDATE journal_meta SET value = '1' WHERE key = 'schema_version'"
            )
            conn.commit()
        finally:
            conn.close()

        self.journal = DecisionJournal(self.path)
        self.assertEqual(self.journal.journal_instance_id.__len__(), 32)
        self.assertEqual(self.journal._meta("schema_version"), "2")
        migrated = self.journal.read()
        self.assertEqual(len(migrated), 1)
        self.assertEqual(migrated[0].event_hash, original.event_hash)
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
