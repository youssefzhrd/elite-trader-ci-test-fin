"""Tests for versioned, credential-safe dashboard JSON serialization."""
import json
from dataclasses import replace
import unittest
from decimal import Decimal

from elite_trader_v10.operator_api import (
    DashboardAccessGrant,
    DASHBOARD_API_SCHEMA_VERSION,
    DashboardSerializationError,
    snapshot_to_dict,
    snapshot_to_json,
    handle_dashboard_request,
)
from elite_trader_v10.operator_dashboard import OperatorDashboardBuilder
from elite_trader_v10.handoff import PaperCandidateExecutor
from elite_trader_v10.journal import JournalAppend


class OperatorDashboardSerializationTests(unittest.TestCase):
    def setUp(self):
        self.base = OperatorDashboardBuilderTestsFixture()

    def tearDown(self):
        self.base.close()

    def test_json_contract_contains_expected_sections_and_schema_version(self):
        snapshot = self.base.builder.build(
            pipeline_result=self.base.pipeline_result,
            market_data_health={"status": "HEALTHY", "source": "public"},
            generated_at_ms=1800000000100,
        )
        data = snapshot_to_dict(snapshot)
        self.assertEqual(data["api_schema_version"], DASHBOARD_API_SCHEMA_VERSION)
        self.assertIn("account", data)
        self.assertIn("positions", data)
        self.assertIn("markets", data)
        self.assertIn("strategies", data)
        self.assertIn("candidates", data)
        self.assertIn("recent_events", data)
        self.assertIn("health", data)
        self.assertFalse(data["health"]["live_trading_enabled"])
        self.assertEqual(json.loads(snapshot_to_json(snapshot)), data)

    def test_health_age_decimal_is_serialized_as_a_finite_decimal_string(self):
        snapshot = self.base.builder.build(
            market_data_health={"status": "HEALTHY", "age_seconds": Decimal("1.25")},
            generated_at_ms=1800000000105,
        )
        self.assertEqual(
            snapshot_to_dict(snapshot)["health"]["market_data_health"]["age_seconds"],
            "1.25",
        )
    def test_unknown_health_fields_and_credentials_are_never_serialized(self):
        snapshot = self.base.builder.build(
            market_data_health={
                "status": "HEALTHY",
                "source": "public_market_data",
                "api_key": "DO_NOT_LEAK_API_KEY",
                "secret": "DO_NOT_LEAK_SECRET",
                "password": "DO_NOT_LEAK_PASSWORD",
                "token": "DO_NOT_LEAK_TOKEN",
            },
            generated_at_ms=1800000000101,
        )
        serialized = snapshot_to_json(snapshot)
        self.assertNotIn("DO_NOT_LEAK", serialized)
        self.assertNotIn("api_key", serialized)
        self.assertNotIn("secret", serialized)
        self.assertEqual(
            snapshot_to_dict(snapshot)["health"]["market_data_health"],
            {"status": "HEALTHY", "source": "public_market_data"},
        )

    def test_journal_event_payloads_never_enter_dashboard_json(self):
        self.base.journal.append(JournalAppend(
            "secret-bearing-event-id", "SYSTEM_ERROR",
            {"api_key": "DO_NOT_LEAK_EVENT_PAYLOAD", "secret": "DO_NOT_LEAK_SECRET"},
        ))
        snapshot = self.base.builder.build(generated_at_ms=1800000000106)
        serialized = snapshot_to_json(snapshot)
        self.assertNotIn("DO_NOT_LEAK", serialized)
        self.assertNotIn('"payload"', serialized)
        self.assertIn("secret-bearing-event-id", serialized)
    def test_dashboard_identifiers_and_candidate_reasons_are_bounded_and_credential_safe(self):
        snapshot = self.base.builder.build(
            pipeline_result=self.base.pipeline_result, generated_at_ms=1800000000107
        )
        invalid_snapshots = [
            replace(snapshot, account_id="api_key=DO_NOT_LEAK_ACCOUNT"),
            replace(
                snapshot,
                candidates=(
                    replace(snapshot.candidates[0], reason="access_token=DO_NOT_LEAK_REASON"),
                    *snapshot.candidates[1:],
                ),
            ),
            replace(
                snapshot,
                candidates=(
                    replace(snapshot.candidates[0], reason="x" * 257),
                    *snapshot.candidates[1:],
                ),
            ),
        ]
        for invalid in invalid_snapshots:
            with self.subTest(snapshot=invalid):
                with self.assertRaises(DashboardSerializationError):
                    snapshot_to_json(invalid)

    def test_secret_bearing_event_identifier_is_not_serialized(self):
        self.base.journal.append(JournalAppend(
            "api_key=DO_NOT_LEAK_EVENT_ID", "SYSTEM_ERROR", {}
        ))
        snapshot = self.base.builder.build(generated_at_ms=1800000000108)
        with self.assertRaises(DashboardSerializationError):
            snapshot_to_json(snapshot)
    def test_non_finite_safe_health_values_are_rejected(self):
        snapshot = self.base.builder.build(
            market_data_health={"status": "HEALTHY", "age_seconds": float("nan")},
            generated_at_ms=1800000000102,
        )
        with self.assertRaises(DashboardSerializationError):
            snapshot_to_json(snapshot)

    def test_secret_like_health_source_and_malformed_health_values_are_rejected(self):
        invalid_health = (
            {"source": "api_key=DO_NOT_LEAK_SECRET"},
            {"status": "token=DO_NOT_LEAK"},
            {"last_success_at": "password=DO_NOT_LEAK"},
            {"age_seconds": -1},
            {"consecutive_failures": True},
            {"stale": "false"},
        )
        for health in invalid_health:
            with self.subTest(health=health):
                snapshot = self.base.builder.build(
                    market_data_health=health, generated_at_ms=1800000000103
                )
                with self.assertRaises(DashboardSerializationError):
                    snapshot_to_json(snapshot)

    def test_read_only_api_hides_internal_serialization_errors(self):
        snapshot = self.base.builder.build(
            market_data_health={"source": "api_key=DO_NOT_LEAK_SECRET"},
            generated_at_ms=1800000000104,
        )
        grant = DashboardAccessGrant(
            "paired-device", "session", frozenset({"dashboard:read"}),
            1800000000000, 1800000005000,
        )
        response = handle_dashboard_request(
            "GET", "/v1/dashboard", snapshot,
            access_grant=grant, now_ms=1800000000200,
        )
        self.assertEqual(response.status_code, 500)
        self.assertEqual(json.loads(response.body), {"error": "internal_error"})
        self.assertNotIn("DO_NOT_LEAK", response.body)
        self.assertEqual(response.headers["Cache-Control"], "no-store, max-age=0")
    def test_wrong_snapshot_type_is_rejected(self):
        with self.assertRaises(TypeError):
            snapshot_to_dict({"snapshot_id": "not-a-snapshot"})


class OperatorDashboardBuilderTestsFixture:
    def __init__(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from elite_trader_v10.accounting import AccountingLedger
        from elite_trader_v10.journal import DecisionJournal
        from elite_trader_v10.pipeline import DecisionPipeline
        from tests_v10_intelligence import make_cycle

        self.temp = TemporaryDirectory()
        root = Path(self.temp.name)
        self.ledger = AccountingLedger(root / "ledger.sqlite3", "api-account", "100")
        self.journal = DecisionJournal(root / "journal.sqlite3")
        self.cycle, _ = make_cycle("BTCUSDT", kind="bull")
        self.pipeline_result = DecisionPipeline(journal=self.journal).run(self.cycle)
        self.builder = OperatorDashboardBuilder(self.ledger, self.journal)

    def close(self):
        self.journal.close()
        self.ledger.close()
        self.temp.cleanup()



class DashboardReadOnlyRouteTests(unittest.TestCase):
    def setUp(self):
        self.base = OperatorDashboardBuilderTestsFixture()
        self.snapshot = self.base.builder.build(generated_at_ms=1800000000200)
        self.grant = DashboardAccessGrant(
            device_id="paired-device-1",
            session_id="session-1",
            scopes=frozenset({"dashboard:read"}),
            issued_at_ms=1800000000000,
            expires_at_ms=1800000005000,
        )

    def tearDown(self):
        self.base.close()

    def test_get_dashboard_returns_versioned_json_and_no_store_headers(self):
        response = handle_dashboard_request("GET", "/v1/dashboard", self.snapshot, access_grant=self.grant, now_ms=1800000000201)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.body)["api_schema_version"], DASHBOARD_API_SCHEMA_VERSION)
        self.assertEqual(response.headers["Cache-Control"], "no-store, max-age=0")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["Content-Type"], "application/json; charset=utf-8")

    def test_mutating_method_is_rejected_and_only_get_is_allowed(self):
        response = handle_dashboard_request("POST", "/v1/dashboard", self.snapshot, access_grant=self.grant, now_ms=1800000000201)
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response.headers["Allow"], "GET")
        self.assertEqual(json.loads(response.body), {"error": "method_not_allowed"})

    def test_unknown_route_is_not_found(self):
        response = handle_dashboard_request("GET", "/v1/execute", self.snapshot, access_grant=self.grant, now_ms=1800000000201)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(json.loads(response.body), {"error": "not_found"})

    def test_no_operator_resolution_or_risk_reset_route_is_exposed(self):
        for path in (
            "/v1/reconciliation/resolve",
            "/v1/risk/reset",
            "/v1/operator/approval",
        ):
            with self.subTest(path=path):
                response = handle_dashboard_request(
                    "POST", path, self.snapshot,
                    access_grant=self.grant, now_ms=1800000000201,
                )
                self.assertEqual(response.status_code, 404)
                self.assertEqual(json.loads(response.body), {"error": "not_found"})
                self.assertNotIn("Allow", response.headers)
    def test_unauthorized_request_fails_closed_without_serializing_snapshot(self):
        response = handle_dashboard_request("GET", "/v1/dashboard", object())
        self.assertEqual(response.status_code, 401)
        self.assertEqual(json.loads(response.body), {"error": "unauthorized"})
        self.assertNotIn("Allow", response.headers)

    def test_wrong_scope_expired_future_or_revoked_grants_are_rejected(self):
        invalid_grants = (
            DashboardAccessGrant("device", "session", frozenset({"dashboard:write"}), 1, 10),
            DashboardAccessGrant("device", "session", frozenset({"dashboard:read", "trading:write"}), 1, 10),
            DashboardAccessGrant("device", "session", frozenset({"dashboard:read"}), 1, 10),
            DashboardAccessGrant("device", "session", frozenset({"dashboard:read"}), 20, 30),
            DashboardAccessGrant("device", "session", frozenset({"dashboard:read"}), 1, 30, revoked=True),
        )
        timestamps = (5, 5, 10, 5, 5)
        for grant, now_ms in zip(invalid_grants, timestamps):
            with self.subTest(grant=grant):
                response = handle_dashboard_request(
                    "GET", "/v1/dashboard", self.snapshot,
                    access_grant=grant, now_ms=now_ms,
                )
                self.assertEqual(response.status_code, 401)

    def test_malformed_grant_identifiers_scopes_and_timestamps_are_rejected(self):
        invalid_grants = (
            DashboardAccessGrant("device" + chr(10) + "forged", "session", frozenset({"dashboard:read"}), 1, 10),
            DashboardAccessGrant("device", "session", set({"dashboard:read"}), 1, 10),
            DashboardAccessGrant("device", "session", frozenset({" dashboard:read"}), 1, 10),
            DashboardAccessGrant("device", "session", frozenset({"dashboard:read"}), -1, 10),
            DashboardAccessGrant("x" * 129, "session", frozenset({"dashboard:read"}), 1, 10),
        )
        for grant in invalid_grants:
            with self.subTest(grant=grant):
                response = handle_dashboard_request(
                    "GET", "/v1/dashboard", self.snapshot,
                    access_grant=grant, now_ms=5,
                )
                self.assertEqual(response.status_code, 401)

    def test_grant_requires_nonempty_device_and_session_identity(self):
        grant = DashboardAccessGrant("", "session", frozenset({"dashboard:read"}), 1, 10)
        response = handle_dashboard_request(
            "GET", "/v1/dashboard", self.snapshot, access_grant=grant, now_ms=5
        )
        self.assertEqual(response.status_code, 401)

    def test_query_string_and_noncanonical_paths_are_not_matched(self):
        for path in ("/v1/dashboard?debug=1", "/v1/dashboard/", "/v1//dashboard", "/v1/%64ashboard"):
            with self.subTest(path=path):
                response = handle_dashboard_request("GET", path, self.snapshot, access_grant=self.grant, now_ms=1800000000201)
                self.assertEqual(response.status_code, 404)

    def test_missing_clock_or_invalid_clock_fails_closed(self):
        response = handle_dashboard_request(
            "GET", "/v1/dashboard", self.snapshot, access_grant=self.grant
        )
        self.assertEqual(response.status_code, 401)
        with self.assertRaises(TypeError):
            handle_dashboard_request(
                "GET", "/v1/dashboard", self.snapshot,
                access_grant=self.grant, now_ms=True,
            )

    def test_response_headers_are_immutable(self):
        response = handle_dashboard_request("GET", "/v1/dashboard", self.snapshot, access_grant=self.grant, now_ms=1800000000201)
        with self.assertRaises(TypeError):
            response.headers["Cache-Control"] = "public"


if __name__ == "__main__":
    unittest.main()
