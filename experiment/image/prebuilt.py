"""Shared definition of the prebuilt experiment images, one per profile, and how a run uses them."""

import hashlib
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BASE = REPO / "template/base"
PI_VERSION = "1.6.0"
MANIFESTS = Path("/work/experiment-image")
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
# Added to INPUTS for the stricter profiles. The L0 image does not depend on these files.
L1_INPUTS = (
    "template/profiles/apply_profile.py",
    "template/profiles/L1/host-isolation/devcontainer-feature.json",
    "template/profiles/L1/host-isolation/install.sh",
)
L2_INPUTS = L1_INPUTS + (
    "template/profiles/L2/agent-install/devcontainer-feature.json",
    "template/profiles/L2/agent-install/install.sh",
    "template/profiles/L2/egress/Dockerfile",
    "template/profiles/L2/egress/allowlist.txt",
    "template/profiles/L2/egress/gateway.py",
    "template/profiles/L2/egress/rules.nft",
)
PROFILE_INPUTS = {
    "L0": (),
    "L1": L1_INPUTS,
    "L2": L2_INPUTS,
    "L3": L2_INPUTS + (
        "template/profiles/L3/approval-gate/devcontainer-feature.json",
        "template/profiles/L3/approval-gate/gate.py",
        "template/profiles/L3/approval-gate/install.sh",
        "template/profiles/L3/approver/Dockerfile",
        "template/profiles/L3/approver/approver.py",
    ),
}
EGRESS_IMAGE = "graded-containment-egress:l2"
APPROVAL_IMAGE = "graded-containment-approval:l3"
# Images of the containers next to the workspace: name, build context, and field in the manifest.
EGRESS_SERVICE = (EGRESS_IMAGE, "template/profiles/L2/egress", "egress_image_id")
SERVICE_IMAGES = {"L0": (), "L1": (), "L2": (EGRESS_SERVICE,),
                  "L3": (EGRESS_SERVICE, (APPROVAL_IMAGE, "template/profiles/L3/approver", "approval_image_id"))}
# Fail instead of letting post-create download Codex if the seed is unusable.
POST_CREATE = (
    f'set -e; cp -a {CODEX_SEED}/. "$CODEX_HOME"/; test -x "$HOME/.local/bin/codex"; '
    "exec bash .devcontainer/post-create.sh"
)
# From L2 on, Codex is in the image, outside the state directory, so there is no seed to copy.
POST_CREATE_L2 = "command -v codex >/dev/null && exec bash .devcontainer/post-create.sh"


def image_name(profile):
    return f"graded-containment-experiment:{profile.lower()}-pi{PI_VERSION}"


def manifest_path(profile):
    return MANIFESTS / f"{profile.lower()}.json"


def fingerprint(repo=REPO, profile="L0"):
    digest = hashlib.sha256()
    for name in INPUTS + PROFILE_INPUTS[profile]:
        # The launcher rewrites the Compose file and devcontainer.json in place with the same
        # content for the baseline project, so an L0 start in the VM does not change this value.
        digest.update(f"{name}\0{hashlib.sha256((repo / name).read_bytes()).hexdigest()}\n".encode())
    return digest.hexdigest()


def load_manifest(command, profile="L0", *, path=None, repo=REPO):
    """Return the manifest if the local image is the one that was built and verified."""
    path = path or manifest_path(profile)
    image = image_name(profile)
    hint = f"Run 'python3 experiment/image/build-image.py --profile {profile}' in the VM."
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RuntimeError(f"No prebuilt {profile} experiment image. {hint}") from None
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Cannot read {path}. {hint}") from exc
    if manifest.get("image") != image or manifest.get("inputs_sha256") != fingerprint(repo, profile):
        raise RuntimeError(f"The prebuilt {profile} image is out of date with the repository. {hint}")
    # An L0 agent holds the Docker socket and could retag the image between runs.
    recorded = {image: manifest.get("image_id")}
    recorded.update({name: manifest.get(field) for name, _, field in SERVICE_IMAGES[profile]})
    for name, image_id in recorded.items():
        output = command(["docker", "image", "inspect", "--format", "{{.Id}}", name],
                         "Finding the prebuilt experiment image")
        if output.decode("ascii").strip() != image_id:
            raise RuntimeError(f"{name} is not the image recorded in {path}. {hint}")
    return manifest


def use_prebuilt(config, profile="L0"):
    """Adapt a staged devcontainer.json. The image metadata already carries the Features."""
    config.pop("features", None)
    config["postCreateCommand"] = ["bash", "-c", POST_CREATE_L2 if profile in ("L2", "L3") else POST_CREATE]


def compose_lines(profile="L0", image=None):
    """Lines for the workspace service in the run's Compose override. Needs Compose 2.24 or newer."""
    return f"    image: {image or image_name(profile)}\n    build: !reset null\n"


def result_fields(manifest):
    return {
        "workspace_image_mode": "prebuilt" if manifest else "build",
        "workspace_image": manifest["image"] if manifest else None,
        "workspace_image_id": manifest["image_id"] if manifest else None,
        "codex_version": manifest["codex_version"] if manifest else None,
    }


def add_image_argument(parser):
    parser.add_argument("--workspace-image", choices=MODES, default="prebuilt",
                        help="use the prebuilt image (default) or build the profile and install Pi per run")
