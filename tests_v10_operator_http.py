"""Tests for the read-only local operator HTTP boundary."""
import json
import unittest
from threading import Event, Thread
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from elite_trader_v10.operator_http import OperatorHttpServer, OperatorHttpServerError


class OperatorHttpServerTests(unittest.TestCase):
    def _server(self, provider=None, *, host="127.0.0.1", port=0, max_workers=16, socket_timeout=3.0):
        return OperatorHttpServer(
            provider or (lambda: object()), host=host, port=port,
            max_workers=max_workers, socket_timeout=socket_timeout,
        )

    def test_loopback_only_and_validation(self):
        for host in ("0.0.0.0", "::1"):
            with self.subTest(host=host):
                with self.assertRaises(OperatorHttpServerError):
                    self._server(lambda: object(), host=host)
        with self.assertRaises(ValueError):
            self._server(lambda: object(), port=True)

    def test_close_before_start_is_safe_and_idempotent(self):
        server = self._server()
        self.assertTrue(server.close())
        self.assertTrue(server.drained)
        self.assertTrue(server.close())
        self.assertTrue(server.drained)

    def test_close_waits_for_active_provider_and_can_be_retried_until_drained(self):
        provider_entered = Event()
        release_provider = Event()
        response_finished = Event()

        def provider():
            provider_entered.set()
            self.assertTrue(release_provider.wait(timeout=3))
            raise RuntimeError("test provider failure")

        server = self._server(provider)
        server.start()

        def request_dashboard():
            try:
                urlopen(
                    f"http://127.0.0.1:{server.address[1]}/dashboard",
                    timeout=3,
                )
            except HTTPError as exc:
                exc.read()
                exc.close()
            finally:
                response_finished.set()

        client = Thread(target=request_dashboard)
        client.start()
        self.assertTrue(provider_entered.wait(timeout=2))
        self.assertFalse(server.close(timeout=0.05))
        self.assertFalse(server.drained)
        release_provider.set()
        client.join(timeout=3)
        self.assertFalse(client.is_alive())
        self.assertTrue(response_finished.is_set())
        self.assertTrue(server.close(timeout=1.0))
        self.assertTrue(server.drained)

    def test_closed_server_cannot_be_restarted(self):
        server = self._server()
        server.close()
        with self.assertRaisesRegex(RuntimeError, "server is closed"):
            server.start()

    def test_worker_limit_rejects_excess_requests_without_spawning_workers(self):
        with self._server(max_workers=1) as server:
            self.assertTrue(server._server._worker_slots.acquire(blocking=False))
            try:
                with self.assertRaises(HTTPError) as ctx:
                    urlopen("http://127.0.0.1:%s/healthz" % server.address[1], timeout=2)
                self.assertEqual(ctx.exception.code, 503)
                self.assertEqual(json.loads(ctx.exception.read()), {"error": "server_busy"})
                self.assertEqual(ctx.exception.headers["Connection"], "close")
                ctx.exception.close()
            finally:
                server._server._worker_slots.release()

    def test_worker_and_socket_timeout_configuration_is_validated(self):
        with self.assertRaises(ValueError):
            self._server(max_workers=0)
        with self.assertRaises(ValueError):
            self._server(max_workers=True)
        with self.assertRaises(ValueError):
            self._server(socket_timeout=0)
        with self.assertRaises(ValueError):
            self._server(socket_timeout=float("inf"))

    def test_untrusted_host_header_is_rejected(self):
        with self._server() as server:
            port = server.address[1]
            bad_hosts = (
                f"attacker.example:{port}",
                f"localhost:{(port % 65535) + 1}",
                f"user@localhost:{port}",
                "localhost",
            )
            for bad_host in bad_hosts:
                with self.subTest(host=bad_host):
                    request = Request(
                        f"http://127.0.0.1:{port}/healthz",
                        headers={"Host": bad_host},
                    )
                    with self.assertRaises(HTTPError) as ctx:
                        urlopen(request, timeout=2)
                    self.assertEqual(ctx.exception.code, 403)
                    self.assertEqual(
                        json.loads(ctx.exception.read()), {"error": "forbidden"}
                    )
                    ctx.exception.close()

    def test_cross_origin_request_is_rejected(self):
        with self._server() as server:
            port = server.address[1]
            for origin in (f"http://attacker.example:{port}", "null"):
                with self.subTest(origin=origin):
                    request = Request(
                        f"http://127.0.0.1:{port}/healthz",
                        headers={"Origin": origin},
                    )
                    with self.assertRaises(HTTPError) as ctx:
                        urlopen(request, timeout=2)
                    self.assertEqual(ctx.exception.code, 403)
                    self.assertEqual(
                        json.loads(ctx.exception.read()), {"error": "forbidden"}
                    )
                    ctx.exception.close()

    def test_cross_site_fetch_metadata_is_rejected(self):
        with self._server() as server:
            port = server.address[1]
            request = Request(
                f"http://127.0.0.1:{port}/healthz",
                headers={"Sec-Fetch-Site": "cross-site"},
            )
            with self.assertRaises(HTTPError) as ctx:
                urlopen(request, timeout=2)
        self.assertEqual(ctx.exception.code, 403)
        ctx.exception.close()

    def test_loopback_origin_is_allowed(self):
        with self._server() as server:
            port = server.address[1]
            request = Request(
                f"http://127.0.0.1:{port}/healthz",
                headers={"Origin": f"http://localhost:{port}"},
            )
            with urlopen(request, timeout=2) as response:
                self.assertEqual(response.status, 200)

    def test_unsupported_method_uses_minimal_hardened_json_error(self):
        with self._server() as server:
            request = Request(
                f"http://127.0.0.1:{server.address[1]}/healthz",
                method="PATCH",
            )
            with self.assertRaises(HTTPError) as ctx:
                urlopen(request, timeout=2)
            self.assertEqual(ctx.exception.code, 501)
            self.assertEqual(json.loads(ctx.exception.read()), {"error": "http_error"})
            self.assertEqual(ctx.exception.headers["Cache-Control"], "no-store")
            self.assertEqual(ctx.exception.headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(ctx.exception.headers["X-Frame-Options"], "DENY")
            self.assertEqual(ctx.exception.headers["Connection"], "close")
            ctx.exception.close()

    def test_health_endpoint_is_paper_only(self):
        with self._server() as server:
            with urlopen(f"http://127.0.0.1:{server.address[1]}/healthz", timeout=2) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(
                    response.headers["Server"], "EliteTraderOperator/1"
                )
                self.assertIsNone(response.headers.get("Access-Control-Allow-Origin"))
                self.assertEqual(response.headers["X-Frame-Options"], "DENY")
                self.assertEqual(
                    response.headers["Content-Security-Policy"],
                    "default-src 'none'; frame-ancestors 'none'",
                )
                self.assertEqual(
                    response.headers["Cross-Origin-Resource-Policy"], "same-origin"
                )
                self.assertEqual(response.headers["Connection"], "close")
                body = json.loads(response.read())
        self.assertEqual(body, {"status": "ok", "paper_only": True})

    def test_dashboard_endpoint_serializes_provider_snapshot(self):
        from tests_v10_operator_api import OperatorDashboardBuilderTestsFixture
        fixture = OperatorDashboardBuilderTestsFixture()
        try:
            with self._server(lambda: fixture.builder.build(generated_at_ms=1800000000200)) as server:
                with urlopen(f"http://127.0.0.1:{server.address[1]}/dashboard", timeout=2) as response:
                    body = json.loads(response.read())
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(body["api_schema_version"], "operator-dashboard-api-v1")
        finally:
            fixture.close()

    def test_dashboard_endpoint_preserves_integrity_failure_state(self):
        from tests_v10_operator_api import OperatorDashboardBuilderTestsFixture
        fixture = OperatorDashboardBuilderTestsFixture()
        try:
            def broken_integrity():
                raise RuntimeError("ledger unavailable")
            fixture.ledger.verify_integrity = broken_integrity
            snapshot = fixture.builder.build(
                pipeline_result=fixture.pipeline_result,
                generated_at_ms=1800000000201,
            )
            with self._server(lambda: snapshot) as server:
                with urlopen(
                    f"http://127.0.0.1:{server.address[1]}/dashboard", timeout=2
                ) as response:
                    self.assertEqual(response.status, 200)
                    body = json.loads(response.read())
            self.assertFalse(body["health"]["ledger_integrity"])
            self.assertFalse(body["health"]["accounting_complete"])
            self.assertFalse(body["health"]["paper_execution_enabled"])
            self.assertIsNone(body["account"]["equity"])
        finally:
            fixture.close()

    def test_dashboard_endpoint_preserves_journal_integrity_failure(self):
        from tests_v10_operator_api import OperatorDashboardBuilderTestsFixture
        fixture = OperatorDashboardBuilderTestsFixture()
        try:
            def broken_integrity():
                raise RuntimeError("journal unavailable")
            fixture.journal.verified_tail = broken_integrity
            snapshot = fixture.builder.build(
                pipeline_result=fixture.pipeline_result,
                generated_at_ms=1800000000202,
            )
            with self._server(lambda: snapshot) as server:
                with urlopen(
                    f"http://127.0.0.1:{server.address[1]}/dashboard", timeout=2
                ) as response:
                    body = json.loads(response.read())
            self.assertFalse(body["health"]["journal_integrity"])
            self.assertFalse(body["health"]["paper_execution_enabled"])
        finally:
            fixture.close()

    def test_dashboard_endpoint_preserves_missing_mark_state(self):
        from tests_v10_operator_api import OperatorDashboardBuilderTestsFixture
        fixture = OperatorDashboardBuilderTestsFixture()
        try:
            fixture.ledger.record_position_open(
                event_id="http-missing-mark-open",
                position_id="http-missing-mark-position",
                symbol="BTCUSDT",
                side="LONG",
                qty="0.1",
                entry_price="100",
                entry_fee="0",
                stop_price="98",
                occurred_at="2026-12-14T00:00:00+00:00",
            )
            snapshot = fixture.builder.build(
                pipeline_result=fixture.pipeline_result,
                generated_at_ms=1800000000203,
            )
            with self._server(lambda: snapshot) as server:
                with urlopen(
                    f"http://127.0.0.1:{server.address[1]}/dashboard", timeout=2
                ) as response:
                    body = json.loads(response.read())
            self.assertFalse(body["health"]["accounting_complete"])
            self.assertEqual(body["health"]["missing_mark_symbols"], ["BTCUSDT"])
            self.assertIsNone(body["account"]["equity"])
            self.assertFalse(body["health"]["paper_execution_enabled"])
        finally:
            fixture.close()

    def test_dashboard_endpoint_preserves_reconciliation_required_state(self):
        from tests_v10_operator_api import OperatorDashboardBuilderTestsFixture
        from elite_trader_v10.handoff import PaperCandidateExecutor
        from elite_trader_v10.journal import JournalAppend
        from elite_trader_v10.operator_dashboard import OperatorDashboardBuilder
        fixture = OperatorDashboardBuilderTestsFixture()
        try:
            fixture.journal.append(JournalAppend(
                "paper-request:http-orphan-event",
                "PAPER_EXECUTION_REQUEST",
                {"engine_event_id": "http-orphan-event"},
                1800000000204,
            ))
            executor = PaperCandidateExecutor(fixture.journal)
            builder = OperatorDashboardBuilder(
                fixture.ledger, fixture.journal, candidate_executor=executor
            )
            snapshot = builder.build(
                pipeline_result=fixture.pipeline_result,
                generated_at_ms=1800000000205,
            )
            with self._server(lambda: snapshot) as server:
                with urlopen(
                    f"http://127.0.0.1:{server.address[1]}/dashboard", timeout=2
                ) as response:
                    body = json.loads(response.read())
            self.assertTrue(body["health"]["reconciliation_required"])
            self.assertFalse(body["health"]["paper_execution_enabled"])
        finally:
            fixture.close()

    def test_write_methods_are_rejected(self):
        with self._server() as server:
            url = f"http://127.0.0.1:{server.address[1]}/dashboard"
            for method in ("POST", "PUT", "DELETE"):
                request = Request(url, method=method, data=b"{}")
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(request, timeout=2)
                self.assertEqual(ctx.exception.code, 405)
                self.assertEqual(
                    json.loads(ctx.exception.read()), {"error": "read_only"}
                )
                self.assertEqual(ctx.exception.headers["Connection"], "close")
                ctx.exception.close()

    def test_provider_failure_fails_closed(self):
        with self._server(lambda: (_ for _ in ()).throw(RuntimeError("boom"))) as server:
            with self.assertRaises(HTTPError) as ctx:
                urlopen(f"http://127.0.0.1:{server.address[1]}/dashboard", timeout=2)
        self.assertEqual(ctx.exception.code, 503)
        self.assertEqual(json.loads(ctx.exception.read()), {"error": "dashboard_unavailable"})
        ctx.exception.close()

    def test_provider_failure_does_not_disclose_exception_details(self):
        with self._server(lambda: (_ for _ in ()).throw(RuntimeError("secret-internal-detail"))) as server:
            with self.assertRaises(HTTPError) as ctx:
                urlopen(f"http://127.0.0.1:{server.address[1]}/dashboard", timeout=2)
        self.assertNotIn(b"secret-internal-detail", ctx.exception.read())
        ctx.exception.close()


if __name__ == "__main__":
    unittest.main()
