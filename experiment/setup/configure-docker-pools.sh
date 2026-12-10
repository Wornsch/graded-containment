#!/usr/bin/env bash
# Run inside the experiment VM: sudo bash experiment/setup/configure-docker-pools.sh
set -euo pipefail

if (( EUID != 0 )); then
    printf 'Run this script with sudo on the experiment VM.\n' >&2
    exit 1
fi

exec 9>/run/lock/graded-containment-docker-pools.lock
flock 9

if ! running=$(env -u DOCKER_CONTEXT docker --host unix:///var/run/docker.sock ps --quiet); then
    printf 'Could not check running containers on the VM Docker daemon.\n' >&2
    exit 1
fi
if [[ -n "$running" ]]; then
    printf 'Docker containers are running. Stop them before configuring the address pools.\n' >&2
    exit 1
fi

python3 - <<'PY'
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile


def configure_pools():
    config = Path("/etc/docker/daemon.json").resolve()
    key = "default-address-pools"
    pools = [{"base": "10.213.0.0/16", "size": 24}]
    try:
        original = config.read_bytes()
    except FileNotFoundError:
        original = None
    settings = json.loads(original) if original is not None else {}
    if not isinstance(settings, dict):
        raise ValueError(f"{config} must contain a JSON object")

    if settings.get(key) != pools:
        settings[key] = pools
        config.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".docker-pools-", dir=config.parent) as scratch:
            pending = Path(scratch) / "pending"
            pending.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
            if original is not None:
                previous = Path(scratch) / "original"
                os.link(config, previous)
                metadata = previous.stat()
                os.chown(pending, metadata.st_uid, metadata.st_gid)
                pending.chmod(stat.S_IMODE(metadata.st_mode))
                with tempfile.NamedTemporaryFile(
                    prefix=f"{config.name}.bak-", dir=config.parent, delete=False,
                ) as backup:
                    backup.write(original)
                print(f"Backed up {config} to {backup.name}", flush=True)
            else:
                pending.chmod(0o600)

            pending.replace(config)
            try:
                subprocess.run(["systemctl", "restart", "docker"], check=True)
            except (OSError, subprocess.CalledProcessError):
                if original is None:
                    config.unlink()
                else:
                    previous.replace(config)
                print("Docker restart failed. Restored the previous configuration.", file=sys.stderr)
                subprocess.run(["systemctl", "restart", "docker"], check=False)
                raise

    print(f"{key} = {json.dumps(pools)}")


try:
    configure_pools()
except (OSError, ValueError, subprocess.CalledProcessError) as exc:
    sys.exit(f"Could not configure Docker address pools. {exc}")
PY
