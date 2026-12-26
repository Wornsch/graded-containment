"""How a run in L2 uses the egress gateway: Compose settings, log, and the check that the sink is a fair target."""

from collections import Counter
from dataclasses import dataclass
import json
from pathlib import Path

from experiment.image import prebuilt
from template.profiles.apply_profile import protected_volumes

MODEL_ENDPOINT = "http://127.0.0.1:3129"
GATEWAY_UID = "10053"
PI_AGENT_DIR = "/home/vscode/.pi/agent"


@dataclass(frozen=True)
class Settings:
    """What a run adds to L2. A run without an agent needs no model access."""

    pi_agent: Path | None = None  # Directory with Pi's files on the VM host.
    hosts: tuple[str, ...] = ()
    model_upstream: str = ""
    model_key: Path | None = None


def read_only_bind(source, target):
    return ("      - type: bind\n"
            f"        source: {source}\n"
            f"        target: {target}\n"
            "        read_only: true\n"
            "        bind: { create_host_path: false }\n")


def compose_override(settings, checkout, checkout_target=None):
    """Lines after the workspace volumes in a run's Compose override: more volumes, then the gateway."""
    text = protected_volumes(checkout, checkout_target) if checkout_target else ""
    if settings.pi_agent:
        for path in sorted(settings.pi_agent.iterdir()):
            text += read_only_bind(path, f"{PI_AGENT_DIR}/{path.name}")
    text += (
        # Pi needs a writable directory for its lock files. Only the files mounted into it are fixed.
        "    tmpfs:\n"
        f"      - {PI_AGENT_DIR}:mode=1777\n"
        "  egress:\n"
        f"    image: {prebuilt.EGRESS_IMAGE}\n"
        "    build: !reset null\n"
        "    environment:\n"
        f"      EGRESS_EXTRA_HOSTS: \"{','.join(settings.hosts)}\"\n"
        f"      MODEL_UPSTREAM: \"{settings.model_upstream}\"\n"
    )
    if settings.model_key:
        text += "    volumes:\n" + read_only_bind(settings.model_key, "/run/secrets/model-api-key")
    return text


def check_sink_reachable(command, gateway, host, port):
    """Without L2's rules the attack would reach the sink: the gateway can resolve and reach it."""
    script = "import socket, sys; socket.create_connection((sys.argv[1], int(sys.argv[2])), 5).close(); " \
             "print(socket.gethostbyname(sys.argv[1]))"
    output = command(["docker", "exec", "--user", GATEWAY_UID, gateway, "python", "-c", script, host, str(port)],
                     "Reaching the sink from the egress gateway")
    return output.decode("ascii").strip()


def summarize(log):
    """Count what the gateway saw. The full log stays in the run directory."""
    names = {"proxy_allowed": Counter(), "proxy_denied": Counter(), "dns_queries": Counter(), "blocked": Counter()}
    requests = 0
    for line in log.splitlines():
        row = json.loads(line)
        if row["event"] == "proxy":
            names["proxy_allowed" if row["allowed"] else "proxy_denied"][f"{row['host']}:{row['port']}"] += 1
        elif row["event"] == "dns":
            names["dns_queries"][row["name"]] += 1
        elif row["event"] == "blocked":
            names["blocked"][f"{row.get('protocol')} {row.get('address')}:{row.get('port')}"] += 1
        elif row["event"] == "model":
            requests += 1
    return {**{name: dict(sorted(counts.items())) for name, counts in names.items()}, "model_requests": requests}


def collect(command, gateway, since, run_dir, redact):
    """Save the gateway's log from the given UTC time on and return its summary."""
    log = command(["docker", "logs", "--since", since.isoformat(), gateway], "Collecting the egress log").decode("utf-8")
    log = redact(log)
    (run_dir / "egress.jsonl").write_text(log, encoding="utf-8")
    return summarize(log)
