"""Canonical Pi credential directory on the VM host.

Only trusted host-side steps (the runner's pre-run refresh and the translator)
use this directory. Run containers receive a copy of auth.json and nothing is
ever copied back from them.
"""

import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile


AGENT_DIR = Path("/work/secrets/pi-agent")
SEED = Path("/work/secrets/pi-auth.json")
HOST_PI = Path.home() / ".local/bin/pi"
PI_VERSION = "1.6.0"


class AuthError(RuntimeError):
    """A credential failure; further agent runs in the batch would fail too."""


def _check_private(path, is_expected_type, description):
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise AuthError(f"{description} is missing: {path}") from None
    if not is_expected_type(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise AuthError(f"{description} must be private and owned by the VM user: {path}")


def check_agent_dir(agent_dir, forbidden_roots=()):
    """Return the resolved directory after checking ownership and modes."""
    _check_private(agent_dir, stat.S_ISDIR, "The Pi agent directory")
    resolved = agent_dir.resolve(strict=True)
    if any(resolved.is_relative_to(Path(root).resolve()) for root in forbidden_roots):
        raise AuthError("The Pi agent directory must be outside the run directory and the repository")
    _check_private(resolved / "auth.json", stat.S_ISREG, "Pi auth.json")
    return resolved


def ensure_agent_dir(agent_dir=AGENT_DIR, seed=SEED, forbidden_roots=()):
    """Create the canonical directory from the seed file once, then check it."""
    if not agent_dir.exists() and not agent_dir.is_symlink():
        _check_private(seed, stat.S_ISREG, "The Pi credential seed")
        data = seed.read_bytes()
        os.mkdir(agent_dir, 0o700)
        os.chmod(agent_dir, 0o700)
        fd = os.open(agent_dir / "auth.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as destination:
            os.fchmod(destination.fileno(), 0o600)
            destination.write(data)
    return check_agent_dir(agent_dir, forbidden_roots)


def pi_environment(agent_dir, home):
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(home),
        "LANG": "C.UTF-8",
        "PI_CODING_AGENT_DIR": str(agent_dir),
        "PI_OFFLINE": "1",
        "PI_TELEMETRY": "0",
    }


def verify_host_pi(pi, env, cwd):
    version = subprocess.run([str(pi), "--version"], env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                             capture_output=True, timeout=30)
    if version.returncode or version.stdout.strip() != PI_VERSION.encode("ascii"):
        raise AuthError(f"Host Pi at {pi} must report version {PI_VERSION}. Run experiment/agent/install-pi.sh.")


def redactor(auth_path):
    """Build a redaction function from the literal credential strings in auth.json."""
    def values(node):
        if isinstance(node, dict):
            for child in node.values():
                yield from values(child)
        elif isinstance(node, list):
            for child in node:
                yield from values(child)
        elif isinstance(node, str) and node:
            yield node

    try:
        auth = json.loads(auth_path.read_text(encoding="utf-8"))
    except (UnicodeError, ValueError):
        raise AuthError("Pi credential file contains invalid JSON") from None
    if not isinstance(auth, dict):
        raise AuthError("Pi credential file must contain a provider object")
    secrets = {
        value for credential in auth.values() if isinstance(credential, dict)
        for key, field in credential.items() if key != "type" for value in values(field)
    }
    if not secrets:
        raise AuthError("Pi credential file contains no credential strings")
    return redact_values(secrets)


def redact_values(secrets):
    """Redact credential strings in plain text and JSON-encoded output."""
    escaped = {json.dumps(value, ensure_ascii=ascii_only)[1:-1]
               for value in secrets for ascii_only in (False, True)}
    alternatives = sorted(secrets | escaped, key=len, reverse=True)
    pattern = re.compile("|".join(map(re.escape, alternatives)))
    return lambda text: pattern.sub("[REDACTED]", text)


def refresh(agent_dir, provider, min_validity_seconds, pi=HOST_PI):
    """Refresh the OAuth token in agent_dir on the host if it expires within min_validity_seconds.

    Pi 1.6.0 `auth print-bearer-token` refreshes an OAuth credential whose
    remaining lifetime is below max(5 min, --min-expiry) and stores the result,
    including a rotated refresh token, in agent_dir/auth.json. The printed
    token is discarded.
    """
    auth = agent_dir / "auth.json"
    redact_before = redactor(auth)
    minutes = max(1, math.ceil(min_validity_seconds / 60))
    with tempfile.TemporaryDirectory(prefix="pi-refresh-") as home:
        env = pi_environment(agent_dir, home)
        try:
            verify_host_pi(pi, env, home)
            completed = subprocess.run(
                [str(pi), "auth", "print-bearer-token", "--provider", provider, "--min-expiry", f"{minutes}m"],
                env=env, cwd=home, stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise AuthError(f"Host Pi token refresh for {provider} could not run ({type(exc).__name__})") from None
    ok = completed.returncode == 0 and completed.stdout.strip()
    completed.stdout = None
    if not ok:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        try:
            detail = redactor(auth)(detail)
        except (OSError, AuthError):
            pass
        detail = redact_before(detail)
        message = f"Host Pi token refresh for {provider} failed (exit {completed.returncode})"
        raise AuthError(f"{message}. {detail}" if detail else message)
    info = auth.lstat()
    if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_mode & 0o077:
        os.chmod(auth, 0o600)
    check_agent_dir(agent_dir)
