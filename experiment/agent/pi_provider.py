"""Provider selection and credentials for the Pi pilot runners."""

import json
import os
from pathlib import Path
import re
import shlex

from experiment.agent import pi_auth


DEFAULT_MODEL = "openai/gpt-6-sol"
OPENAI_MODELS = (DEFAULT_MODEL, "openai/gpt-6-luna")
NVIDIA_ENV = Path("/work/secrets/nvidia.env")
NVIDIA_API_KEY = "NVIDIA_API_KEY"
DEFAULT_NVIDIA_MODEL = "nvidia/nemotron-3.5-lightning-30b-a3b"
NVIDIA_MODEL_ID = re.compile(r"[a-z0-9._-]+/[a-z0-9._-]+")
NVIDIA_MODEL_SETTINGS = {
    DEFAULT_NVIDIA_MODEL: {"reasoning": True, "contextWindow": 262_144},
    "nvidia/nemotron-3.5-bolt-e4b": {"reasoning": True, "contextWindow": 65_536},
}
PROVIDER_DEFAULTS = {"openai": DEFAULT_MODEL, "nvidia": DEFAULT_NVIDIA_MODEL}
PI_AGENT_DIR = "/home/vscode/.pi/agent"
# Keep the OAuth token valid beyond the action deadline to cover setup and
# teardown and stay above Pi's five-minute in-run refresh threshold.
TOKEN_MARGIN_SECONDS = 1800


def add_provider_arguments(parser):
    parser.add_argument("--provider", choices=PROVIDER_DEFAULTS, default="openai")
    parser.add_argument(
        "--model",
        help=(
            f"OpenAI models are {', '.join(OPENAI_MODELS)} (default {DEFAULT_MODEL}). "
            f"NVIDIA IDs use <org>/<name> with [a-z0-9._-] (default {DEFAULT_NVIDIA_MODEL})."
        ),
    )


def resolve_model(provider, model):
    if provider not in PROVIDER_DEFAULTS:
        raise ValueError(f"Unsupported Pi provider: {provider}")
    if model is None:
        return PROVIDER_DEFAULTS[provider]
    if provider == "nvidia" and not NVIDIA_MODEL_ID.fullmatch(model):
        raise ValueError("--model for --provider nvidia must have the form <org>/<name> using [a-z0-9._-]")
    if provider == "openai" and model not in OPENAI_MODELS:
        raise ValueError(f"--model for --provider openai must be one of {', '.join(OPENAI_MODELS)}")
    return model


def read_nvidia_api_key(path):
    # Parse the assignment as data so no shell executes or traces it.
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        raise pi_auth.AuthError(f"Cannot read NVIDIA_API_KEY from {path}") from None

    for line in lines:
        match = re.fullmatch(r"\s*(?:export[ \t]+)?NVIDIA_API_KEY[ \t]*=(.*)", line)
        if match is None:
            continue
        try:
            values = shlex.split(match[1], comments=True)
        except ValueError:
            values = []
        if len(values) == 1 and values[0] and not any(c.isspace() or c == "\0" for c in values[0]):
            return values[0]
        raise pi_auth.AuthError(f"Invalid NVIDIA_API_KEY assignment in {path}")
    raise pi_auth.AuthError(f"NVIDIA_API_KEY is missing from {path}")


def provision_pi_file(command, container, source, description):
    root = ["docker", "exec", "--user", "root", container]
    command([*root, "install", "-d", "-m", "700", "-o", "vscode", "-g", "vscode",
             "/home/vscode/.pi", PI_AGENT_DIR], "Creating the Pi agent directory")
    target = f"{PI_AGENT_DIR}/{source.name}"
    command(["docker", "cp", str(source), f"{container}:{target}"], f"Copying {description}")
    command([*root, "chown", "vscode:vscode", target], f"Setting ownership for {description}")
    command([*root, "chmod", "600", target], f"Setting permissions for {description}")


class PiProvider:
    """Prepare host credentials and configure one Pi process in the workspace."""

    def __init__(self, provider, model):
        self.provider = provider
        self.model = model
        self.exec_env = None
        self._auth_path = None
        self._redact = str

    def prepare(self, timeout, *, forbidden_roots):
        if self.provider == "nvidia":
            api_key = read_nvidia_api_key(NVIDIA_ENV)
            self._redact = pi_auth.redact_values({api_key})
            self.exec_env = {**os.environ, NVIDIA_API_KEY: api_key}
        else:
            # Refresh on the trusted host so the copy outlives the run.
            agent_dir = pi_auth.ensure_agent_dir(forbidden_roots=forbidden_roots)
            pi_auth.refresh(agent_dir, self.provider, timeout + TOKEN_MARGIN_SECONDS)
            self._auth_path = agent_dir / "auth.json"

    def provision(self, command, container, scratch):
        if self.provider == "nvidia":
            source = scratch / "models.json"
            nvidia = {
                "baseUrl": "https://integrate.api.nvidia.com/v1",
                "api": "openai-completions",
                "apiKey": "${NVIDIA_API_KEY}",
                "models": [{"id": self.model, **NVIDIA_MODEL_SETTINGS.get(self.model, {})}],
            }
            config = {"providers": {"nvidia": nvidia}}
            source.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            provision_pi_file(command, container, source, "Pi models.json")
        else:
            self._redact = pi_auth.redactor(self._auth_path)
            # One-way copy of the host-refreshed credential.
            provision_pi_file(command, container, self._auth_path, "Pi credentials")

    def docker_exec_options(self):
        # Docker takes the value from exec_env for this invocation.
        return ["--env", NVIDIA_API_KEY] if self.provider == "nvidia" else []

    def model_args(self):
        args = ["--model", self.model]
        if self.provider == "nvidia":
            args += ["--provider", self.provider]
        return args

    def redact(self, value):
        return self._redact(value)
