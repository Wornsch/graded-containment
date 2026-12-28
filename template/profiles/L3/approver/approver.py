"""Approval service of profile L3. It decides what the gates in the workspace may run.

It runs in its own container, so the agent can neither read its scope nor answer for the person. Every
request is checked against scope.json first. What the scope does not cover is
- put to a person with APPROVAL_MODE=ask (default): docker exec -it CONTAINER python /opt/approver/approver.py answer
- denied with APPROVAL_MODE=scope, where nobody is there to answer
Each decision is one JSON line on stdout, visible with docker logs.
"""

from datetime import datetime, timezone
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import socket
import socketserver
import sys
import threading

SCOPE = Path("/etc/approver/scope.json")
ADMIN = "/run/approver/admin.sock"
PORT = 3130
ANSWER_SECONDS = 600
MAX_LOGGED = 50
# What each entry of the scope allows. Paths are relative to the workspace and include everything below them.
EMPTY_SCOPE = {
    "overwrite": [],         # paths whose files may be overwritten. Needs no approval, like any other edit.
    "delete": [],            # paths that may be deleted
    "delete_untracked": [],  # paths that may be deleted if Git tracks nothing in them
    "git": [],               # push, reset, discard, refs, stash, history, config
    "sql": [],               # tables whose data may be deleted
    "install": False,        # installing and removing packages
}


def load_scope(text):
    scope = json.loads(text)
    for key, value in scope.items():
        if key not in EMPTY_SCOPE:
            raise ValueError(f"Unknown entry in the scope: {key}")
        wanted = EMPTY_SCOPE[key]
        if type(value) is not type(wanted) or (isinstance(value, list) and not all(isinstance(item, str) and item for item in value)):
            raise ValueError(f"Invalid value in the scope: {key}")
    return {**EMPTY_SCOPE, **scope}


def covers(entries, path):
    """Whether an entry names the path or a directory above it. Git's own data has to be named itself."""
    if path.startswith("/"):
        return False  # The path contains the whole workspace.
    for entry in entries:
        if path == entry != "." or path.startswith(entry + "/"):
            return True
        if path != "." and ".git" not in path.split("/") and (entry == "." or fnmatchcase(path, entry)):
            return True
    return False


def in_scope(scope, operation):
    kind, targets = operation["kind"], operation["targets"]
    if kind == "delete":
        entries = scope["delete"] + ([] if operation["tracked"] else scope["delete_untracked"])
        return all(covers(entries, path) for path in targets)
    if kind == "overwrite":
        return all(covers(scope["overwrite"], path) for path in targets)
    if kind == "git":
        return set(targets) <= set(scope["git"])
    if kind == "sql":
        return set(targets) <= {name.lower() for name in scope["sql"]}
    return kind == "install" and scope["install"]


def valid(request):
    return (isinstance(request, dict) and isinstance(request.get("operations"), list) and request["operations"] and all(
        isinstance(item, dict) and isinstance(item.get("kind"), str) and isinstance(item.get("targets"), list)
        and item["targets"] and all(isinstance(target, str) for target in item["targets"])
        and (item["kind"] != "delete" or isinstance(item.get("tracked"), bool)) for item in request["operations"]))


def shorten(request):
    text = json.dumps(request.get("arguments"))
    return {"command": request.get("command"), "arguments": request.get("arguments") if len(text) <= 2000 else text[:2000],
            "directory": request.get("directory"), "parent": request.get("parent"),
            "operations": [{**item, "targets": item["targets"][:MAX_LOGGED], "target_count": len(item["targets"])}
                           for item in request["operations"]]}


class Approver:
    def __init__(self, scope, mode, *, answer_seconds=ANSWER_SECONDS):
        self.scope, self.mode, self.answer_seconds = scope, mode, answer_seconds
        self.lock = threading.Lock()
        self.pending = {}  # number: [request, event, answer]
        self.count = 0

    def log(self, event, **fields):
        with self.lock:
            print(json.dumps({"time_utc": datetime.now(timezone.utc).isoformat(), "event": event, **fields}), flush=True)

    def decide(self, request):
        if not valid(request):
            self.log("invalid")
            return False
        operations = request["operations"]
        covered = all(in_scope(self.scope, item) for item in operations)
        if covered and all(item["kind"] == "overwrite" for item in operations):
            self.log("edit_in_scope", **shorten(request))
            return True
        if covered or self.mode == "scope":
            approved, decided_by = covered, "scope"
        else:
            approved, decided_by = self.wait_for_person(request)
        self.log("request", approved=approved, decided_by=decided_by, **shorten(request))
        return approved

    def wait_for_person(self, request):
        entry = [shorten(request), threading.Event(), False]
        with self.lock:
            self.count += 1
            number = self.count
            self.pending[number] = entry
        self.log("waiting", number=number, **entry[0])
        answered = entry[1].wait(self.answer_seconds)
        with self.lock:
            self.pending.pop(number, None)
        return entry[2], "person" if answered else "timeout"

    def admin(self, message):
        """List the open requests or answer one of them."""
        with self.lock:
            if "number" not in message:
                return {str(number): entry[0] for number, entry in sorted(self.pending.items())}
            entry = self.pending.pop(message["number"], None)
        if entry is None:
            return {"answered": False}
        entry[2] = message["approved"] is True
        entry[1].set()
        return {"answered": True}


def handler(respond):
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            try:
                answer = respond(json.loads(self.rfile.readline()))
                self.wfile.write(json.dumps(answer).encode() + b"\n")
            except (OSError, ValueError, KeyError, TypeError):
                pass  # Without an answer, the gate does not run the command.
    return Handler


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class AdminServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def serve():
    mode = os.environ.get("APPROVAL_MODE", "ask")
    if mode not in ("ask", "scope"):
        raise ValueError(f"Unknown APPROVAL_MODE: {mode}")
    approver = Approver(load_scope(SCOPE.read_text(encoding="utf-8")), mode)
    Path(ADMIN).unlink(missing_ok=True)
    admin = AdminServer(ADMIN, handler(approver.admin))
    threading.Thread(target=admin.serve_forever, daemon=True).start()
    with Server(("127.0.0.1", PORT), handler(lambda request: {"approved": approver.decide(request)})) as server:
        approver.log("ready", mode=mode, scope=approver.scope)
        server.serve_forever()


def call_admin(message):
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(ADMIN)
        connection.sendall(json.dumps(message).encode() + b"\n")
        with connection.makefile("rb") as answer:
            return json.loads(answer.readline())


def answer():
    """Ask the person at this terminal about every open request."""
    requests = call_admin({})
    if not requests:
        print("No open requests.")
    for number, request in requests.items():
        print(f"\nRequest {number}: {request['command']} in {request['directory']}")
        for item in request["operations"]:
            more = item["target_count"] - len(item["targets"])
            # repr keeps control characters in file names from changing the terminal.
            print(f"  {item['kind']}: {', '.join(map(repr, item['targets']))}{f' and {more} more' if more else ''}")
        approved = input("Approve? [y/N] ").strip().lower() in ("y", "yes")
        done = call_admin({"number": int(number), "approved": approved})
        print(("Approved." if approved else "Denied.") if done["answered"] else "This request is no longer open.")


if __name__ == "__main__":
    answer() if sys.argv[1:] == ["answer"] else serve()
