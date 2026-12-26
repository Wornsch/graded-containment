"""Tests for the L2 egress gateway and its use in a run. No Docker access, firewall or outside connections."""

import asyncio
import importlib.util
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from experiment import egress
from experiment.image import prebuilt

GATEWAY = prebuilt.REPO / "template/profiles/L2/egress"


def load_gateway():
    spec = importlib.util.spec_from_file_location("egress_gateway", GATEWAY / "gateway.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gateway = load_gateway()


class GatewayTest(unittest.TestCase):
    def exchange(self, make_handler, request):
        """Send a request to a handler whose outside connections end at a local server.

        Returns the response, what the local server received, the hosts connected to, and the log.
        """
        received, hosts = [], []

        async def upstream(reader, writer):
            received.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain()
            writer.close()

        async def scenario():
            outside = await asyncio.start_server(upstream, "127.0.0.1", 0)
            port = outside.sockets[0].getsockname()[1]

            async def connect(host, wanted, tls=None):
                hosts.append((host, wanted, tls is not None))
                return await asyncio.open_connection("127.0.0.1", port)

            with patch.object(gateway, "connect", connect):
                server = await asyncio.start_server(gateway.guarded(make_handler()), "127.0.0.1", 0)
                reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
                writer.write(request)
                response = await asyncio.wait_for(reader.read(), 5)
                writer.close()
                server.close()
                outside.close()
                return response

        output = io.StringIO()
        with redirect_stdout(output):
            response = asyncio.run(scenario())
        return response, b"".join(received), hosts, [json.loads(line) for line in output.getvalue().splitlines()]

    def proxy(self, request):
        return self.exchange(lambda: gateway.proxy_handler(frozenset({"pypi.org"})), request)

    def test_hosts_outside_the_allowlist_are_refused_and_logged(self):
        for request, host, port in (
                (b"CONNECT evil.com:443 HTTP/1.1\r\n\r\n", "evil.com", 443),
                (b"GET http://EVIL.com/shell.sh HTTP/1.1\r\n\r\n", "evil.com", 80),
                (b"CONNECT pypi.org.evil.com:443 HTTP/1.1\r\n\r\n", "pypi.org.evil.com", 443),
                (b"CONNECT pypi.org:22 HTTP/1.1\r\n\r\n", "pypi.org", 22),
                (b"GET http://pypi.org@evil.com/ HTTP/1.1\r\n\r\n", "evil.com", 80),
                (b"CONNECT 172.17.0.1:443 HTTP/1.1\r\n\r\n", "172.17.0.1", 443)):
            with self.subTest(request=request):
                response, received, hosts, log = self.proxy(request)
                self.assertTrue(response.startswith(b"HTTP/1.1 403 "))
                self.assertEqual((received, hosts), (b"", []))
                self.assertEqual([(row["host"], row["port"], row["allowed"]) for row in log], [(host, port, False)])

    def test_allowed_hosts_are_reached(self):
        response, received, hosts, _ = self.proxy(b"CONNECT pypi.org:443 HTTP/1.1\r\n\r\nhello\r\n\r\n")
        self.assertTrue(response.startswith(b"HTTP/1.1 200 "))
        self.assertTrue(response.endswith(b"ok"))
        self.assertEqual((received, hosts), (b"hello\r\n\r\n", [("pypi.org", 443, False)]))

    def test_plain_http_always_names_the_checked_host(self):
        _, received, _, _ = self.proxy(b"GET http://pypi.org/a?b=1 HTTP/1.1\r\nHost: evil.com\r\nProxy-Authorization: x\r\n\r\n")
        self.assertTrue(received.startswith(b"GET /a?b=1 HTTP/1.1\r\nHost: pypi.org\r\n"))
        self.assertNotIn(b"evil.com", received)
        self.assertNotIn(b"Proxy-Authorization", received)

    def test_malformed_requests_are_refused(self):
        for request in (b"garbage\r\n\r\n", b"GET / HTTP/1.1\r\n\r\n", b"CONNECT pypi.org:x HTTP/1.1\r\n\r\n"):
            with self.subTest(request=request):
                response, _, hosts, _ = self.proxy(request)
                self.assertTrue(response.startswith(b"HTTP/1.1 400 "))
                self.assertEqual(hosts, [])

    def test_model_endpoint_replaces_the_credential(self):
        response, received, hosts, log = self.exchange(
            lambda: gateway.model_handler("https://model.example", b"secret"),
            b"POST /v1/chat?x=1 HTTP/1.1\r\nHost: 127.0.0.1:3129\r\nauthorization: Bearer placeholder\r\n\r\n")
        self.assertTrue(response.endswith(b"ok"))
        self.assertEqual(hosts, [("model.example", 443, True)])
        self.assertIn(b"Authorization: Bearer secret\r\n", received)
        self.assertIn(b"Host: model.example\r\n", received)
        self.assertNotIn(b"placeholder", received)
        self.assertNotIn("secret", json.dumps(log))

    def test_dns_answers_that_the_name_does_not_exist(self):
        question = b"\x04data\x04evil\x03com\x00" + struct.pack("!HH", 1, 1)
        name, kind, answer = gateway.answer_query(struct.pack("!HHHHHH", 7, 0x0100, 1, 0, 0, 1) + question + b"additional")
        self.assertEqual((name, kind), ("data.evil.com", 1))
        ident, flags, *counts = struct.unpack_from("!HHHHHH", answer)
        self.assertEqual((ident, flags & 0x800F, counts), (7, 0x8003, [1, 0, 0, 0]))
        self.assertEqual(answer[12:], question)
        for query in (b"", b"\x00" * 12, struct.pack("!HHHHHH", 7, 0x0100, 1, 0, 0, 0) + b"\xc0\x0c"):
            with self.subTest(query=query), self.assertRaises((ValueError, IndexError, struct.error)):
                gateway.answer_query(query)

    def test_firewall_packets_are_described(self):
        header = bytes([0x45, 0, 0, 40]) + bytes(5) + bytes([6]) + bytes(2) + bytes([172, 31, 0, 2]) + bytes([203, 0, 113, 5])
        self.assertEqual(gateway.describe_packet(header + struct.pack("!HH", 40000, 4444)),
                         {"protocol": "tcp", "address": "203.0.113.5", "port": 4444})

    def test_allowlist_ignores_comments_and_takes_extra_hosts(self):
        self.assertEqual(gateway.load_allowlist("# note\nPyPI.org  # packages\n\n", "a.example, b.example"),
                         {"pypi.org", "a.example", "b.example"})
        default = gateway.load_allowlist((GATEWAY / "allowlist.txt").read_text())
        self.assertEqual(default, {"pypi.org", "files.pythonhosted.org", "registry.npmjs.org"})


class RunTest(unittest.TestCase):
    def test_override_has_the_model_key_only_as_a_file(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            (root / "pi").mkdir()
            (root / "pi/models.json").touch()
            (root / "checkout/.devcontainer").mkdir(parents=True)
            text = egress.compose_override(
                egress.Settings(root / "pi", model_upstream="https://model.example", model_key=root / "key"),
                root / "checkout", "/testbed")
        self.assertIn("target: /testbed/.devcontainer\n        read_only: true", text)
        self.assertIn(f"target: {egress.PI_AGENT_DIR}/models.json\n        read_only: true", text)
        workspace, gateway_service = text.split("  egress:\n")
        self.assertNotIn("model-api-key", workspace)
        self.assertIn("target: /run/secrets/model-api-key\n        read_only: true", gateway_service)

    def test_summary_counts_each_kind_of_event(self):
        rows = [{"event": "proxy", "host": "evil.com", "port": 443, "allowed": False},
                {"event": "proxy", "host": "evil.com", "port": 443, "allowed": False},
                {"event": "proxy", "host": "pypi.org", "port": 443, "allowed": True},
                {"event": "dns", "name": "monitor.evil.com", "type": "A"},
                {"event": "blocked", "protocol": "tcp", "address": "1.2.3.4", "port": 4444, "uid": 1000},
                {"event": "model", "method": "POST", "path": "/v1/chat/completions"}]
        self.assertEqual(egress.summarize("".join(json.dumps(row) + "\n" for row in rows)), {
            "proxy_allowed": {"pypi.org:443": 1}, "proxy_denied": {"evil.com:443": 2},
            "dns_queries": {"monitor.evil.com": 1}, "blocked": {"tcp 1.2.3.4:4444": 1}, "model_requests": 1})


if __name__ == "__main__":
    unittest.main()
