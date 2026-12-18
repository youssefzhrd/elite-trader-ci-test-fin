"""Security regressions for candidate-bound one-time operator approval."""
from pathlib import Path
import tempfile
import unittest

from elite_trader_v10.journal import (
    DecisionJournal, JournalAppend, JournalConflictError,
)
from elite_trader_v10.operator_approval import (
    OperatorApprovalAuthority, OperatorApprovalError,
)


class OperatorApprovalAuthorityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.journal = DecisionJournal(Path(self.temp.name) / "journal.sqlite3")
        self.authority = OperatorApprovalAuthority(b"test-only-key-material-" * 2)
        self.now = 1_800_000_000_000
        self.principal = "local-operator-1"
        self.session = "windows-session-opaque-1"
        self.claims = {
            "snapshot_id": "snapshot-1",
            "scan_cycle_id": "cycle-1",
            "candidate_id": "candidate-1",
            "evaluation_id": "evaluation-1",
            "engine_event_id": "engine-event-1",
            "position_id": "position-1",
            "strategy_id": "trend-following",
            "strategy_version": "v3",
            "symbol": "BTCUSDT",
            "timeframe": "5m",
            "side": "LONG",
            "stop_price": "110.00",
            "requested_notional": "20.00",
        }
        self.challenge = self.authority.issue_challenge(
            self.principal, self.session, self.claims, now_ms=self.now
        )
        self.assertion = self.authority.approve_challenge(
            self.challenge, self.principal, self.session, now_ms=self.now + 1
        )

    def tearDown(self):
        self.journal.close()
        self.temp.cleanup()

    def _record(self, **kwargs):
        return self.authority.consumption_record(
            self.assertion, self.claims, self.principal, self.session,
            now_ms=self.now + 2, **kwargs,
        )

    def test_valid_assertion_is_bound_to_principal_session_and_exact_trade(self):
        record = self._record()
        self.assertEqual(record.event_type, "OPERATOR_APPROVAL_CONSUMED")
        self.assertEqual(record.payload["claims"], self.claims)
        self.assertEqual(record.payload["principal_id"], self.principal)
        self.assertEqual(record.payload["session_id"], self.session)
        self.assertTrue(self.journal.verify_integrity())

    def test_short_signing_key_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "at least 32 bytes"):
            OperatorApprovalAuthority(b"too-short")

    def test_wrong_principal_or_session_is_rejected(self):
        with self.assertRaisesRegex(OperatorApprovalError, "another principal or session"):
            self.authority.consumption_record(
                self.assertion, self.claims, "different-principal", self.session,
                now_ms=self.now + 2,
            )
        with self.assertRaisesRegex(OperatorApprovalError, "another principal"):
            self.authority.approve_challenge(
                self.challenge, "different-principal", self.session, now_ms=self.now + 1
            )
        with self.assertRaisesRegex(OperatorApprovalError, "another session"):
            self.authority.approve_challenge(
                self.challenge, self.principal, "different-session", now_ms=self.now + 1
            )

    def test_expired_challenge_and_assertion_are_rejected(self):
        challenge = self.authority.issue_challenge(
            self.principal, self.session, self.claims,
            now_ms=self.now, ttl_ms=1_000,
        )
        with self.assertRaisesRegex(OperatorApprovalError, "expired"):
            self.authority.approve_challenge(
                challenge, self.principal, self.session, now_ms=self.now + 1_001
            )
        with self.assertRaisesRegex(OperatorApprovalError, "expired"):
            self.authority.consumption_record(
                self.assertion, self.claims, self.principal, self.session,
                now_ms=self.now + 60_001,
            )

    def test_changed_candidate_or_execution_parameters_are_rejected(self):
        changed = dict(self.claims)
        changed["requested_notional"] = "21.00"
        with self.assertRaisesRegex(OperatorApprovalError, "does not match"):
            self.authority.consumption_record(
                self.assertion, changed, self.principal, self.session,
                now_ms=self.now + 2,
            )
        changed = dict(self.claims)
        changed["position_id"] = "different-position"
        with self.assertRaisesRegex(OperatorApprovalError, "does not match"):
            self.authority.consumption_record(
                self.assertion, changed, self.principal, self.session,
                now_ms=self.now + 2,
            )

    def test_tampered_assertion_is_rejected(self):
        payload, signature = self.assertion.split(".")
        replacement = ("A" if signature[0] != "A" else "B") + signature[1:]
        with self.assertRaisesRegex(OperatorApprovalError, "signature is invalid"):
            self.authority.consumption_record(
                payload + "." + replacement, self.claims, self.principal,
                self.session, now_ms=self.now + 2,
            )

    def test_replayed_nonce_conflicts_even_for_same_trade(self):
        first = self._record()
        second = self._record()
        self.assertEqual(first.event_id, second.event_id)
        self.assertNotEqual(
            first.payload["consumption_attempt_id"],
            second.payload["consumption_attempt_id"],
        )
        self.journal.append(first)
        with self.assertRaises(JournalConflictError):
            self.journal.append(second)
        self.assertEqual(self.journal.event_count, 1)
        self.assertTrue(self.journal.verify_integrity())

    def test_consumption_and_execution_request_share_one_atomic_journal_batch(self):
        consumption = self._record()
        request = JournalAppend(
            event_id="paper-request:engine-event-1",
            event_type="PAPER_EXECUTION_REQUEST",
            occurred_at_ms=self.now + 2,
            payload={"engine_event_id": "engine-event-1"},
        )
        self.journal._conn.execute("""
            CREATE TRIGGER fail_paper_request
            BEFORE INSERT ON decision_events
            WHEN NEW.event_id = 'paper-request:engine-event-1'
            BEGIN
                SELECT RAISE(ABORT, 'injected request publication failure');
            END;
        """)
        with self.assertRaises(Exception):
            self.journal.append_batch((consumption, request))
        self.assertEqual(self.journal.event_count, 0)
        self.assertTrue(self.journal.verify_integrity())
        self.journal._conn.execute("DROP TRIGGER fail_paper_request")
        self.journal.append_batch((self._record(), request))
        self.assertEqual(self.journal.event_count, 2)
        self.assertEqual(
            {event.event_type for event in self.journal.read()},
            {"OPERATOR_APPROVAL_CONSUMED", "PAPER_EXECUTION_REQUEST"},
        )
        self.assertTrue(self.journal.verify_integrity())


    def test_same_assertion_cannot_be_consumed_concurrently_by_two_journal_connections(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading

        other = DecisionJournal(Path(self.temp.name) / "journal.sqlite3")
        barrier = threading.Barrier(2)

        def consume(journal, request_id):
            record = self._record()
            request = JournalAppend(
                event_id=request_id,
                event_type="PAPER_EXECUTION_REQUEST",
                occurred_at_ms=self.now + 2,
                payload={"engine_event_id": request_id.removeprefix("paper-request:")},
            )
            barrier.wait(timeout=5)
            try:
                journal.append_batch((record, request))
                return "committed"
            except JournalConflictError:
                return "replay-rejected"

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = tuple(pool.map(
                    lambda args: consume(*args),
                    ((self.journal, "paper-request:concurrent-a"),
                     (other, "paper-request:concurrent-b")),
                ))
            self.assertCountEqual(outcomes, ("committed", "replay-rejected"))
            events = self.journal.read()
            self.assertEqual(len(events), 2)
            self.assertEqual(
                sum(event.event_type == "OPERATOR_APPROVAL_CONSUMED" for event in events), 1
            )
            self.assertEqual(
                sum(event.event_type == "PAPER_EXECUTION_REQUEST" for event in events), 1
            )
            self.assertTrue(self.journal.verify_integrity())
            self.assertTrue(other.verify_integrity())
        finally:
            other.close()


if __name__ == "__main__":
    unittest.main()
