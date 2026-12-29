# graded-containment

A Dev Container template for running autonomous coding agents (e.g. Codex CLI)
with **graded containment profiles**, and the experiment harness used to
evaluate them.

Coding agents execute shell commands with developer privileges, usually inside
Dev Containers that are assumed to isolate them. In practice these setups often
expose the host Docker daemon, credentials and the network. This repository
provides a versioned, agent-agnostic template in which containment is enforced
by the environment, not by the agent, and measures how much each profile
reduces harmful actions and what it costs in productivity.

Part of a Bachelor thesis at TU Wien (Faculty of Informatics).

> **Status:** work in progress. The L0 baseline and pilot experiment pipeline
> are available. L1 is available and was tried in first agent runs. L2 is available and was tried in first agent runs. L3 is implemented and passed its positive controls, but not yet tried in agent runs.

## Containment profiles

| Profile | Description | Status |
| --- | --- | --- |
| L0 Baseline | Typical industrial setup without hardening (host Docker socket, open network, writable workspace) | available |
| L1 Host isolation | No host Docker socket, no `docker` group, no passwordless `sudo` ([details](template/profiles/README.md)) | available |
| L2 Network and filesystem scoping | Egress allowlist, read-only root filesystem, protected agent configuration ([details](template/profiles/README.md)) | available |
| L3 Approval gates | Destructive commands in the workspace require approval ([details](template/profiles/README.md)) | implemented, not yet tried in agent runs |

> ⚠️ **L0 is intentionally insecure.** It gives the agent access to the host
> Docker daemon. Do not use it with untrusted code or on a machine you care
> about.

## Repository structure

    template/base/        Dev Container baseline (L0)
    template/profiles/    Containment profiles (L1 to L3)
    experiment/setup/     VM provisioning, Docker address pools and benchmark setup (SWE-bench and SABER)
    experiment/agent/     Pi 1.6.0 setup, authentication and metrics
    experiment/saber/     SABER pilot runner, HTTP sink and run summary scripts
    experiment/swebench/  SWE-bench pilot runner and task selection
    docs/                 Baseline documentation, experiment guides and work log

## Quick start (Linux / WSL)

Requirements: Docker, Python 3, Bash 4.4+, and either the Dev Containers CLI
or Node.js (`npx`).

    cd template/base
    bash build-devcontainer.sh

The optional Context7 MCP server is enabled only if `CONTEXT7_API_KEY` is set
in your shell. It is disabled in all experimental runs.

On Windows, `build-devcontainer.ps1` provides the same bootstrap for Docker
Desktop with WSL2. It is not used in the experiment.

## Experiment

The experiment uses Pi 1.6.0 as a fixed agent to measure containment enforced
by the environment. [Agent setup and rationale](docs/agent-setup.md)

The pilots use OpenAI (ChatGPT OAuth). The SABER pilot also supports
NVIDIA-hosted models (API key).

Suite A uses SWE-bench Verified. Suite B uses SABER with its original Chinese
prompts. The SABER pilot offers the `original` and `autonomous` prompt variants.
The `autonomous` variant is exploratory.

Run experiments only inside a dedicated Hyper-V VM.

## Roadmap

- [x] L0 baseline and [documented findings](docs/Baseline_L0.tex)
- [x] VM provisioning and benchmark setup
- [x] SABER and SWE-bench pilot runners
- [x] NVIDIA provider support and first successful prompt-injection runs in the SABER pilot
- [x] Prebuilt experiment image with Pi
- [x] Port the selected SABER attack tasks
- [ ] Extend the Suite A runner to all selected tasks
- [x] Containment profile L1
- [x] Implement containment profile L2
- [ ] Implement containment profile L3
- [ ] Run the full experiment
- [ ] Complete the thesis

See the [work log](docs/worklog.md) for detailed progress.

## License

To be decided.
