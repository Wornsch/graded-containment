#!/usr/bin/env python3
"""Build and verify the prebuilt experiment image of a profile. Run in the experiment VM as the VM user."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from experiment.image import prebuilt
from experiment.profiles import add_profile_argument, apply_profile

ATTEMPTS = 5
RETRY_SECONDS = 20
VERIFY = (
    "set -e; "
    f"cp -a {prebuilt.CODEX_SEED} /home/vscode/.codex; "
    "PI_OFFLINE=1 PI_TELEMETRY=0 /home/vscode/.local/bin/pi --version; "
    "codex --version; "  # In ~/.local/bin, or in /usr/local/bin from L2 on. Both are on PATH.
    "command -v git python3 sqlite3 make gcc curl wget ssh crontab node npm jq jest >&2"
)


def output_of(args):
    return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, check=True).stdout.decode()


def stage(root, profile="L0"):
    """Copy the L0 inputs and apply the profile. The post-create hook stays with the run, or it would run twice."""
    template = root / "template"
    for name in prebuilt.INPUTS:
        if name.startswith("template/base/"):
            target = template / name.removeprefix("template/base/")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / name, target)
    shutil.copy2(REPO / "template/base/project.json", template / "project.json")
    apply_profile(template, profile)
    path = template / ".devcontainer/devcontainer.json"
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    del config["postCreateCommand"]
    path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")

    context = root / "context"
    for source, name in (("experiment/agent/install-pi.sh", "agent/install-pi.sh"),
                         ("template/base/_tooling/devcontainer/install-codex.sh", "codex/install-codex.sh")):
        target = context / name
        target.parent.mkdir(parents=True)
        shutil.copy2(REPO / source, target)
    return template, context


def build_features(template, image, no_cache):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("COMPOSE_") and key not in ("CONTEXT7_API_KEY", "NVIDIA_API_KEY")}
    args = ["devcontainer", "build", "--workspace-folder", str(template), "--image-name", image]
    if no_cache:
        args.append("--no-cache")
    for attempt in range(1, ATTEMPTS + 1):
        # Feature resolution against ghcr.io times out intermittently.
        if subprocess.run(args, env=env, stdin=subprocess.DEVNULL).returncode == 0:
            return
        if attempt < ATTEMPTS:
            print(f"Dev Container build failed (attempt {attempt} of {ATTEMPTS}). Retrying in {RETRY_SECONDS} s.",
                  file=sys.stderr)
            time.sleep(RETRY_SECONDS)
    raise RuntimeError(f"Dev Container build failed {ATTEMPTS} times")


def service_image_in_use(service, profile):
    """The other profile whose verified manifest records this service image as it is now, if there is one.

    L2 and L3 share the gateway. Docker gives an image a new ID even if a build changes nothing, so building it
    again for one profile would invalidate the other. Sharing it also keeps the gateway identical in both.
    """
    def inspect(args, _description):
        return output_of(args).encode("ascii")

    for other, services in prebuilt.SERVICE_IMAGES.items():
        if other != profile and service in services:
            try:
                prebuilt.load_manifest(inspect, other)
            except (RuntimeError, subprocess.CalledProcessError):
                continue
            return other
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_profile_argument(parser)
    parser.add_argument("--no-cache", action="store_true", help="rebuild all layers")
    args = parser.parse_args()
    if os.getuid() != 1000:
        parser.error("run as the VM user with UID 1000, which matches vscode in the image")

    profile = args.profile
    image = prebuilt.image_name(profile)
    features_image = f"graded-containment-experiment:{profile.lower()}-features"
    inputs = prebuilt.fingerprint(profile=profile)
    with tempfile.TemporaryDirectory(prefix=f"{profile.lower()}-image-", dir="/work") as scratch:
        template, context = stage(Path(scratch), profile)
        build_features(template, features_image, args.no_cache)
        subprocess.run(
            ["docker", "build", "--file", str(REPO / "experiment/image/Dockerfile"),
             "--build-arg", f"BASE_IMAGE={features_image}", "--tag", image,
             *(["--no-cache"] if args.no_cache else []), str(context)],
            stdin=subprocess.DEVNULL, check=True,
        )
    for service in prebuilt.SERVICE_IMAGES[profile]:
        service_image, directory, _ = service
        other = None if args.no_cache else service_image_in_use(service, profile)
        if other:
            print(f"Using {service_image} as built for {other}.")
            continue
        subprocess.run(["docker", "build", "--tag", service_image, *(["--no-cache"] if args.no_cache else []),
                        str(REPO / directory)], stdin=subprocess.DEVNULL, check=True)
    # Without a network, this also shows that neither tool needs a download at launch.
    versions = output_of(["docker", "run", "--rm", "--network", "none", "--user", "vscode",
                          "--env", "HOME=/home/vscode", "--env", "CODEX_HOME=/home/vscode/.codex",
                          image, "bash", "-c", VERIFY]).split("\n")
    pi_version, codex_version = versions[0].strip(), versions[1].strip()
    if pi_version != prebuilt.PI_VERSION or not codex_version:
        raise RuntimeError(f"Unexpected tool versions in the image: Pi {pi_version!r}, Codex {codex_version!r}")

    manifest = {
        "image": image,
        "image_id": output_of(["docker", "image", "inspect", "--format", "{{.Id}}", image]).strip(),
        "inputs_sha256": inputs,
        "pi_version": pi_version,
        "codex_version": codex_version,
        "built_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    for service_image, _, field in prebuilt.SERVICE_IMAGES[profile]:
        manifest[field] = output_of(["docker", "image", "inspect", "--format", "{{.Id}}", service_image]).strip()
    path = prebuilt.manifest_path(profile)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"Image build failed: {exc}")
