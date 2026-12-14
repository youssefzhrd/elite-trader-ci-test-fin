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

    def test_durable_lease_is_atomic_across_journal_connections(self):
        other = DecisionJournal(self.path)
        now_ms = 1800000000000
        try:
            self.assertTrue(self.journal.acquire_lease(
                "paper-handoff", "owner-a", now_ms=now_ms, ttl_ms=30000
            ))
            self.assertFalse(other.acquire_lease(
                "paper-handoff", "owner-b", now_ms=now_ms, ttl_ms=30000
            ))
            self.assertFalse(other.release_lease("paper-handoff", "owner-b"))
            self.assertTrue(other.release_lease("paper-handoff", "owner-a"))
            self.assertTrue(other.acquire_lease(
                "paper-handoff", "owner-b", now_ms=now_ms, ttl_ms=30000
            ))
            self.assertTrue(other.release_lease("paper-handoff", "owner-b"))
        finally:
            other.close()

    def test_lease_ownership_check_detects_expiry_and_owner_replacement(self):
        now_ms = 1800000000000
        self.assertTrue(self.journal.acquire_lease(
            "paper-handoff", "owner-a", now_ms=now_ms, ttl_ms=1000,
        ))
        self.assertTrue(self.journal.owns_lease(
            "paper-handoff", "owner-a", now_ms=now_ms + 999,
        ))
        self.assertFalse(self.journal.owns_lease(
            "paper-handoff", "owner-b", now_ms=now_ms + 999,
        ))
        self.assertFalse(self.journal.owns_lease(
            "paper-handoff", "owner-a", now_ms=now_ms + 1000,
        ))
        self.assertTrue(self.journal.acquire_lease(
            "paper-handoff", "owner-b", now_ms=now_ms + 1000, ttl_ms=1000,
        ))
        self.assertFalse(self.journal.owns_lease(
            "paper-handoff", "owner-a", now_ms=now_ms + 1001,
        ))
        self.assertTrue(self.journal.owns_lease(
            "paper-handoff", "owner-b", now_ms=now_ms + 1001,
        ))

    def test_lease_renewal_extends_only_an_active_current_owner(self):
        now_ms = 1800000000000
        self.assertTrue(self.journal.acquire_lease(
            "paper-handoff", "owner-a", now_ms=now_ms, ttl_ms=1000,
        ))
        self.assertTrue(self.journal.renew_lease(
            "paper-handoff", "owner-a", now_ms=now_ms + 500, ttl_ms=5000,
        ))
        self.assertTrue(self.journal.owns_lease(
            "paper-handoff", "owner-a", now_ms=now_ms + 5499,
        ))
        self.assertFalse(self.journal.renew_lease(
            "paper-handoff", "owner-b", now_ms=now_ms + 1000, ttl_ms=5000,
        ))
        self.assertFalse(self.journal.renew_lease(
            "paper-handoff", "owner-a", now_ms=now_ms + 5500, ttl_ms=5000,
        ))
        self.assertTrue(self.journal.acquire_lease(
            "paper-handoff", "owner-b", now_ms=now_ms + 5500, ttl_ms=1000,
        ))
        self.assertFalse(self.journal.renew_lease(
            "paper-handoff", "owner-a", now_ms=now_ms + 5501, ttl_ms=5000,
        ))

    def test_lease_expiry_rejects_sqlite_integer_overflow(self):
        max_i64 = (1 << 63) - 1
        with self.assertRaises(JournalValidationError):
            self.journal.acquire_lease(
                "paper-handoff", "owner-a",
                now_ms=max_i64, ttl_ms=1000,
            )
        self.assertTrue(self.journal.acquire_lease(
            "paper-handoff", "owner-a",
            now_ms=max_i64 - 1000, ttl_ms=1000,
        ))
        with self.assertRaises(JournalValidationError):
            self.journal.renew_lease(
                "paper-handoff", "owner-a",
                now_ms=max_i64, ttl_ms=1000,
            )

    def test_expired_durable_lease_can_be_reclaimed_by_another_owner(self):
        now_ms = 1800000000000
        self.assertTrue(self.journal.acquire_lease(
            "paper-handoff", "expired-owner", now_ms=now_ms, ttl_ms=1000
        ))
        self.assertTrue(self.journal.acquire_lease(
            "paper-handoff", "recovery-owner", now_ms=now_ms + 1000, ttl_ms=1000
        ))
        self.assertFalse(self.journal.release_lease("paper-handoff", "expired-owner"))
        self.assertTrue(self.journal.release_lease("paper-handoff", "recovery-owner"))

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

    def test_tail_returns_latest_events_in_ascending_sequence_order(self):
        for index in range(12):
            self.journal.append(JournalAppend(
                f"tail-{index + 1}", "SYSTEM_ERROR", {"index": index + 1},
                1000 + index,
            ))
        events = self.journal.tail(limit=5)
        self.assertEqual([event.sequence for event in events], [8, 9, 10, 11, 12])
        self.assertEqual(
            [event.event_id for event in events],
            ["tail-8", "tail-9", "tail-10", "tail-11", "tail-12"],
        )
        self.assertTrue(self.journal.verify_integrity())

    def test_verified_tail_checks_hash_chain_and_returns_same_view(self):
        for index in range(4):
            self.journal.append(JournalAppend(
                f"verified-tail-{index + 1}",
                "SYSTEM_ERROR",
                {"index": index + 1},
                2000 + index,
            ))
        events = self.journal.verified_tail(limit=2)
        self.assertEqual([event.sequence for event in events], [3, 4])
        self.assertEqual(
            [event.event_id for event in events],
            ["verified-tail-3", "verified-tail-4"],
        )

    def test_verified_tail_is_stable_when_writer_appends_after_read(self):
        self.journal.append(JournalAppend(
            "verified-tail-before", "SYSTEM_ERROR", {"state": "before"}, 3000
        ))
        writer = DecisionJournal(self.path)
        rows_verified = threading.Event()
        release_tail = threading.Event()
        original_verify_rows = self.journal._verify_rows

        def pause_after_verification(rows):
            original_verify_rows(rows)
            rows_verified.set()
            if not release_tail.wait(timeout=5):
                raise RuntimeError("timed out waiting to release verified tail")

        self.journal._verify_rows = pause_after_verification
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self.journal.verified_tail, limit=10)
                self.assertTrue(rows_verified.wait(timeout=5))
                writer.append(JournalAppend(
                    "verified-tail-after", "SYSTEM_ERROR", {"state": "after"}, 3001
                ))
                release_tail.set()
                first_view = future.result(timeout=5)
        finally:
            release_tail.set()
            self.journal._verify_rows = original_verify_rows
            writer.close()

        self.assertEqual(
            [event.event_id for event in first_view],
            ["verified-tail-before"],
        )
        self.assertEqual(
            [event.event_id for event in self.journal.verified_tail(limit=10)],
            ["verified-tail-before", "verified-tail-after"],
        )

    def test_tail_rejects_invalid_limits(self):
        for limit in (0, -1, True, 10001, "10"):
            with self.subTest(limit=limit):
                with self.assertRaises(JournalValidationError):
                    self.journal.tail(limit=limit)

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
