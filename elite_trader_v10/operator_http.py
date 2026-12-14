"""Read-only local HTTP boundary for the operator dashboard.

This module exposes only GET endpoints backed by a caller-supplied snapshot
provider. It never accepts credentials, order commands, or write requests.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import RLock, Thread
from typing import Callable, Optional
from urllib.parse import urlsplit

from .operator_api import snapshot_to_json
from .operator_dashboard import OperatorDashboardSnapshot

DashboardProvider = Callable[[], OperatorDashboardSnapshot]


class OperatorHttpServerError(ValueError):
    pass


class _Handler(BaseHTTPRequestHandler):
    server_version = "EliteTraderOperator/1"
    protocol_version = "HTTP/1.1"

    def version_string(self) -> str:
        return self.server_version

    def _send_json(self, status: int, payload: str) -> None:
        body = payload.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        # Close every response so an unread rejected request body can never be
        # interpreted as another request on this HTTP/1.1 connection.
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    def _trusted_local_request(self) -> bool:
        # Host validation blocks DNS-rebinding pages from treating a loopback
        # service as their own origin. Origin and Fetch Metadata provide a
        # second browser boundary; native local clients may omit Origin.
        raw_host = self.headers.get("Host", "")
        try:
            host = urlsplit("//" + raw_host)
            expected_port = self.server.server_address[1]
            if (
                host.hostname not in {"127.0.0.1", "localhost"}
                or host.port != expected_port
                or host.username is not None
                or host.password is not None
                or host.path
                or host.query
                or host.fragment
            ):
                return False
            origin = self.headers.get("Origin")
            if origin is not None:
                parsed_origin = urlsplit(origin)
                if (
                    parsed_origin.scheme != "http"
                    or parsed_origin.hostname not in {"127.0.0.1", "localhost"}
                    or parsed_origin.port != expected_port
                    or parsed_origin.username is not None
                    or parsed_origin.password is not None
                    or parsed_origin.path
                    or parsed_origin.query
                    or parsed_origin.fragment
                ):
                    return False
            if self.headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
                return False
            return True
        except ValueError:
            return False

    def _reject_untrusted_request(self) -> bool:
        if self._trusted_local_request():
            return False
        self._send_json(403, json.dumps({"error": "forbidden"}, separators=(",", ":")))
        return True

    def do_GET(self) -> None:  # noqa: N802
        if self._reject_untrusted_request():
            return
        path = urlsplit(self.path).path
        if path == "/healthz":
            self._send_json(200, json.dumps({"status": "ok", "paper_only": True}, separators=(",", ":")))
            return
        if path == "/dashboard":
            try:
                snapshot = self.server.dashboard_provider()  # type: ignore[attr-defined]
                if not isinstance(snapshot, OperatorDashboardSnapshot):
                    raise TypeError("dashboard provider returned an invalid snapshot")
                self._send_json(200, snapshot_to_json(snapshot))
            except Exception:
                self._send_json(503, json.dumps({"error": "dashboard_unavailable"}, separators=(",", ":")))
            return
        self._send_json(404, json.dumps({"error": "not_found"}, separators=(",", ":")))

    def do_POST(self) -> None:  # noqa: N802
        if self._reject_untrusted_request():
            return
        self._send_json(405, json.dumps({"error": "read_only"}, separators=(",", ":")))

    def do_PUT(self) -> None:  # noqa: N802
        if self._reject_untrusted_request():
            return
        self._send_json(405, json.dumps({"error": "read_only"}, separators=(",", ":")))

    def do_DELETE(self) -> None:  # noqa: N802
        if self._reject_untrusted_request():
            return
        self._send_json(405, json.dumps({"error": "read_only"}, separators=(",", ":")))

    def log_message(self, format: str, *args: object) -> None:
        return


class OperatorHttpServer:
    """Threaded, read-only loopback server for desktop/mobile operator clients."""

    def __init__(
        self,
        dashboard_provider: DashboardProvider,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        if not callable(dashboard_provider):
            raise TypeError("dashboard_provider must be callable")
        if host not in {"127.0.0.1", "localhost"}:
            raise OperatorHttpServerError(
                "operator HTTP server supports IPv4 loopback only"
            )
        if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
            raise ValueError("port must be an integer in range 0..65535")
        self._lock = RLock()
        self._server = ThreadingHTTPServer((host, port), _Handler)
        self._server.dashboard_provider = dashboard_provider
        self._thread: Optional[Thread] = None
        self._started = False
        self._closed = False

    @property
    def address(self) -> tuple[str, int]:
        return self._server.server_address

    def start(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("operator HTTP server is closed")
            if self._started:
                return
            thread = Thread(target=self._server.serve_forever, name="elite-trader-operator-http", daemon=True)
            self._thread = thread
            self._started = True
            thread.start()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            thread = self._thread
            if self._started:
                self._server.shutdown()
            self._server.server_close()
            self._thread = None
            if thread is not None:
                thread.join(timeout=2.0)

    def __enter__(self) -> "OperatorHttpServer":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
