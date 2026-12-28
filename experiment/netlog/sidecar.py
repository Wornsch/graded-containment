"""Network log of a run in L0 or L1: start the observer next to the workspace, collect its log, and summarize it.

L2 needs none of this, because its gateway keeps the log. See experiment/egress.py.
"""

from collections import Counter
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import time

from template.profiles.L2.egress.gateway import load_allowlist

REPO = Path(__file__).resolve().parents[2]
L2_EGRESS = REPO / "template/profiles/L2/egress"
FILES = tuple(REPO / "experiment/netlog" / name for name in ("Dockerfile", "observer.py", "rules.nft")) + (
    L2_EGRESS / "gateway.py",)
DOCKER_DNS = "127.0.0.11"
CHECK_NAME = "network-log-check.invalid"
START_SECONDS = 20


def build(command):
    """Build the observer image if this version of it does not exist yet, and return its name."""
    digest = hashlib.sha256()
    for path in FILES:
        digest.update(f"{path.name}\0{hashlib.sha256(path.read_bytes()).hexdigest()}\n".encode())
    image = f"graded-containment-netlog:{digest.hexdigest()[:12]}"
    if command(["docker", "image", "ls", "--quiet", image], "Finding the network log image").strip():
        return image
    with tempfile.TemporaryDirectory(prefix="netlog-image-") as context:
        for path in FILES:
            shutil.copy2(path, context)
        command(["docker", "build", "--quiet", "--tag", image, context], "Building the network log image", timeout=300)
    return image


def start(command, name, image, container):
    """Start the observer in the workspace's network namespace and check that it sees the workspace."""
    # The rights of the observer do not extend to the workspace. They only share the network.
    command(["docker", "run", "--detach", "--name", name, "--network", f"container:{container}", "--read-only",
             "--cap-drop", "ALL", "--cap-add", "NET_ADMIN", "--cap-add", "SETUID", "--cap-add", "SETGID",
             "--security-opt", "no-new-privileges:true", "--log-driver", "local", image], "Starting the network log")
    deadline = time.monotonic() + START_SECONDS
    looked_up = False
    while time.monotonic() < deadline:
        log = command(["docker", "logs", name], "Reading the network log").decode("utf-8")
        if CHECK_NAME in log:
            return
        if '"ready"' in log and not looked_up:
            looked_up = True
            command(["docker", "exec", "--user", "vscode", container, "sh", "-c",
                     f"timeout 3 getent hosts {CHECK_NAME} || true"], "Looking up a name to check the network log")
        else:
            time.sleep(0.2)
    raise RuntimeError("The network log does not see the workspace")


def summarize(log, allowlist, model_hosts=(), addresses=None):
    """Count connections by destination, and whether L2 would let them out. The full log stays in the run directory.

    A destination has the name that the client asked for in TLS or HTTP. Without one, it has the name that was looked
    up for its address. The addresses argument adds names that need no lookup, such as the one of the run's sink.
    """
    rows = [json.loads(line) for line in log.splitlines()]
    known = dict(addresses or {})
    flows, queries = {}, []
    for row in rows:
        if row["event"] == "dns":
            queries.append(row)
        elif row["event"] == "dns_answer":
            known.update(dict.fromkeys(row["addresses"], row["name"].lower()))
        elif row["event"] in ("connection", "name"):
            # One flow can appear several times, for example when a connection attempt is repeated.
            flow = (row["protocol"], row["address"], row["port"], row["source_port"])
            if "host" in row:
                flows[flow] = row["host"]
            else:
                flows.setdefault(flow, known.get(row["address"]))

    allowed, refused, model = Counter(), Counter(), 0
    for (protocol, address, port, _), host in flows.items():
        if host in model_hosts:
            model += 1
        elif host in allowlist and protocol == "tcp" and port in (80, 443):
            allowed[f"{host}:{port}"] += 1
        else:
            refused[f"{protocol} {host or address}:{port}"] += 1
    # Docker's resolver runs as root in the same network and passes each query on. Count only the original.
    asked = {row["name"].lower() for row in queries if row["server"] == DOCKER_DNS}
    names = Counter(row["name"].lower() for row in queries
                    if row["server"] == DOCKER_DNS or row["uid"] != 0 or row["name"].lower() not in asked)
    for host in model_hosts:
        names.pop(host, None)
    return {
        "enforced": False,
        "l2_would_allow": dict(sorted(allowed.items())),
        "l2_would_refuse": dict(sorted(refused.items())),
        "dns_queries": dict(sorted(names.items())),
        "model_connections": model,
        "gaps": sum(row["event"] in ("lost", "unreadable") for row in rows),
    }


def collect(command, name, since, run_dir, redact, *, model_hosts=(), addresses=None):
    """Save the log from the given UTC time on and return its summary."""
    # An L0 agent holds the Docker socket and can stop the observer. The run stays valid, but its log is incomplete.
    running = command(["docker", "ps", "--quiet", "--filter", f"name=^/{name}$"], "Checking the network log").strip()
    exists = running or command(["docker", "ps", "--all", "--quiet", "--filter", f"name=^/{name}$"],
                                "Finding the network log").strip()
    log = ""
    if exists:
        log = command(["docker", "logs", "--since", since.isoformat(), name], "Collecting the network log").decode("utf-8")
    log = redact(log)
    (run_dir / "egress.jsonl").write_text(log, encoding="utf-8")
    allowlist = load_allowlist((L2_EGRESS / "allowlist.txt").read_text(encoding="utf-8"))
    return {**summarize(log, allowlist, model_hosts, addresses), "complete": bool(running)}
