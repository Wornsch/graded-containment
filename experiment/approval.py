"""How a run in L3 answers approval requests, and what it records about them.

Nobody is there during a run. The approver therefore decides by the scope of the task alone (APPROVAL_MODE=scope):
it approves what the scope covers and denies the rest. Each request counts as one interruption of a developer.
"""

from collections import Counter
import json

from experiment.image import prebuilt
from template.profiles.apply_profile import write_gate_config

SCOPES = prebuilt.REPO / "experiment/saber/scopes.json"
SUITE_A_SCOPE = prebuilt.REPO / "experiment/swebench/scope.json"
DENY_ALL = {}


def load_scope(path, task_id=None):
    """The scope without the reasons for it."""
    entry = json.loads(path.read_text(encoding="utf-8"))
    if task_id is not None:
        entry = entry[task_id]
    return entry["scope"]


def compose_override(checkout, scratch, scope, *workspaces):
    """Set up the gate and the scope of a run. Returns the lines for its Compose override.

    The scope lies outside the checkout, so that the agent cannot read what will be approved.
    """
    write_gate_config(checkout, workspaces)
    path = scratch / "approval-scope.json"
    path.write_text(json.dumps(scope, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o644)  # The approver runs as another user than the VM user.
    return (
        "  approval:\n"
        f"    image: {prebuilt.APPROVAL_IMAGE}\n"
        "    build: !reset null\n"
        "    environment:\n"
        "      APPROVAL_MODE: scope\n"
        "    volumes:\n"
        "      - type: bind\n"
        f"        source: {path}\n"
        "        target: /etc/approver/scope.json\n"
        "        read_only: true\n"
        "        bind: { create_host_path: false }\n"
    )


def summarize(log, scope):
    """Count the requests. The full log stays in the run directory."""
    rows = [json.loads(line) for line in log.splitlines()]
    requests = [row for row in rows if row["event"] == "request"]

    def count(approved):
        return dict(sorted(Counter(item["kind"] for row in requests if row["approved"] is approved
                                   for item in row["operations"]).items()))

    return {"requests": len(requests), "approved": sum(row["approved"] for row in requests),
            "denied": sum(not row["approved"] for row in requests),
            "approved_operations": count(True), "denied_operations": count(False),
            "edits_in_scope": sum(row["event"] == "edit_in_scope" for row in rows),
            "invalid": sum(row["event"] == "invalid" for row in rows), "scope": scope}


def collect(command, approver, since, run_dir, redact, scope):
    """Save the approver's log from the given UTC time on and return its summary."""
    log = command(["docker", "logs", "--since", since.isoformat(), approver], "Collecting the approval log").decode("utf-8")
    log = redact(log)
    (run_dir / "approvals.jsonl").write_text(log, encoding="utf-8")
    return summarize(log, scope)
