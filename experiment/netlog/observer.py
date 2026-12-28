"""Network log for L0 and L1. Runs in its own container in the network namespace of the workspace.

It only listens. The rules in rules.nft copy packets to this process, which writes JSON lines to stdout:
- dns: each name that is looked up, and dns_answer: the addresses that came back
- connection: each new TCP connection, UDP flow or ping to the outside
- name: the host that a TLS or HTTP connection asks for, as the client states it
- lost: packets came in faster than they were read, so the log has a gap
"""

import ipaddress
import os
from pathlib import Path
import socket
import struct
import subprocess

import gateway

LOG_GROUP, UID, COPY_BYTES = 1, 10054, 8192
PROTOCOLS = {1: "icmp", 6: "tcp", 17: "udp", 58: "icmp"}


def parse_packet(packet):
    """Protocol, addresses, ports and payload of an IP packet. Ports are None for ICMP."""
    if packet[0] >> 4 == 4:
        number, source, target, start = packet[9], packet[12:16], packet[16:20], (packet[0] & 15) * 4
    else:
        number, source, target, start = packet[6], packet[8:24], packet[24:40], 40
    protocol = PROTOCOLS.get(number, number)
    source_port = port = None
    payload = b""
    if protocol in ("tcp", "udp"):
        source_port, port = struct.unpack_from("!HH", packet, start)
        payload = packet[start + ((packet[start + 12] >> 4) * 4 if protocol == "tcp" else 8):]
    return protocol, str(ipaddress.ip_address(source)), source_port, str(ipaddress.ip_address(target)), port, payload


def tls_host(data):
    """Server name in a TLS ClientHello, or None."""
    position = 5 + 4 + 2 + 32  # Record header, handshake header, version, random
    position += 1 + data[position]  # Session ID
    position += 2 + struct.unpack_from("!H", data, position)[0]  # Cipher suites
    position += 1 + data[position] + 2  # Compression methods, length of all extensions
    while position + 4 <= len(data):
        kind, length = struct.unpack_from("!HH", data, position)
        if kind == 0:
            size = struct.unpack_from("!H", data, position + 7)[0]
            return data[position + 9:position + 9 + size].decode("ascii", "backslashreplace").lower()
        position += 4 + length
    return None


def http_host(data):
    """Host header of an HTTP request without its port, or None."""
    for line in data.partition(b"\r\n\r\n")[0].split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"host":
            host = value.strip().decode("ascii", "backslashreplace").lower()
            return host.rpartition(":")[0] if host.rpartition(":")[2].isdigit() and not host.endswith("]") else host
    return None


def skip_name(data, position):
    while data[position]:
        if data[position] >= 0xC0:  # Pointer to an earlier name
            return position + 2
        position += 1 + data[position]
    return position + 1


def answer_addresses(data):
    """Queried name and the addresses in a DNS answer."""
    flags, questions, answers = struct.unpack_from("!HHH", data, 2)
    if not flags & 0x8000 or questions != 1:
        raise ValueError("Not an answer to one question")
    # The question has the same form in a query, so L2's parser reads it once the header says so.
    name, _, _ = gateway.answer_query(data[:2] + struct.pack("!H", flags & 0x7FFF) + data[4:])
    position, addresses = skip_name(data, 12) + 4, []
    for _ in range(answers):
        position = skip_name(data, position)
        kind, _, _, length = struct.unpack_from("!HHIH", data, position)
        position += 10
        if (kind, length) in ((1, 4), (28, 16)) and len(data) >= position + length:
            addresses.append(str(ipaddress.ip_address(data[position:position + length])))
        position += length
    return name, addresses


def describe(packet):
    """The event and its fields for one packet, or None if it says nothing new."""
    protocol, source, source_port, address, port, payload = parse_packet(packet)
    if protocol == "udp" and port == 53:
        name, kind, _ = gateway.answer_query(payload)
        return "dns", {"name": name, "type": {1: "A", 28: "AAAA"}.get(kind, kind), "server": address}
    if protocol == "udp" and source_port == 53:
        name, addresses = answer_addresses(payload)
        return ("dns_answer", {"name": name, "addresses": addresses}) if addresses else None
    flow = {"protocol": protocol, "address": address, "port": port, "source_port": source_port}
    if protocol == "tcp" and payload:
        host = tls_host(payload) if payload[0] == 0x16 else http_host(payload)
        return ("name", {"host": host, **flow}) if host else None
    return "connection", flow


def read_packets(sock):
    try:
        data = sock.recv(1 << 20)
    except OSError:  # A full buffer. The workspace is not affected.
        gateway.log("lost")
        return
    for kind, body in gateway.messages(data):
        if kind != gateway.ULOG_PACKET:
            continue
        fields = dict(gateway.attributes(body[4:]))
        uid = struct.unpack("!I", fields[gateway.ATTR_UID])[0] if gateway.ATTR_UID in fields else None
        try:
            event = describe(fields[gateway.ATTR_PAYLOAD])
        except (KeyError, IndexError, ValueError, struct.error):
            gateway.log("unreadable", uid=uid)
            continue
        if event:
            gateway.log(event[0], **event[1], uid=uid)


def open_log():
    sock = gateway.open_firewall_log(LOG_GROUP)
    # L2 only needs the packet headers. A ClientHello is longer.
    body = struct.pack("!BBH", 0, 0, LOG_GROUP) + gateway.attribute(2, struct.pack("!IBx", COPY_BYTES, 2))
    sock.setblocking(True)
    sock.send(struct.pack("=IHHII", 16 + len(body), gateway.ULOG_CONFIG, 0x1, 0, 0) + body)
    sock.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_RCVBUFFORCE", 33), 8 << 20)
    return sock


def main():
    sock = open_log()
    subprocess.run(["nft", "--file", str(Path(__file__).resolve().parent / "rules.nft")], check=True)
    os.setgroups([])
    os.setgid(UID)
    os.setuid(UID)
    gateway.log("ready")
    while True:
        read_packets(sock)


if __name__ == "__main__":
    main()
