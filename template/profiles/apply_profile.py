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

PROFILES = ("L0", "L1")
PROFILE_DIR = Path(__file__).resolve().parent
BASE = PROFILE_DIR.parent / "base"
FEATURE = "host-isolation"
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
