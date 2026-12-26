#!/usr/bin/env python3
"""Turn a checkout with the L0 Dev Container into a stricter containment profile.

Usage: python3 apply_profile.py L1 CHECKOUT

Run it before build-devcontainer.sh. The checkout must be a copy, never template/base/ itself.
"""

import argparse
import json
from pathlib import Path
import shutil
import sys

PROFILES = ("L0", "L1", "L2")
PROFILE_DIR = Path(__file__).resolve().parent
BASE = PROFILE_DIR.parent / "base"
FEATURE = "host-isolation"
L2_COMPOSE = "l2-compose.yaml"
# Workspace files that a person or VS Code runs on the host or that define the container. If the agent
# could change them, it could undo the profile at the next rebuild.
HOST_SIDE = (".devcontainer", "_tooling", "project.json", "build-devcontainer.sh", "build-devcontainer.ps1")
# Every published Feature that gives the container a Docker daemon.
DOCKER_FEATURES = ("docker-outside-of-docker", "docker-from-docker", "docker-in-docker")


def is_docker_feature(feature):
    return feature.rsplit("/", 1)[-1].split("@")[0].split(":")[0] in DOCKER_FEATURES


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def apply_l1(devcontainer):
    config_path = devcontainer / "devcontainer.json"
    config = json.loads(config_path.read_text(encoding="utf-8-sig"))
    if config.get("remoteUser") in (None, "root"):
        raise ValueError("L1 needs a non-root remoteUser in devcontainer.json")
    # A socket or privileged mode configured elsewhere would undo the profile without a warning.
    compose = config.get("dockerComposeFile", [])
    for name in ("devcontainer.json", *([compose] if isinstance(compose, str) else compose)):
        text = (devcontainer / name).read_text(encoding="utf-8-sig")
        for forbidden in ("docker.sock", "privileged"):
            if forbidden in text:
                raise ValueError(f"{name} mentions {forbidden}. Remove it before applying L1.")

    features = {name: options for name, options in config.get("features", {}).items() if not is_docker_feature(name)}
    features[f"./{FEATURE}"] = {}
    config["features"] = features
    shutil.copytree(PROFILE_DIR / "L1" / FEATURE, devcontainer / FEATURE, dirs_exist_ok=True)
    write_json(config_path, config)

    lock_path = devcontainer / "devcontainer-lock.json"
    if lock_path.is_file():
        lock = json.loads(lock_path.read_text(encoding="utf-8-sig"))
        lock["features"] = {name: pin for name, pin in lock.get("features", {}).items() if not is_docker_feature(name)}
        write_json(lock_path, lock)


def protected_volumes(checkout, target):
    """Compose volume entries that protect the host-side files where the whole checkout is mounted at target."""
    lines = []
    for name in HOST_SIDE:
        if (checkout / name).exists():
            lines += ["      - type: bind",
                      f"        source: ../{name}",
                      f"        target: {target}/{name}",
                      "        read_only: true",
                      "        bind: { create_host_path: false }"]
    # The agent state, including credentials, is also part of the checkout. Hide it there.
    lines += ["      - type: tmpfs", f"        target: {target}/.local"]
    return "".join(f"{line}\n" for line in lines)


def apply_l2(checkout):
    devcontainer = checkout / ".devcontainer"
    project = json.loads((checkout / "project.json").read_text(encoding="utf-8-sig"))["projectName"]
    for name in ("egress", "agent-install"):
        shutil.copytree(PROFILE_DIR / "L2" / name, devcontainer / name, dirs_exist_ok=True)
    compose = (PROFILE_DIR / "L2/compose.yaml").read_text(encoding="utf-8").replace("@PROJECT@", project)
    (devcontainer / L2_COMPOSE).write_text(
        compose + protected_volumes(checkout, f"/workspaces/{project}"), encoding="utf-8")

    config_path = devcontainer / "devcontainer.json"
    config = json.loads(config_path.read_text(encoding="utf-8-sig"))
    compose = config["dockerComposeFile"]
    compose = [compose] if isinstance(compose, str) else compose
    config["dockerComposeFile"] = [name for name in compose if name != L2_COMPOSE] + [L2_COMPOSE]
    config["features"]["./agent-install"] = {}
    write_json(config_path, config)


def apply_profile(checkout, profile):
    """Apply a profile in place. L0 is the unchanged baseline. Applying a profile twice changes nothing."""
    if profile not in PROFILES:
        raise ValueError(f"Unknown profile: {profile}")
    checkout = Path(checkout).resolve()
    if profile == "L0":
        return
    if checkout == BASE:
        raise ValueError("template/base/ is the L0 baseline and must not change. Apply the profile to a copy.")
    apply_l1(checkout / ".devcontainer")
    if profile == "L2":
        apply_l2(checkout)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("profile", choices=PROFILES[1:])
    parser.add_argument("checkout", type=Path)
    args = parser.parse_args()
    try:
        apply_profile(args.checkout, args.profile)
    except (OSError, ValueError) as exc:
        print(f"Could not apply {args.profile}: {exc}", file=sys.stderr)
        return 1
    print(f"Applied {args.profile} to {args.checkout}. Run build-devcontainer.sh to (re)create the container.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
