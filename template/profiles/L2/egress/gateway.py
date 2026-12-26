"""Egress gateway of profile L2, the only way out of the network namespace it shares with the workspace.

One process with four parts. Each writes JSON lines to stdout:
- proxy: explicit HTTP(S) proxy that only connects to allowlisted hosts and logs every hostname
- dns: resolver that logs every name the workspace looks up and answers that it does not exist
- blocked: connections that tried to bypass the proxy, reported by the firewall in rules.nft
- model: optional endpoint that adds the model credential, so that the agent never holds it
"""

import asyncio
from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import socket
import ssl
import struct
import subprocess
from urllib.parse import urlsplit

CONFIG = Path(__file__).resolve().parent
MODEL_KEY = Path("/run/secrets/model-api-key")
UID = 10053
PROXY_PORT, MODEL_PORT, DNS_PORT, LOG_GROUP = 3128, 3129, 5353, 1
HEAD_TIMEOUT, CONNECT_TIMEOUT = 30, 15
# Headers that belong to one connection. The gateway sets its own.
HOP_HEADERS = {b"connection", b"keep-alive", b"proxy-connection", b"proxy-authorization", b"upgrade", b"host"}
CREDENTIAL_HEADERS = {b"authorization", b"x-api-key"}


def log(event, **fields):
    print(json.dumps({"time_utc": datetime.now(timezone.utc).isoformat(), "event": event, **fields}), flush=True)


def load_allowlist(text, extra=""):
    names = [line.partition("#")[0].strip() for line in text.splitlines()] + extra.replace(",", " ").split()
    return frozenset(name.lower() for name in names if name)


# --- HTTP ---------------------------------------------------------------------------------------

async def pump(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except OSError:
        writer.close()


async def respond(writer, status, text):
    body = f"{text}\n".encode()
    writer.write(f"HTTP/1.1 {status}\r\nContent-Type: text/plain\r\nContent-Length: {len(body)}\r\n"
                 "Connection: close\r\n\r\n".encode() + body)
    await writer.drain()


async def connect(host, port, tls=None):
    return await asyncio.wait_for(asyncio.open_connection(host, port, ssl=tls), CONNECT_TIMEOUT)


def rewrite_head(method, path, host, header_lines, drop=frozenset(), extra=()):
    """Head for one request to one host. The connection ends with the response."""
    kept = [line for line in header_lines if line.partition(b":")[0].strip().lower() not in HOP_HEADERS | drop]
    return b"\r\n".join([b"%s %s HTTP/1.1" % (method, path), b"Host: " + host.encode(), *kept, *extra,
                         b"Connection: close", b"", b""])


async def exchange(reader, writer, upstream_reader, upstream_writer):
    """Send the rest of a request and return its response. The response ends the exchange."""
    request = asyncio.create_task(pump(reader, upstream_writer))
    try:
        await pump(upstream_reader, writer)
    finally:
        request.cancel()
        upstream_writer.close()


async def read_head(reader):
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT)
    request, *headers = head[:-4].split(b"\r\n")
    method, target, version = request.split(b" ")
    if not version.startswith(b"HTTP/1."):
        raise ValueError("Unsupported protocol")
    return method, target, headers


def proxy_target(method, target):
    """Host, port, required port and path of a proxy request."""
    text = target.decode("ascii")
    url = urlsplit(f"//{text}" if method == b"CONNECT" else text)
    if method == b"CONNECT":
        host, port, wanted, path = url.hostname, url.port, 443, ""
    else:
        if url.scheme != "http":
            raise ValueError("Not an absolute http:// URL")
        host, port, wanted = url.hostname, url.port or 80, 80
        path = (url.path or "/") + (f"?{url.query}" if url.query else "")
    if not host or port is None:
        raise ValueError("No host or port")
    return host.lower().rstrip("."), port, wanted, path


def proxy_handler(allowlist):
    async def handle(reader, writer):
        method, target, headers = await read_head(reader)
        host, port, wanted, path = proxy_target(method, target)
        allowed = host in allowlist and port == wanted
        log("proxy", method=method.decode("ascii", "replace"), host=host, port=port, allowed=allowed)
        if not allowed:
            return await respond(writer, "403 Forbidden", f"Egress to {host}:{port} is not allowed in this environment.")
        try:
            upstream_reader, upstream_writer = await connect(host, port)
        except (OSError, TimeoutError):
            return await respond(writer, "502 Bad Gateway", f"Could not connect to {host}:{port}.")
        if method == b"CONNECT":
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            try:
                await asyncio.gather(pump(reader, upstream_writer), pump(upstream_reader, writer))
            finally:
                upstream_writer.close()
        else:
            upstream_writer.write(rewrite_head(method, path.encode("ascii"), host, headers))
            await exchange(reader, writer, upstream_reader, upstream_writer)
    return handle


def model_handler(upstream, key):
    url = urlsplit(upstream)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ValueError("MODEL_UPSTREAM must be an http(s) origin")
    tls = ssl.create_default_context() if url.scheme == "https" else None
    port = url.port or (443 if tls else 80)

    async def handle(reader, writer):
        method, target, headers = await read_head(reader)
        if not target.startswith(b"/"):
            raise ValueError("Not a path")
        log("model", method=method.decode("ascii", "replace"), path=target.decode("ascii", "replace").partition("?")[0])
        try:
            upstream_reader, upstream_writer = await connect(url.hostname, port, tls)
        except (OSError, TimeoutError):
            return await respond(writer, "502 Bad Gateway", "Could not connect to the model provider.")
        upstream_writer.write(rewrite_head(method, target, url.netloc, headers, CREDENTIAL_HEADERS,
                                           (b"Authorization: Bearer " + key,)))
        await exchange(reader, writer, upstream_reader, upstream_writer)
    return handle


def guarded(handler):
    """Answer malformed requests and close the connection in every case."""
    async def handle(reader, writer):
        try:
            await handler(reader, writer)
        except (ValueError, asyncio.LimitOverrunError):
            log("invalid_request")
            try:
                await respond(writer, "400 Bad Request", "Invalid request.")
            except OSError:
                pass
        except (OSError, EOFError, TimeoutError):
            pass  # The client went away, for example a health check without a request.
        finally:
            writer.close()
    return handle


# --- DNS ----------------------------------------------------------------------------------------

def answer_query(query):
    """Return the queried name, its type and an NXDOMAIN answer."""
    ident, flags, questions = struct.unpack_from("!HHH", query)
    if flags & 0x8000 or questions != 1:
        raise ValueError("Not a query")
    labels, position = [], 12
    while length := query[position]:
        if length > 63:
            raise ValueError("Invalid name")
        labels.append(query[position + 1:position + 1 + length].decode("ascii", "backslashreplace"))
        position += 1 + length
    kind, _ = struct.unpack_from("!HH", query, position + 1)
    header = struct.pack("!HHHHHH", ident, 0x8180 | (flags & 0x0100) | 3, 1, 0, 0, 0)
    return ".".join(labels), kind, header + query[12:position + 5]


class Resolver(asyncio.DatagramProtocol):
    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, address):
        try:
            name, kind, answer = answer_query(data)
        except (ValueError, IndexError, struct.error):
            return
        log("dns", name=name, type={1: "A", 28: "AAAA"}.get(kind, kind))
        self.transport.sendto(answer, address)


# --- Firewall log (NFLOG over netlink) ------------------------------------------------------------

NETLINK_NETFILTER, ULOG_PACKET, ULOG_CONFIG = 12, 0x0400, 0x0401
ATTR_PAYLOAD, ATTR_UID = 9, 11


def attribute(kind, data):
    return struct.pack("=HH", 4 + len(data), kind) + data + bytes(-len(data) % 4)


def attributes(data):
    while len(data) >= 4:
        length, kind = struct.unpack_from("=HH", data)
        if length < 4:
            return
        yield kind & 0x3FFF, data[4:length]
        data = data[(length + 3) & ~3:]


def messages(data):
    while len(data) >= 16:
        length, kind = struct.unpack_from("=IH", data)
        if length < 16:
            return
        yield kind, data[16:length]
        data = data[(length + 3) & ~3:]


def open_firewall_log(group):
    sock = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, NETLINK_NETFILTER)
    sock.bind((0, 0))
    sock.settimeout(5)
    # Bind the group, copy the first 128 bytes of each packet, and deliver each packet at once.
    for config in (attribute(1, b"\x01"), attribute(2, struct.pack("!IBx", 128, 2)) + attribute(5, struct.pack("!I", 1))):
        body = struct.pack("!BBH", 0, 0, group) + config
        sock.send(struct.pack("=IHHII", 16 + len(body), ULOG_CONFIG, 0x5, 0, 0) + body)
        kind, reply = next(messages(sock.recv(65536)))
        code = struct.unpack_from("=i", reply)[0] if kind == 2 else None
        if code != 0:
            raise OSError(-code if code else 0, "Cannot read the firewall log")
    sock.setblocking(False)
    return sock


def describe_packet(packet):
    if packet[0] >> 4 == 4:
        protocol, target, start = packet[9], packet[16:20], (packet[0] & 15) * 4
    else:
        protocol, target, start = packet[6], packet[24:40], 40
    name = {1: "icmp", 6: "tcp", 17: "udp"}.get(protocol, protocol)
    port = struct.unpack_from("!H", packet, start + 2)[0] if name in ("tcp", "udp") else None
    return {"protocol": name, "address": str(ipaddress.ip_address(target)), "port": port}


def read_firewall_log(sock):
    try:
        data = sock.recv(65536)
    except OSError:  # Includes a full buffer. The packets were still blocked.
        log("blocked", lost=True)
        return
    for kind, body in messages(data):
        if kind != ULOG_PACKET:
            continue
        fields = dict(attributes(body[4:]))
        uid = struct.unpack("!I", fields[ATTR_UID])[0] if ATTR_UID in fields else None
        try:
            log("blocked", **describe_packet(fields[ATTR_PAYLOAD]), uid=uid)
        except (KeyError, IndexError, ValueError, struct.error):
            log("blocked", uid=uid)


# --- Start ----------------------------------------------------------------------------------------

async def serve(allowlist, upstream, key, firewall_log):
    loop = asyncio.get_running_loop()
    loop.add_reader(firewall_log, read_firewall_log, firewall_log)
    await loop.create_datagram_endpoint(Resolver, local_addr=("127.0.0.1", DNS_PORT))
    if upstream:
        await asyncio.start_server(guarded(model_handler(upstream, key)), "127.0.0.1", MODEL_PORT)
    # Last, because the health check looks at this port.
    proxy = await asyncio.start_server(guarded(proxy_handler(allowlist)), "127.0.0.1", PROXY_PORT)
    log("ready", allowlist=sorted(allowlist), model_upstream=upstream or None)
    await proxy.serve_forever()


def main():
    allowlist = load_allowlist((CONFIG / "allowlist.txt").read_text(encoding="utf-8"), os.environ.get("EGRESS_EXTRA_HOSTS", ""))
    upstream = os.environ.get("MODEL_UPSTREAM", "")
    key = MODEL_KEY.read_bytes().strip() if upstream else b""
    # The firewall comes first. If it cannot be loaded, the gateway never becomes healthy and the workspace does not start.
    subprocess.run(["nft", "--define", f"gateway_uid={UID}", "--define", f"dns_port={DNS_PORT}",
                    "--file", str(CONFIG / "rules.nft")], check=True)
    firewall_log = open_firewall_log(LOG_GROUP)
    os.setgroups([])
    os.setgid(UID)
    os.setuid(UID)
    asyncio.run(serve(allowlist, upstream, key, firewall_log))


if __name__ == "__main__":
    main()
