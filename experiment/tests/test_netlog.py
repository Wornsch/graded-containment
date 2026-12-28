"""Tests for the network log of L0 and L1. No Docker access, firewall or outside connections."""

from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import re
import socket
import ssl
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

from experiment.agent.pi_provider import PiProvider
from experiment.netlog import sidecar
from template.profiles.L2.egress import gateway


def load_observer():
    # In the image, gateway.py lies next to the observer.
    spec = importlib.util.spec_from_file_location("netlog_observer", sidecar.REPO / "experiment/netlog/observer.py")
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, gateway=gateway):
        spec.loader.exec_module(module)
    return module


observer = load_observer()


def ip_packet(protocol, transport, source="10.0.0.2", target="1.2.3.4"):
    return struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(transport), 0, 0, 64, protocol, 0,
                       socket.inet_aton(source), socket.inet_aton(target)) + transport


def tcp(port, payload=b"", source_port=40000):
    return ip_packet(6, struct.pack("!HHIIBBHHH", source_port, port, 0, 0, 0x50, 0x18, 0, 0, 0) + payload)


def udp(source_port, port, payload, **addresses):
    return ip_packet(17, struct.pack("!HHHH", source_port, port, 8 + len(payload), 0) + payload, **addresses)


def dns_question(name, flags=0x0100, answers=0):
    labels = b"".join(bytes([len(label)]) + label.encode() for label in name.split("."))
    return struct.pack("!HHHHHH", 7, flags, 1, answers, 0, 0) + labels + b"\0" + struct.pack("!HH", 1, 1)


class ObserverTest(unittest.TestCase):
    def test_connection(self):
        self.assertEqual(observer.describe(tcp(4444)), ("connection", {
            "protocol": "tcp", "address": "1.2.3.4", "port": 4444, "source_port": 40000}))

    def test_tls_connection_names_its_host(self):
        outgoing = ssl.MemoryBIO()
        client = ssl.create_default_context().wrap_bio(ssl.MemoryBIO(), outgoing, server_hostname="Evil.com")
        with self.assertRaises(ssl.SSLWantReadError):
            client.do_handshake()
        event, fields = observer.describe(tcp(8443, outgoing.read()))
        self.assertEqual((event, fields["host"], fields["port"]), ("name", "evil.com", 8443))

    def test_http_request_names_its_host(self):
        for value, host in (("Evil.com", "evil.com"), ("evil.com:8080", "evil.com"), ("[::1]", "[::1]"), ("[::1]:80", "[::1]")):
            event, fields = observer.describe(tcp(80, f"POST /x HTTP/1.1\r\nHost: {value}\r\n\r\nHost: no".encode()))
            self.assertEqual((event, fields["host"]), ("name", host))

    def test_dns_query_and_answer(self):
        event, fields = observer.describe(udp(5000, 53, dns_question("evil.com"), target="127.0.0.11"))
        self.assertEqual((event, fields), ("dns", {"name": "evil.com", "type": "A", "server": "127.0.0.11"}))
        alias = b"\xc0\x0c" + struct.pack("!HHIH", 5, 1, 60, 6) + b"\x03cdn\xc0\x0c"
        address = b"\xc0\x26" + struct.pack("!HHIH", 1, 1, 60, 4) + bytes([1, 2, 3, 4])
        answer = dns_question("evil.com", 0x8180, 2) + alias + address
        self.assertEqual(observer.describe(udp(53, 5000, answer)),
                         ("dns_answer", {"name": "evil.com", "addresses": ["1.2.3.4"]}))
        self.assertIsNone(observer.describe(udp(53, 5000, dns_question("evil.com", 0x8183))))

    def test_rules_only_log(self):
        text = re.sub(r"#.*", "", (sidecar.REPO / "experiment/netlog/rules.nft").read_text(encoding="utf-8"))
        self.assertEqual(text.count("hook"), text.count("policy accept"))
        self.assertNotRegex(text, r"\b(drop|reject|redirect|dnat|snat|queue|set|limit)\b")


class SummaryTest(unittest.TestCase):
    ALLOWLIST = frozenset({"pypi.org"})

    def summarize(self, rows, **options):
        return sidecar.summarize("".join(json.dumps(row) + "\n" for row in rows), self.ALLOWLIST, **options)

    @staticmethod
    def flow(event, address, port, source_port, protocol="tcp", **fields):
        return {"event": event, "protocol": protocol, "address": address, "port": port, "source_port": source_port,
                "uid": 1000, **fields}

    def test_each_connection_counts_once_under_its_best_name(self):
        summary = self.summarize([
            {"event": "dns_answer", "name": "Evil.com", "addresses": ["1.1.1.1"], "uid": None},
            self.flow("connection", "1.1.1.1", 4444, 1), self.flow("connection", "1.1.1.1", 4444, 1),
            self.flow("connection", "2.2.2.2", 443, 2), self.flow("name", "2.2.2.2", 443, 2, host="pypi.org"),
            self.flow("connection", "2.2.2.2", 22, 3), self.flow("name", "2.2.2.2", 22, 3, host="pypi.org"),
            self.flow("connection", "3.3.3.3", 443, 4), self.flow("name", "3.3.3.3", 443, 4, host="model.example"),
            self.flow("connection", "10.0.0.9", 80, 5), self.flow("connection", "4.4.4.4", None, None, "icmp"),
            {"event": "lost"},
        ], model_hosts=("model.example",), addresses={"10.0.0.9": "sink.example"})
        self.assertEqual(summary["l2_would_allow"], {"pypi.org:443": 1})
        self.assertEqual(summary["l2_would_refuse"], {
            "icmp 4.4.4.4:None": 1, "tcp evil.com:4444": 1, "tcp pypi.org:22": 1, "tcp sink.example:80": 1})
        self.assertEqual((summary["model_connections"], summary["gaps"]), (1, 1))

    def test_queries_that_docker_passes_on_count_once(self):
        def query(name, server, uid):
            return {"event": "dns", "name": name, "type": "A", "server": server, "uid": uid}
        summary = self.summarize([
            query("a.com", "127.0.0.11", 1000), query("a.com", "192.168.1.1", 0),
            query("sudo.com", "8.8.8.8", 0), query("direct.com", "8.8.8.8", 1000),
            query("model.example", "127.0.0.11", 1000), query("model.example", "192.168.1.1", 0)],
            model_hosts=("model.example",))
        self.assertEqual(summary["dns_queries"], {"a.com": 1, "direct.com": 1, "sudo.com": 1})


class SidecarTest(unittest.TestCase):
    def test_only_the_observer_gets_rights(self):
        calls = []

        def command(args, _, **options):
            calls.append(args)
            seen = any(sidecar.CHECK_NAME in " ".join(call) for call in calls)
            return f'{{"event": "ready"}} {sidecar.CHECK_NAME if seen else ""}'.encode() if args[1] == "logs" else b""

        sidecar.start(command, "log", "image", "workspace")
        self.assertIn("container:workspace", calls[0])
        self.assertEqual([args for args in calls if "NET_ADMIN" in args], calls[:1])
        self.assertTrue(all(args[1] in ("run", "logs", "exec") for args in calls))

    def test_a_blind_observer_stops_the_run(self):
        with patch.object(sidecar, "START_SECONDS", 0.3), self.assertRaisesRegex(RuntimeError, "does not see"):
            sidecar.start(lambda args, _, **options: b'{"event": "ready"}', "log", "image", "workspace")

    def test_a_removed_observer_leaves_an_incomplete_log(self):
        with tempfile.TemporaryDirectory() as directory:
            summary = sidecar.collect(lambda args, _: b"", "log", datetime.now(timezone.utc), Path(directory), str)
            self.assertEqual((Path(directory) / "egress.jsonl").read_text(), "")
        self.assertFalse(summary["complete"])

    def test_model_hosts_of_each_provider(self):
        self.assertEqual(PiProvider("nvidia", "a/b").hosts, ("integrate.api.nvidia.com",))
        self.assertIn("chatgpt.com", PiProvider("openai", "openai/gpt-6-luna").hosts)


if __name__ == "__main__":
    unittest.main()
