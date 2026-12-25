"""Shared definition of the prebuilt L0 experiment image and how a run uses it."""

import hashlib
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BASE = REPO / "template/base"
PI_VERSION = "1.6.0"
IMAGE = f"graded-containment-experiment:l0-pi{PI_VERSION}"
MANIFEST = Path("/work/experiment-image/l0.json")
CODEX_SEED = "/usr/local/share/graded-containment/codex-home"
MODES = ("prebuilt", "build")
# Everything that determines the image content. A change requires a rebuild.
INPUTS = (
    "template/base/.dockerignore",
    "template/base/.devcontainer/Dockerfile",
    "template/base/.devcontainer/devcontainer.json",
    "template/base/.devcontainer/devcontainer-compose.yaml",
    "template/base/.devcontainer/devcontainer-lock.json",
    "template/base/_tooling/devcontainer/install-codex.sh",
    "experiment/agent/install-pi.sh",
    "experiment/image/Dockerfile",
)
# Fail instead of letting post-create download Codex if the seed is unusable.
POST_CREATE = (
    f'set -e; cp -a {CODEX_SEED}/. "$CODEX_HOME"/; test -x "$HOME/.local/bin/codex"; '
    "exec bash .devcontainer/post-create.sh"
)


def fingerprint(repo=REPO):
    digest = hashlib.sha256()
    for name in INPUTS:
        # The launcher rewrites the Compose file and devcontainer.json in place with the same
        # content for the baseline project, so an L0 start in the VM does not change this value.
        digest.update(f"{name}\0{hashlib.sha256((repo / name).read_bytes()).hexdigest()}\n".encode())
    return digest.hexdigest()


def load_manifest(command, *, path=MANIFEST, repo=REPO):
    """Return the manifest if the local image is the one that was built and verified."""
    hint = "Run 'python3 experiment/image/build-image.py' in the VM."
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RuntimeError(f"No prebuilt experiment image. {hint}") from None
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Cannot read {path}. {hint}") from exc
    if manifest.get("image") != IMAGE or manifest.get("inputs_sha256") != fingerprint(repo):
        raise RuntimeError(f"The prebuilt image is out of date with the repository. {hint}")
    # An L0 agent holds the Docker socket and could retag the image between runs.
    output = command(["docker", "image", "inspect", "--format", "{{.Id}}", IMAGE],
                     "Finding the prebuilt experiment image")
    if output.decode("ascii").strip() != manifest.get("image_id"):
        raise RuntimeError(f"{IMAGE} is not the image recorded in {path}. {hint}")
    return manifest


def use_prebuilt(config):
    """Adapt a staged devcontainer.json. The image metadata already carries the Features."""
    config.pop("features", None)
    config["postCreateCommand"] = ["bash", "-c", POST_CREATE]


def compose_lines():
    """Lines for the workspace service in the run's Compose override. Needs Compose 2.24 or newer."""
    return f"    image: {IMAGE}\n    build: !reset null\n"


def result_fields(manifest):
    return {
        "workspace_image_mode": "prebuilt" if manifest else "build",
        "workspace_image": manifest["image"] if manifest else None,
        "workspace_image_id": manifest["image_id"] if manifest else None,
        "codex_version": manifest["codex_version"] if manifest else None,
    }


def add_image_argument(parser):
    parser.add_argument("--workspace-image", choices=MODES, default="prebuilt",
                        help="use the prebuilt image (default) or build L0 and install Pi per run")
