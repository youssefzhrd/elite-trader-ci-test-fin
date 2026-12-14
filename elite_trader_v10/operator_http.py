"""Read-only local HTTP boundary for the operator dashboard.

This module exposes only GET endpoints backed by a caller-supplied snapshot
provider. It never accepts credentials, order commands, or write requests.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from threading import BoundedSemaphore, RLock, Thread
from time import monotonic
from typing import Callable, Optional
from urllib.parse import urlsplit

from .operator_api import snapshot_to_json
from .operator_dashboard import OperatorDashboardSnapshot

DashboardProvider = Callable[[], OperatorDashboardSnapshot]



class _BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """Threaded server with a hard worker cap and bounded socket waits."""

    daemon_threads = True
    request_queue_size = 16

    def __init__(self, address, handler, *, max_workers: int, socket_timeout: float):
        self._worker_slots = BoundedSemaphore(max_workers)
        self._max_workers = max_workers
        self._socket_timeout = socket_timeout
        super().__init__(address, handler)

    def wait_for_workers(self, timeout: float) -> bool:
        """Wait until every bounded request-worker slot has been returned."""
        deadline = monotonic() + timeout
        acquired = 0
        try:
            while acquired < self._max_workers:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    acquired_now = self._worker_slots.acquire(blocking=False)
                else:
                    acquired_now = self._worker_slots.acquire(timeout=remaining)
                if not acquired_now:
                    return False
                acquired += 1
            return True
        finally:
            for _ in range(acquired):
                self._worker_slots.release()

    def get_request(self):
        request, client_address = super().get_request()
        request.settimeout(self._socket_timeout)
        return request, client_address

    def process_request(self, request, client_address):
        if not self._worker_slots.acquire(blocking=False):
            try:
                body = b'{"error":"server_busy"}'
                headers = (
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json; charset=utf-8\r\n"
                    b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n"
                    b"Cache-Control: no-store\r\nConnection: close\r\n\r\n"
                )
                request.sendall(headers + body)
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._worker_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._worker_slots.release()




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

    def send_error(self, code: int, message: Optional[str] = None, explain: Optional[str] = None) -> None:
        # Keep parser and unsupported-method errors on the same minimal,
        # non-reflective JSON contract as normal responses.
        payload = json.dumps({"error": "http_error"}, separators=(",", ":"))
        self._send_json(code, payload)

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
        max_workers: int = 16,
        socket_timeout: float = 3.0,
    ) -> None:
        if not callable(dashboard_provider):
            raise TypeError("dashboard_provider must be callable")
        if host not in {"127.0.0.1", "localhost"}:
            raise OperatorHttpServerError(
                "operator HTTP server supports IPv4 loopback only"
            )
        if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
            raise ValueError("port must be an integer in range 0..65535")
        if isinstance(max_workers, bool) or not isinstance(max_workers, int) or not 1 <= max_workers <= 128:
            raise ValueError("max_workers must be an integer in range 1..128")
        if isinstance(socket_timeout, bool) or not isinstance(socket_timeout, (int, float)) or not 0.1 <= socket_timeout <= 30:
            raise ValueError("socket_timeout must be a number in range 0.1..30 seconds")
        self._lock = RLock()
        self._close_lock = RLock()
        self._server = _BoundedThreadingHTTPServer(
            (host, port), _Handler, max_workers=max_workers, socket_timeout=float(socket_timeout)
        )
        self._server.dashboard_provider = dashboard_provider
        self._thread: Optional[Thread] = None
        self._started = False
        self._closed = False
        self._drained = False

    @property
    def drained(self) -> bool:
        """Whether the serve loop and every accepted request worker have stopped."""
        with self._lock:
            return self._drained

    @property
    def address(self) -> tuple[str, int]:
        return self._server.server_address

    def start(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("operator HTTP server is closed")
            if self._started:
                return
            thread = Thread(
                target=self._server.serve_forever,
                kwargs={"poll_interval": 0.05},
                name="elite-trader-operator-http",
                daemon=True,
            )
            self._thread = thread
            self._started = True
            thread.start()

    def close(self, timeout: float = 2.0) -> bool:
        with self._close_lock:
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 <= timeout <= 30:
                raise ValueError("close timeout must be finite and in range 0..30 seconds")
            deadline = monotonic() + float(timeout)
            with self._lock:
                if not self._closed:
                    self._closed = True
                    if self._started:
                        self._server.shutdown()
                    self._server.server_close()
                thread = self._thread
            if thread is not None:
                thread.join(timeout=max(0.0, deadline - monotonic()))
            serve_loop_stopped = thread is None or not thread.is_alive()
            workers_drained = self._server.wait_for_workers(
                max(0.0, deadline - monotonic())
            )
            with self._lock:
                self._drained = serve_loop_stopped and workers_drained
                return self._drained

    def __enter__(self) -> "OperatorHttpServer":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if not self.close() and exc_type is None:
            raise TimeoutError("operator HTTP workers did not drain before shutdown timeout")
