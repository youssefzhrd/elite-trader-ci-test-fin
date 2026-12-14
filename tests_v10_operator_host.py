"""Tests for the composed Windows operator security bootstrap."""
import os
import tempfile
import unittest
from pathlib import Path

from elite_trader_v10.operator_host import OperatorHostSecurity
from elite_trader_v10.operator_session import OperatorSessionError


class OperatorHostSecurityTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows host bootstrap requires DPAPI")
    def test_first_run_login_challenge_and_session_executor_are_composed(self):
        with tempfile.TemporaryDirectory() as directory:
            host = OperatorHostSecurity.create_windows(Path(directory) / "EliteTrader")
            try:
                self.assertTrue(host.first_run_required)
                host.initialize_first_operator(
                    "operator", "correct horse battery staple", "local-operator-1",
                    now_ms=1_800_000_000_000,
                )
                self.assertFalse(host.first_run_required)
                token = host.authenticate(
                    "operator", "correct horse battery staple", now_ms=1_800_000_000_001,
                )
                claims = {
                    "snapshot_id": "snapshot-1", "scan_cycle_id": "cycle-1",
                    "candidate_id": "candidate-1", "evaluation_id": "evaluation-1",
                    "engine_event_id": "engine-1", "position_id": "position-1",
                    "strategy_id": "trend", "strategy_version": "v1",
                    "symbol": "BTCUSDT", "timeframe": "5m", "side": "LONG",
                    "stop_price": "100", "requested_notional": "20",
                }
                challenge = host.issue_approval_challenge(
                    token, claims, now_ms=1_800_000_000_002,
                )
                assertion = host.approve_challenge(
                    token, challenge, now_ms=1_800_000_000_003,
                )
                principal, session = host.sessions.approval_identity(
                    token, now_ms=1_800_000_000_004,
                )
                record = host.authority.consumption_record(
                    assertion, claims, principal, session, now_ms=1_800_000_000_005,
                )
                self.assertEqual(record.event_type, "OPERATOR_APPROVAL_CONSUMED")
                host.replace_password(
                    "operator", "correct horse battery staple", "new secure passphrase 2026",
                    now_ms=1_800_000_000_006,
                )
                with self.assertRaisesRegex(OperatorSessionError, "invalid or expired"):
                    host.sessions.require_session(token, now_ms=1_800_000_000_007)
                self.assertIsNone(host.credentials.verify("operator", "correct horse battery staple"))
                self.assertEqual(host.credentials.verify("operator", "new secure passphrase 2026"), "local-operator-1")
            finally:
                host.close()

    @unittest.skipUnless(os.name != "nt", "This test requires a non-Windows host")
    def test_windows_bootstrap_fails_closed_off_windows(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(OSError, "only on Windows"):
                OperatorHostSecurity.create_windows(Path(directory) / "EliteTrader")


if __name__ == "__main__":
    unittest.main()
