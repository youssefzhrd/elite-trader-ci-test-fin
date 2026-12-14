"""Tests for the composed Windows operator security bootstrap."""
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from elite_trader_v10.operator_host import OperatorHostSecurity, OperatorHostSecurityError
from elite_trader_v10.operator_session import OperatorSessionError
from elite_trader_v10.handoff import PaperCandidateExecutor
from elite_trader_v10.operator_dashboard import OperatorDashboardBuilder
from tests_v10_operator_api import OperatorDashboardBuilderTestsFixture


class OperatorHostSecurityTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows host bootstrap requires DPAPI")
    def test_first_run_login_challenge_and_session_executor_are_composed(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = OperatorDashboardBuilderTestsFixture()
            try:
                snapshot = OperatorDashboardBuilder(
                    fixture.ledger, fixture.journal,
                    candidate_executor=PaperCandidateExecutor(fixture.journal),
                ).build(
                    pipeline_result=fixture.pipeline_result,
                    allow_unvalidated_paper=True,
                    generated_at_ms=1_800_000_000_000,
                )
                current = {"snapshot": snapshot, "pipeline": fixture.pipeline_result}
                provider = lambda: (current["snapshot"], current["pipeline"])
                host = OperatorHostSecurity.create_windows(
                    Path(directory) / "EliteTrader", snapshot_context_provider=provider,
                )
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
                    candidate = next(item for item in snapshot.candidates if item.can_submit_paper)
                    challenge = host.issue_approval_challenge(
                        token, snapshot, fixture.pipeline_result, candidate.candidate_id,
                        event_id="engine-1", position_id="position-1",
                        requested_notional="20", now_ms=1_800_000_000_001,
                    )
                    assertion = host.approve_challenge(
                        token, challenge, now_ms=1_800_000_000_002,
                    )
                    claims = PaperCandidateExecutor.build_approval_claims(
                        fixture.pipeline_result, candidate.candidate_id,
                        snapshot_id=snapshot.snapshot_id, event_id="engine-1",
                        position_id="position-1", requested_notional="20",
                    )
                    principal, session = host.sessions.approval_identity(
                        token, now_ms=1_800_000_000_003,
                    )
                    executor = host.executor_for_session(
                        fixture.journal, token, now_ms=1_800_000_000_004,
                    )
                    self.assertEqual(executor.principal_id, principal)
                    self.assertEqual(executor.session_id, session)
                    self.assertIsNone(executor.approval_session_validator)
                    self.assertIs(executor.approval_session_guard.__self__, host.sessions)
                    self.assertTrue(executor.approval_snapshot_validator(
                        snapshot.snapshot_id, fixture.pipeline_result, candidate.candidate_id,
                        now_ms=1_800_000_000_005,
                    ))
                    current["snapshot"] = replace(snapshot, snapshot_id="refreshed-snapshot-id")
                    self.assertFalse(executor.approval_snapshot_validator(
                        snapshot.snapshot_id, fixture.pipeline_result, candidate.candidate_id,
                        now_ms=1_800_000_000_005,
                    ))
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
            finally:
                fixture.close()

    @unittest.skipUnless(os.name == "nt", "Windows host bootstrap requires DPAPI")
    def test_challenge_rejects_stale_or_unsafe_dashboard_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = OperatorDashboardBuilderTestsFixture()
            try:
                builder = OperatorDashboardBuilder(
                    fixture.ledger, fixture.journal,
                    candidate_executor=PaperCandidateExecutor(fixture.journal),
                )
                now_ms = 1_800_000_000_100
                fresh = builder.build(
                    pipeline_result=fixture.pipeline_result, allow_unvalidated_paper=True,
                    generated_at_ms=now_ms,
                )
                current = {"snapshot": fresh, "pipeline": fixture.pipeline_result}
                provider = lambda: (current["snapshot"], current["pipeline"])
                host = OperatorHostSecurity.create_windows(
                    Path(directory) / "EliteTrader", snapshot_context_provider=provider,
                )
                try:
                    host.initialize_first_operator(
                        "operator", "correct horse battery staple", "local-operator-1",
                        now_ms=now_ms - 2,
                    )
                    token = host.authenticate(
                        "operator", "correct horse battery staple", now_ms=now_ms - 1,
                    )
                    candidate = next(item for item in fresh.candidates if item.can_submit_paper)
                    stale = replace(fresh, generated_at_ms=now_ms - 60_001)
                    with self.assertRaisesRegex(OperatorHostSecurityError, "no longer current"):
                        host.issue_approval_challenge(
                            token, stale, fixture.pipeline_result, candidate.candidate_id,
                            event_id="stale-snapshot-event", position_id="stale-snapshot-position",
                            requested_notional="20", now_ms=now_ms,
                        )
                    unsafe = replace(fresh, health=replace(fresh.health, ledger_integrity=False))
                    current["snapshot"] = unsafe
                    with self.assertRaisesRegex(OperatorHostSecurityError, "safety gates"):
                        host.issue_approval_challenge(
                            token, unsafe, fixture.pipeline_result, candidate.candidate_id,
                            event_id="unsafe-snapshot-event", position_id="unsafe-snapshot-position",
                            requested_notional="20", now_ms=now_ms,
                        )
                    blocked_candidates = tuple(
                        replace(item, can_submit_paper=False) if item.candidate_id == candidate.candidate_id else item
                        for item in fresh.candidates
                    )
                    blocked = replace(fresh, candidates=blocked_candidates)
                    current["snapshot"] = blocked
                    with self.assertRaisesRegex(OperatorHostSecurityError, "not eligible"):
                        host.issue_approval_challenge(
                            token, blocked, fixture.pipeline_result, candidate.candidate_id,
                            event_id="blocked-snapshot-event", position_id="blocked-snapshot-position",
                            requested_notional="20", now_ms=now_ms,
                        )
                finally:
                    host.close()
            finally:
                fixture.close()

    @unittest.skipUnless(os.name == "nt", "Windows host bootstrap requires DPAPI")
    def test_restart_reloads_credentials_but_never_restores_old_sessions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "EliteTrader"
            first = OperatorHostSecurity.create_windows(root)
            first.initialize_first_operator(
                "operator", "correct horse battery staple", "local-operator-1",
                now_ms=1_800_000_000_000,
            )
            old_token = first.authenticate(
                "operator", "correct horse battery staple", now_ms=1_800_000_000_001,
            )
            first.close()
            restarted = OperatorHostSecurity.create_windows(root)
            try:
                self.assertFalse(restarted.first_run_required)
                with self.assertRaises(OperatorSessionError):
                    restarted.sessions.require_session(old_token, now_ms=1_800_000_000_002)
                new_token = restarted.authenticate(
                    "operator", "correct horse battery staple", now_ms=1_800_000_000_003,
                )
                self.assertTrue(new_token)
            finally:
                restarted.close()

    @unittest.skipUnless(os.name == "nt", "Windows host bootstrap requires DPAPI")
    def test_missing_dpapi_key_with_existing_credentials_refuses_regeneration(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "EliteTrader"
            host = OperatorHostSecurity.create_windows(root)
            host.initialize_first_operator(
                "operator", "correct horse battery staple", "local-operator-1",
                now_ms=1_800_000_000_000,
            )
            host.close()
            (root / "operator-approval.dpapi").unlink()
            with self.assertRaisesRegex(OperatorHostSecurityError, "refusing key regeneration"):
                OperatorHostSecurity.create_windows(root)

    @unittest.skipUnless(os.name == "nt", "Windows host bootstrap requires DPAPI")
    def test_tampered_credential_record_refuses_host_startup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "EliteTrader"
            host = OperatorHostSecurity.create_windows(root)
            host.initialize_first_operator(
                "operator", "correct horse battery staple", "local-operator-1",
                now_ms=1_800_000_000_000,
            )
            host.close()
            import json
            path = root / "operator-credentials.json"
            record = json.loads(path.read_text(encoding="utf-8"))
            record["principal_id"] = "tampered-principal"
            path.write_text(json.dumps(record), encoding="utf-8")
            with self.assertRaisesRegex(OperatorHostSecurityError, "integrity validation failed"):
                OperatorHostSecurity.create_windows(root)

    @unittest.skipUnless(os.name != "nt", "This test requires a non-Windows host")
    def test_windows_bootstrap_fails_closed_off_windows(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(OSError, "only on Windows"):
                OperatorHostSecurity.create_windows(Path(directory) / "EliteTrader")


if __name__ == "__main__":
    unittest.main()
