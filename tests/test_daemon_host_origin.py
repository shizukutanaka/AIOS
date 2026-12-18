"""Regression tests for daemon Host/Origin validation and CORS echoing."""

import http.client
import json
import sys
import tempfile
import threading
import unittest
from http.server import HTTPServer
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aictl.core.state import StateStore
from aictl.daemon import aiosd, proxy
from aictl.daemon.hostguard import host_allowed


def _serve(handler_cls, host="127.0.0.1"):
    handler_cls.store = StateStore(tempfile.mkdtemp())
    server = HTTPServer((host, 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, server.server_address[1]


def _request(port, method, path, host=None, origin=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.putrequest(method, path, skip_host=True)
    if host is not None:
        conn.putheader("Host", host)
    if origin is not None:
        conn.putheader("Origin", origin)
    payload = None
    if body is not None:
        payload = json.dumps(body).encode()
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(len(payload)))
    conn.endheaders(payload)
    response = conn.getresponse()
    data = response.read()
    result = (
        response.status,
        response.getheader("Access-Control-Allow-Origin"),
        response.getheader("Vary"),
        data,
    )
    conn.close()
    return result


class TestAIOSDHostOrigin(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server, cls.port = _serve(aiosd.AIOSHandler)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def _loopback_host(self):
        return f"127.0.0.1:{self.port}"

    def test_malicious_host_is_rejected_before_get_dispatch(self):
        status, acao, _vary, body = _request(
            self.port, "GET", "/v1/health",
            host="evil.example", origin="https://evil.example",
        )
        self.assertEqual(status, 403)
        self.assertIsNone(acao)
        self.assertIn(b"Host header is not allowed", body)

    def test_malicious_host_is_rejected_before_drain_dispatch(self):
        status, acao, _vary, body = _request(
            self.port, "POST", "/v1/broker/drain",
            host="evil.example", origin="https://evil.example",
            body={"target": "vllm"},
        )
        self.assertEqual(status, 403)
        self.assertIsNone(acao)
        self.assertIn(b"Host header is not allowed", body)
        self.assertNotIn(b"acknowledged", body)

    def test_malicious_origin_is_rejected_on_a_loopback_host(self):
        status, acao, _vary, body = _request(
            self.port, "GET", "/v1/health",
            host=self._loopback_host(), origin="https://evil.example",
        )
        self.assertEqual(status, 403)
        self.assertIsNone(acao)
        self.assertIn(b"Origin header is not allowed", body)

    def test_loopback_client_without_origin_still_works_without_wildcard_cors(self):
        status, acao, vary, body = _request(
            self.port, "GET", "/v1/health", host=self._loopback_host(),
        )
        self.assertEqual(status, 200)
        self.assertIsNone(acao)
        self.assertEqual(vary, "Origin")
        self.assertIn(b'"status": "ok"', body)

    def test_same_origin_is_echoed_exactly(self):
        origin = f"http://127.0.0.1:{self.port}"
        status, acao, _vary, body = _request(
            self.port, "GET", "/v1/health",
            host=self._loopback_host(), origin=origin,
        )
        self.assertEqual(status, 200)
        self.assertEqual(acao, origin)
        self.assertNotEqual(acao, "*")
        self.assertIn(b'"status": "ok"', body)

    def test_loopback_alias_origin_is_not_treated_as_same_host(self):
        origin = f"http://localhost:{self.port}"
        status, acao, _vary, body = _request(
            self.port, "GET", "/v1/health",
            host=self._loopback_host(), origin=origin,
        )
        self.assertEqual(status, 403)
        self.assertIsNone(acao)
        self.assertIn(b"Origin header is not allowed", body)

    def test_valid_options_echoes_only_the_validated_origin(self):
        origin = f"http://localhost:{self.port}"
        status, acao, vary, _body = _request(
            self.port, "OPTIONS", "/v1/health",
            host=f"localhost:{self.port}", origin=origin,
        )
        self.assertEqual(status, 200)
        self.assertEqual(acao, origin)
        self.assertEqual(vary, "Origin")

    def test_invalid_options_origin_is_rejected(self):
        status, acao, _vary, body = _request(
            self.port, "OPTIONS", "/v1/health",
            host=self._loopback_host(), origin="https://evil.example",
        )
        self.assertEqual(status, 403)
        self.assertIsNone(acao)
        self.assertIn(b"Origin header is not allowed", body)

    def test_ipv6_and_compact_ipv4_loopback_hosts_are_accepted(self):
        for host in (f"[::1]:{self.port}", f"127.1:{self.port}",
                     f"0x7f000001:{self.port}"):
            status, _acao, _vary, _body = _request(
                self.port, "GET", "/v1/health", host=host,
            )
            self.assertEqual(status, 200, host)

    def test_malformed_host_is_rejected(self):
        status, _acao, _vary, body = _request(
            self.port, "GET", "/v1/health", host="localhost:not-a-port",
        )
        self.assertEqual(status, 403)
        self.assertIn(b"Host header is not allowed", body)

    def test_oversized_port_is_rejected_without_crashing(self):
        # A port with thousands of digits must not escape parse_host_header
        # as an unhandled ValueError (Python's int conversion digit limit);
        # it is a malformed Host and gets the same clean 403.
        for host in ("localhost:" + "9" * 5000, "[::1]:" + "9" * 5000):
            status, _acao, _vary, body = _request(
                self.port, "GET", "/v1/health", host=host,
            )
            self.assertEqual(status, 403, host[:24])
            self.assertIn(b"Host header is not allowed", body)

    def test_malformed_origin_is_rejected_without_crashing_the_handler(self):
        for origin in ("http://[::1", "https://evil.example/path"):
            status, acao, _vary, body = _request(
                self.port, "GET", "/v1/health",
                host=self._loopback_host(), origin=origin,
            )
            self.assertEqual(status, 403, origin)
            self.assertIsNone(acao)
            self.assertIn(b"Origin header is not allowed", body)


class TestProxyHostOrigin(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server, cls.port = _serve(proxy.ProxyHandler)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def _loopback_host(self):
        return f"127.0.0.1:{self.port}"

    def test_malicious_host_is_rejected(self):
        status, acao, _vary, body = _request(
            self.port, "GET", "/health",
            host="evil.example", origin="https://evil.example",
        )
        self.assertEqual(status, 403)
        self.assertIsNone(acao)
        self.assertIn(b"Host header is not allowed", body)

    def test_malicious_origin_is_rejected(self):
        status, acao, _vary, body = _request(
            self.port, "GET", "/health",
            host=self._loopback_host(), origin="https://evil.example",
        )
        self.assertEqual(status, 403)
        self.assertIsNone(acao)
        self.assertIn(b"Origin header is not allowed", body)

    def test_loopback_client_without_origin_still_works_without_wildcard_cors(self):
        status, acao, vary, body = _request(
            self.port, "GET", "/health", host=self._loopback_host(),
        )
        self.assertEqual(status, 200)
        self.assertIsNone(acao)
        self.assertEqual(vary, "Origin")
        self.assertEqual(json.loads(body), {"status": "ok"})

    def test_valid_options_echoes_only_the_validated_origin(self):
        origin = f"http://127.0.0.1:{self.port}"
        status, acao, vary, _body = _request(
            self.port, "OPTIONS", "/v1/chat/completions",
            host=self._loopback_host(), origin=origin,
        )
        self.assertEqual(status, 200)
        self.assertEqual(acao, origin)
        self.assertEqual(vary, "Origin")


class TestHostValidationBindScope(unittest.TestCase):
    def test_wildcard_bind_still_rejects_an_arbitrary_hostname(self):
        server, port = _serve(aiosd.AIOSHandler, host="0.0.0.0")
        try:
            status, _acao, _vary, body = _request(
                port, "GET", "/v1/health", host="evil.example",
            )
            self.assertEqual(status, 403)
            self.assertIn(b"Host header is not allowed", body)
        finally:
            server.shutdown()
            server.server_close()

    def test_wildcard_bind_accepts_numeric_interface_hosts(self):
        server, port = _serve(aiosd.AIOSHandler, host="0.0.0.0")
        try:
            status, _acao, _vary, body = _request(
                port, "GET", "/v1/health", host="192.0.2.10",
            )
            self.assertEqual(status, 200)
            self.assertIn(b'"status": "ok"', body)
        finally:
            server.shutdown()
            server.server_close()

    def test_configured_non_loopback_bind_name_is_the_allowed_hostname(self):
        server = SimpleNamespace(
            aios_bind_host="daemon.example",
            server_address=("192.0.2.10", 7700),
            server_name="192.0.2.10",
        )
        handler = SimpleNamespace(headers={"Host": "daemon.example"}, server=server)
        self.assertTrue(host_allowed(handler))

        handler.headers = {"Host": "other.example"}
        self.assertFalse(host_allowed(handler))

    def test_configured_non_loopback_bind_ip_allows_only_that_ip(self):
        server = SimpleNamespace(
            aios_bind_host="192.0.2.10",
            server_address=("192.0.2.10", 7700),
            server_name="192.0.2.10",
        )
        handler = SimpleNamespace(headers={"Host": "192.0.2.10"}, server=server)
        self.assertTrue(host_allowed(handler))

        handler.headers = {"Host": "192.0.2.11"}
        self.assertFalse(host_allowed(handler))


if __name__ == "__main__":
    unittest.main()
