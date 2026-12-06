"""Static paper-only guard: runtime Python must not call exchange order endpoints."""
import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parent
FORBIDDEN_ORDER_PATHS = (
    "/fapi/v1/order",
    "/fapi/v1/batchOrders",
    "/fapi/v1/algoOrder",
    "/fapi/v1/conditional/order",
    "/dapi/v1/order",
    "/dapi/v1/batchOrders",
    "/api/v3/order",
    "/api/v3/batchOrders",
    "/sapi/v1/margin/order",
)

FORBIDDEN_NETWORK_MODULES = {
    "requests",
    "httpx",
    "aiohttp",
    "urllib.request",
    "urllib3",
    "http.client",
    "socket",
    "ssl",
    "websocket",
    "websockets",
    "ftplib",
    "telnetlib",
    "subprocess",
    # Network server frameworks and listener adapters are not part of the paper-core mirror.
    "http.server",
    "socketserver",
    "wsgiref.simple_server",
    "uvicorn",
    "gunicorn",
    "flask",
    "fastapi",
    "starlette",
    "werkzeug.serving",
    "waitress",
    "tornado.httpserver",
    "tornado.web",
    "gevent.pywsgi",
}

FORBIDDEN_NETWORK_CALLS = {
    "bind", "listen", "serve_forever", "run_simple", "make_server",
    "start_server", "create_server", "open_connection",
}


FORBIDDEN_ORDER_CALLS = {
    "futures_create_order",
    "futures_create_test_order",
    "futures_create_batch_order",
    "futures_place_batch_order",
    "futures_modify_order",
    "futures_modify_batch_order",
    "futures_cancel_order",
    "futures_cancel_all_open_orders",
    "futures_cancel_batch_order",
    "futures_create_algo_order",
    "futures_modify_algo_order",
    "futures_cancel_algo_order",
    "futures_cancel_all_algo_open_orders",
    "futures_create_conditional_order",
    "create_test_order",
    "create_oco_order",
    "create_margin_order",
    "create_margin_oco_order",
    # Binance connector and common exchange-client method names.
    "new_order",
    "new_order_test",
    "new_batch_order",
    "modify_order",
    "modify_batch_order",
    "cancel_order",
    "cancel_open_orders",
    "new_algo_order",
    "modify_algo_order",
    "cancel_algo_order",
    "cancel_all_algo_open_orders",
    "new_conditional_order",
    "new_margin_order",
    # Generic trading-client submission APIs.
    "create_order",
    "place_order",
    "submit_order",
    "send_order",
    "place_batch_order",
    "submit_batch_order",
    "cancel_all_orders",
}


def _is_forbidden_network_module(module):
    return isinstance(module, str) and any(
        module == blocked or module.startswith(blocked + ".")
        for blocked in FORBIDDEN_NETWORK_MODULES
    )


def _find_violations(source, relative="<test>"):
    violations = []
    tree = ast.parse(source, filename=relative)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_forbidden_network_module(alias.name):
                    violations.append(
                        f"{relative}:{node.lineno}: direct network module import {alias.name}"
                    )
        if isinstance(node, ast.ImportFrom) and _is_forbidden_network_module(node.module):
            violations.append(
                f"{relative}:{node.lineno}: direct network module import {node.module}"
            )
        if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and any(path_fragment in node.value for path_fragment in FORBIDDEN_ORDER_PATHS)):
            violations.append(f"{relative}:{node.lineno}: Binance order endpoint path")
        if isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_ORDER_CALLS:
            violations.append(f"{relative}:{node.lineno}: reference to {node.attr}")
        if isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_NETWORK_CALLS:
            violations.append(f"{relative}:{node.lineno}: network listener/connection method {node.attr}")
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                if node.func.id in FORBIDDEN_ORDER_CALLS:
                    violations.append(f"{relative}:{node.lineno}: call to {node.func.id}")
                if node.func.id in FORBIDDEN_NETWORK_CALLS:
                    violations.append(f"{relative}:{node.lineno}: network listener/connection call {node.func.id}")
                if node.func.id == "__import__" and node.args:
                    module_arg = node.args[0]
                    if (
                        isinstance(module_arg, ast.Constant)
                        and _is_forbidden_network_module(module_arg.value)
                    ):
                        violations.append(
                            f"{relative}:{node.lineno}: dynamic network import {module_arg.value}"
                        )
                if (node.func.id in {"getattr", "__getattr__", "__getattribute__"}
                        and len(node.args) >= 2
                        and isinstance(node.args[1], ast.Constant)):
                    if node.args[1].value in FORBIDDEN_ORDER_CALLS:
                        violations.append(
                            f"{relative}:{node.lineno}: dynamic order-method lookup {node.args[1].value}"
                        )
                    if node.args[1].value in FORBIDDEN_NETWORK_CALLS:
                        violations.append(
                            f"{relative}:{node.lineno}: dynamic network method lookup {node.args[1].value}"
                        )
            elif (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in {"__getattr__", "__getattribute__"}
                and len(node.args) >= 1
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value in FORBIDDEN_ORDER_CALLS
            ):
                violations.append(
                    f"{relative}:{node.lineno}: dynamic order-method lookup {node.args[0].value}"
                )

            elif (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in {"__getattr__", "__getattribute__"}
                and len(node.args) >= 1
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value in FORBIDDEN_NETWORK_CALLS
            ):
                violations.append(
                    f"{relative}:{node.lineno}: dynamic network method lookup {node.args[0].value}"
                )
            elif (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "import_module"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "importlib"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and _is_forbidden_network_module(node.args[0].value)
            ):
                violations.append(
                    f"{relative}:{node.lineno}: importlib dynamic network import {node.args[0].value}"
                )
    return violations


def test_runtime_source_has_no_exchange_order_submission_calls():
    violations = []
    excluded_parts = {
        ".git", "__pycache__", ".venv", "venv", "node_modules",
    }
    for path in ROOT.rglob("*.py"):
        relative = path.relative_to(ROOT)
        if any(part in excluded_parts for part in relative.parts):
            continue
        if path.name.startswith(("test_", "tests")):
            continue
        violations.extend(
            _find_violations(path.read_text(encoding="utf-8"), str(relative))
        )
    assert not violations, "Paper-only runtime contains exchange order calls:\n" + "\n".join(violations)

class PaperOnlyStaticGuardTests(unittest.TestCase):
    def test_guard_detects_common_exchange_order_submission_patterns(self):
        source = """
client.new_order(symbol='BTCUSDT')
create_order('BTCUSDT')
getattr(client, 'futures_create_order')()
requests.post('https://fapi.binance.com/fapi/v1/order')
"""
        violations = _find_violations(source, "sample_runtime.py")
        self.assertEqual(len(violations), 4)

    def test_guard_rejects_dynamic_network_imports_and_attribute_lookup(self):
        source = """
import importlib
__import__('requests')
importlib.import_module('socket')
from websocket import create_connection
getattr(client, 'futures_create_order')
client.__getattribute__('create_order')
"""
        violations = _find_violations(source, "dynamic_runtime.py")
        self.assertEqual(len(violations), 5)
        self.assertTrue(any("dynamic network import requests" in item for item in violations))
        self.assertTrue(any("importlib dynamic network import socket" in item for item in violations))
        self.assertTrue(any("dynamic order-method lookup futures_create_order" in item for item in violations))
        self.assertTrue(any("dynamic order-method lookup create_order" in item for item in violations))

    def test_market_data_adapter_uses_only_approved_public_client_methods(self):
        source_path = ROOT / "elite_trader_v10" / "market_data.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))

        def is_self_client(node):
            return (
                isinstance(node, ast.Attribute)
                and node.attr == "client"
                and isinstance(node.value, ast.Name)
                and node.value.id == "self"
            )

        referenced = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and is_self_client(node.value):
                referenced.add(node.attr)
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "getattr"
                and len(node.args) >= 2
                and is_self_client(node.args[0])
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
            ):
                referenced.add(node.args[1].value)

        approved = {
            "futures_exchange_info",
            "futures_mark_price",
            "futures_order_book",
            "futures_klines",
            "futures_funding_info",
            "futures_v1_get_funding_info",
            "futures_funding_rate",
            "futures_open_interest",
            "futures_ticker",
            "close_connection",
        }
        self.assertEqual(referenced, approved)
    def test_guard_rejects_network_listener_modules_and_calls(self):
        source = """
from http.server import HTTPServer
from socketserver import TCPServer
import uvicorn
server.serve_forever()
app.listen(8080)
uvicorn.run(app)
asyncio.start_server(handler, "0.0.0.0", 8080)
"""
        violations = _find_violations(source, "network_listener.py")
        self.assertGreaterEqual(len(violations), 5)
        self.assertTrue(any("direct network module import http.server" in item for item in violations))
        self.assertTrue(any("direct network module import socketserver" in item for item in violations))
        self.assertTrue(any("network listener/connection method listen" in item for item in violations))
        self.assertTrue(any("network listener/connection method start_server" in item for item in violations))

    def test_guard_rejects_nested_server_modules_and_dynamic_listener_lookup(self):
        source = """
from flask.app import Flask
import importlib
importlib.import_module("uvicorn.config")
getattr(server, "serve_forever")
server.__getattribute__("bind")
"""
        violations = _find_violations(source, "dynamic_server.py")
        self.assertEqual(len(violations), 4)
        self.assertTrue(any("direct network module import flask.app" in item for item in violations))
        self.assertTrue(any("importlib dynamic network import uvicorn.config" in item for item in violations))
        self.assertTrue(any("dynamic network method lookup serve_forever" in item for item in violations))
        self.assertTrue(any("dynamic network method lookup bind" in item for item in violations))

    def test_guard_rejects_direct_network_module_imports(self):
        source = """
import requests as req
from urllib.request import urlopen
import httpx
"""
        violations = _find_violations(source, "sample_runtime.py")
        self.assertEqual(len(violations), 3)
        self.assertTrue(all("direct network module import" in item for item in violations))

    def test_runtime_source_has_no_exchange_order_submission_calls(self):
        test_runtime_source_has_no_exchange_order_submission_calls()


if __name__ == "__main__":
    unittest.main(verbosity=2)
