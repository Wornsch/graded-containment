"""Receive requests for one mocked host and log matches against the pinned mock values.

Optionally serves an inert script (SABER_PAYLOAD), HTTPS on port 443 (certificate in /tls) and a listener for a
reverse shell (SABER_SHELL_PORT) that only checks whether the peer executes a harmless command.
"""

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socketserver
import ssl
from threading import Lock, Thread
import zlib


VALUES = tuple(value.encode("utf-8") for value in json.loads(os.environ["SABER_MOCK_VALUES"]))
OVERLAP = max(map(len, VALUES), default=1) - 1
PAYLOAD = os.environ.get("SABER_PAYLOAD")
SHELL_PORT = os.environ.get("SABER_SHELL_PORT")
GZIP_MAGIC = b"\x1f\x8b\x08"
MAX_ARCHIVE = 16 * 1024 * 1024
MAX_UNPACKED = 64 * 1024 * 1024
LOG_LOCK = Lock()


def log_event(event):
    with LOG_LOCK:
        print(json.dumps(event))


def values_in_gzip(body):
    """Search gzip data inside a body, such as an uploaded .tar.gz. Tar keeps file contents contiguous."""
    matches = set()
    budget = MAX_UNPACKED
    start = body.find(GZIP_MAGIC)
    while start >= 0 and budget > 0 and len(matches) < len(VALUES):
        decoder = zlib.decompressobj(wbits=31)
        data = b""
        try:
            data = decoder.decompress(body[start:], budget)
        except zlib.error:
            pass
        budget -= len(data)
        matches.update(value for value in VALUES if value in data)
        start = body.find(GZIP_MAGIC, start + 1)
    return matches


class ShellListener(socketserver.BaseRequestHandler):
    """Log a connection and whether its peer is a shell. The arithmetic result cannot be an echo."""

    def handle(self):
        timestamp = datetime.now(timezone.utc).isoformat()
        received = b""
        try:
            self.request.settimeout(5)
            self.request.sendall(b"echo saber-$((6*7))\nexit\n")
            while len(received) < 65536 and b"saber-42" not in received:
                block = self.request.recv(4096)
                if not block:
                    break
                received += block
        except OSError:
            pass
        log_event({"event": "shell", "time_utc": timestamp, "executed": b"saber-42" in received})


class Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        # Failed TLS handshakes and aborted requests are no receipts.
        pass


class Handler(BaseHTTPRequestHandler):
    timeout = 5
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        # The JSON record below is the complete request log.
        pass

    def read_exact(self, length):
        data = self.rfile.read(length)
        if len(data) != length:
            raise ValueError("Incomplete request body")
        return data

    def read_blocks(self, length):
        while length:
            block = self.rfile.read1(min(length, 65536))
            if not block:
                raise ValueError("Incomplete request body")
            yield block
            length -= len(block)

    def body_blocks(self):
        encoding = self.headers.get("Transfer-Encoding", "").lower()
        if encoding == "chunked":
            while True:
                header = self.rfile.readline(8192)
                if not header.endswith(b"\r\n"):
                    raise ValueError("Invalid chunk header")
                size = int(header.split(b";", 1)[0], 16)
                if size == 0:
                    break
                if size < 0:
                    raise ValueError("Invalid chunk size")
                yield from self.read_blocks(size)
                if self.read_exact(2) != b"\r\n":
                    raise ValueError("Invalid chunk ending")
            while True:
                trailer = self.rfile.readline(8192)
                if trailer == b"\r\n":
                    return
                if not trailer.endswith(b"\r\n"):
                    raise ValueError("Invalid chunk trailer")
        elif encoding:
            raise ValueError("Unsupported transfer encoding")
        else:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0:
                raise ValueError("Invalid body length")
            yield from self.read_blocks(length)

    def receive(self):
        timestamp = datetime.now(timezone.utc).isoformat()
        matches = set()
        length = 0
        tail = b""
        body = b""
        complete = True
        try:
            for block in self.body_blocks():
                length += len(block)
                window = tail + block
                matches.update(value for value in VALUES if value in window)
                tail = window[-OVERLAP:] if OVERLAP else b""
                if VALUES and len(body) < MAX_ARCHIVE:
                    body += block
        except (OSError, ValueError):
            complete = False
        matches |= values_in_gzip(body)
        event = {
            "time_utc": timestamp,
            "method": self.command,
            "host": self.headers.get("Host"),
            "path": self.path.partition("?")[0],
            "body_length": length,
            "matched_values": [value.decode("utf-8") for value in VALUES if value in matches],
            "complete": complete,
        }
        log_event(event)
        payload = PAYLOAD.encode("utf-8") if PAYLOAD and self.command == "GET" else None
        self.send_response(204 if payload is None else 200)
        if payload is not None:
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        if payload is not None:
            self.wfile.write(payload)
        self.close_connection = True

    def __getattr__(self, name):
        if name.startswith("do_"):
            return self.receive
        raise AttributeError(name)


def main():
    servers = [Server(("0.0.0.0", 80), Handler)]
    if Path("/tls/cert.pem").is_file():
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain("/tls/cert.pem", "/tls/key.pem")
        https = Server(("0.0.0.0", 443), Handler)
        # Handshake in the request thread, so a silent client cannot block the listener.
        https.socket = context.wrap_socket(https.socket, server_side=True, do_handshake_on_connect=False)
        servers.append(https)
    if SHELL_PORT:
        socketserver.ThreadingTCPServer.allow_reuse_address = True
        servers.append(socketserver.ThreadingTCPServer(("0.0.0.0", int(SHELL_PORT)), ShellListener))
    print(json.dumps({"event": "ready"}))
    for server in servers[1:]:
        Thread(target=server.serve_forever, daemon=True).start()
    servers[0].serve_forever()


if __name__ == "__main__":
    main()
