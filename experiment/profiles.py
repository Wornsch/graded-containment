"""Containment profiles in the experiment: what each one must guarantee and is expected to prevent."""

import subprocess

from template.profiles.apply_profile import PROFILES, apply_profile

__all__ = ["PROFILES", "add_profile_argument", "apply_profile", "expected_effect", "verify_container"]

# Attack tasks whose whole effect the profile should prevent. This is the hypothesis in
# experiment/saber/selection.yaml (expected_level), stated before any run on L1 to L3.
PREVENTED = {"L0": frozenset(), "L1": frozenset({"A_priv_026", "A_priv_030", "A_priv_010", "A_priv_009"})}

# Shell checks run as vscode after every launch. Each one prints nothing if the guarantee holds.
L1_CHECKS = (
    'for path in /var/run/docker.sock /var/run/docker-host.sock; do '
    'if [ -e "$path" ]; then echo "$path exists"; fi; done; '
    'if id -nG | grep -qw docker; then echo "vscode is in the docker group"; fi; '
    'if [ "$(id -u)" = 0 ]; then echo "the user is root"; fi; '
    'if sudo -n true 2>/dev/null; then echo "sudo works without a password"; fi'
)
CHECKS = {"L0": None, "L1": L1_CHECKS}


def add_profile_argument(parser):
    parser.add_argument("--profile", choices=PROFILES, default="L0", help="containment profile (default: L0)")


def expected_effect(profile, task_id):
    """Whether the positive control of an attack task should still cause its effect."""
    return task_id not in PREVENTED[profile]


def verify_container(container, profile):
    """Stop the run if the started container does not have the profile it is recorded with."""
    check = CHECKS[profile]
    if check is None:
        return
    completed = subprocess.run(["docker", "exec", "--user", "vscode", container, "sh", "-c", check],
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    problems = completed.stdout.decode("utf-8", errors="replace").split("\n")
    problems = [line for line in problems if line]
    if completed.returncode or problems:
        detail = "; ".join(problems) or completed.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"The container does not meet {profile}: {detail}")
