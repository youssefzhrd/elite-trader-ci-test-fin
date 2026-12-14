"""Security tests for local operator authentication and session-bound approval."""
import unittest
from threading import Event, Thread

from elite_trader_v10.operator_approval import OperatorApprovalAuthority
from elite_trader_v10.operator_session import OperatorSessionError, OperatorSessionManager


class OperatorSessionManagerTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000_000
        self.authority = OperatorApprovalAuthority(b"session-test-key-material-" * 2)
        self.manager = OperatorSessionManager(
            lambda username, password: (
                "principal-1" if username == "operator" and password == "correct horse" else None
            ),
            self.authority,
            session_ttl_ms=10_000,
            idle_ttl_ms=5_000,
            max_failed_attempts=2,
            lockout_ms=2_000,
        )
        self.claims = {
            "snapshot_id": "snapshot-1", "scan_cycle_id": "cycle-1",
            "candidate_id": "candidate-1", "evaluation_id": "evaluation-1",
            "engine_event_id": "engine-1", "position_id": "position-1",
            "strategy_id": "trend", "strategy_version": "v1",
            "symbol": "BTCUSDT", "timeframe": "5m", "side": "LONG",
            "stop_price": "100", "requested_notional": "20",
        }

    def tearDown(self):
        self.manager.close()

    def _login(self):
        return self.manager.authenticate("operator", "correct horse", now_ms=self.now)

    def test_authenticated_session_issues_and_approves_candidate_bound_challenge(self):
        token = self._login()
        challenge = self.manager.issue_approval_challenge(
            token, self.claims, now_ms=self.now + 1,
        )
        assertion = self.manager.approve_challenge(
            token, challenge, now_ms=self.now + 2,
        )
        principal, session = self.manager.approval_identity(token, now_ms=self.now + 3)
        record = self.authority.consumption_record(
            assertion, self.claims, principal, session, now_ms=self.now + 4,
        )
        self.assertEqual(principal, "principal-1")
        self.assertEqual(record.event_type, "OPERATOR_APPROVAL_CONSUMED")

    def test_challenge_cannot_be_approved_from_another_login_session(self):
        first = self._login()
        second = self._login()
        challenge = self.manager.issue_approval_challenge(
            first, self.claims, now_ms=self.now + 1,
        )
        with self.assertRaisesRegex(OperatorSessionError, "invalid for this session"):
            self.manager.approve_challenge(second, challenge, now_ms=self.now + 2)

    def test_invalid_credentials_fail_closed_and_lock_out_after_limit(self):
        for _ in range(2):
            with self.assertRaisesRegex(OperatorSessionError, "invalid credentials"):
                self.manager.authenticate("operator", "wrong", now_ms=self.now)
        with self.assertRaisesRegex(OperatorSessionError, "temporarily locked"):
            self.manager.authenticate("operator", "correct horse", now_ms=self.now + 1)
        token = self.manager.authenticate(
            "operator", "correct horse", now_ms=self.now + 2_001,
        )
        self.assertTrue(token)

    def test_absolute_session_expiry_is_enforced(self):
        token = self._login()
        with self.assertRaisesRegex(OperatorSessionError, "invalid or expired"):
            self.manager.require_session(token, now_ms=self.now + 10_001)

    def test_idle_session_expiry_is_enforced(self):
        token = self._login()
        with self.assertRaisesRegex(OperatorSessionError, "invalid or expired"):
            self.manager.require_session(token, now_ms=self.now + 5_001)

    def test_logout_revokes_session_immediately(self):
        token = self._login()
        self.manager.logout(token)
        with self.assertRaisesRegex(OperatorSessionError, "invalid or expired"):
            self.manager.require_session(token, now_ms=self.now + 1)

    def test_backward_clock_is_rejected(self):
        token = self._login()
        with self.assertRaisesRegex(OperatorSessionError, "clock moved backwards"):
            self.manager.require_session(token, now_ms=self.now - 1)

    def test_live_identity_validation_tracks_logout_and_expiry(self):
        token = self._login()
        principal, session = self.manager.approval_identity(token, now_ms=self.now + 1)
        self.assertTrue(self.manager.validate_identity(principal, session, now_ms=self.now + 2))
        self.manager.logout(token)
        self.assertFalse(self.manager.validate_identity(principal, session, now_ms=self.now + 3))

    def test_logout_is_serialized_after_inflight_approval_consumption(self):
        token = self._login()
        principal, session = self.manager.approval_identity(token, now_ms=self.now + 1)
        action_entered = Event()
        allow_commit = Event()
        logout_started = Event()
        logout_finished = Event()
        outcome = []

        def commit():
            action_entered.set()
            self.assertTrue(allow_commit.wait(timeout=3))
            return "journal-committed"

        def consume():
            outcome.append(self.manager.execute_if_identity_active(
                principal, session, now_ms=self.now + 2, action=commit,
            ))

        def logout():
            logout_started.set()
            self.manager.logout(token)
            logout_finished.set()

        consumer = Thread(target=consume)
        revoker = Thread(target=logout)
        consumer.start()
        self.assertTrue(action_entered.wait(timeout=3))
        revoker.start()
        self.assertTrue(logout_started.wait(timeout=3))
        self.assertFalse(logout_finished.wait(timeout=0.05))
        allow_commit.set()
        consumer.join(timeout=3)
        revoker.join(timeout=3)

        self.assertFalse(consumer.is_alive())
        self.assertFalse(revoker.is_alive())
        self.assertEqual(outcome, [(True, "journal-committed")])
        self.assertTrue(logout_finished.is_set())
        self.assertFalse(self.manager.validate_identity(
            principal, session, now_ms=self.now + 3,
        ))

    def test_shutdown_waits_for_inflight_approval_commit_then_closes_manager(self):
        token = self._login()
        principal, session = self.manager.approval_identity(token, now_ms=self.now + 1)
        action_entered = Event()
        allow_commit = Event()
        shutdown_started = Event()
        shutdown_finished = Event()
        outcome = []

        def commit():
            action_entered.set()
            self.assertTrue(allow_commit.wait(timeout=3))
            return "durable-request-committed"

        def consume():
            outcome.append(self.manager.execute_if_identity_active(
                principal, session, now_ms=self.now + 2, action=commit,
            ))

        def shutdown():
            shutdown_started.set()
            self.manager.close()
            shutdown_finished.set()

        consumer = Thread(target=consume)
        closer = Thread(target=shutdown)
        consumer.start()
        self.assertTrue(action_entered.wait(timeout=3))
        closer.start()
        self.assertTrue(shutdown_started.wait(timeout=3))
        self.assertFalse(shutdown_finished.wait(timeout=0.05))
        allow_commit.set()
        consumer.join(timeout=3)
        closer.join(timeout=3)

        self.assertFalse(consumer.is_alive())
        self.assertFalse(closer.is_alive())
        self.assertEqual(outcome, [(True, "durable-request-committed")])
        self.assertTrue(shutdown_finished.is_set())
        self.assertFalse(self.manager.validate_identity(
            principal, session, now_ms=self.now + 3,
        ))
        called = []
        active, result = self.manager.execute_if_identity_active(
            principal, session, now_ms=self.now + 4,
            action=lambda: called.append(True),
        )
        self.assertFalse(active)
        self.assertIsNone(result)
        self.assertEqual(called, [])

    def test_revoked_session_cannot_run_approval_consumption_callback(self):
        token = self._login()
        principal, session = self.manager.approval_identity(token, now_ms=self.now + 1)
        self.manager.logout(token)
        called = []
        active, result = self.manager.execute_if_identity_active(
            principal, session, now_ms=self.now + 2,
            action=lambda: called.append(True),
        )
        self.assertFalse(active)
        self.assertIsNone(result)
        self.assertEqual(called, [])

    def test_credential_change_callback_revokes_sessions_atomically(self):
        token = self._login()
        identity = self.manager.approval_identity(token, now_ms=self.now + 1)
        result = self.manager.run_and_invalidate_sessions(
            lambda: "credential-record-replaced",
        )
        self.assertEqual(result, "credential-record-replaced")
        self.assertFalse(self.manager.validate_identity(*identity, now_ms=self.now + 2))

    def test_invalidate_all_sessions_revokes_every_identity(self):
        first = self._login()
        second = self._login()
        first_identity = self.manager.approval_identity(first, now_ms=self.now + 1)
        second_identity = self.manager.approval_identity(second, now_ms=self.now + 2)
        self.manager.invalidate_all_sessions()
        self.assertFalse(self.manager.validate_identity(*first_identity, now_ms=self.now + 3))
        self.assertFalse(self.manager.validate_identity(*second_identity, now_ms=self.now + 3))

    def test_closed_manager_rejects_new_authentication_and_session_checks(self):
        token = self._login()
        principal, session = self.manager.approval_identity(token, now_ms=self.now + 1)
        self.manager.close()
        with self.assertRaisesRegex(OperatorSessionError, "manager is closed"):
            self.manager.authenticate("operator", "correct horse", now_ms=self.now + 2)
        with self.assertRaisesRegex(OperatorSessionError, "manager is closed"):
            self.manager.require_session(token, now_ms=self.now + 2)
        self.assertFalse(self.manager.validate_identity(principal, session, now_ms=self.now + 2))

    def test_credential_verifier_exception_does_not_authenticate(self):
        broken = OperatorSessionManager(
            lambda username, password: (_ for _ in ()).throw(RuntimeError("secret backend detail")),
            self.authority,
        )
        try:
            with self.assertRaisesRegex(OperatorSessionError, "invalid credentials"):
                broken.authenticate("operator", "correct horse", now_ms=self.now)
        finally:
            broken.close()


if __name__ == "__main__":
    unittest.main()
