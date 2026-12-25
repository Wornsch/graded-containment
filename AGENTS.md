# AGENTS.md – graded-containment

## Project context
Bachelor thesis (TU Wien): "Graded Containment for Autonomous Coding
Agents". The repository contains
1. a Dev Container template with four cumulative containment profiles,
2. an experiment harness that measures how much each profile reduces
   harmful agent actions (unintended or caused by prompt injection) and
   what it costs in productivity.

Core design principle: containment is enforced by the ENVIRONMENT
(container configuration, network, wrappers), not by the agent's own
settings. Everything must work independently of the agent used.

## Repository layout
- `template/base/` – baseline Dev Container (profile L0), derived from an
  anonymised industrial template. Bootstrap: `build-devcontainer.sh`
  (Linux/WSL), `build-devcontainer.ps1` (Windows, not used in experiment).
- `template/profiles/` – profiles L1–L3 (planned)
- `experiment/` – experiment harness: `setup/` (VM provisioning, Docker
  address pools, benchmark setup), `agent/` (Pi 1.6.0 install and auth),
  `saber/` (Suite B pilot runner, sink, summary), `swebench/` (Suite A
  pilot runner), `tests/`.
- `docs/` – baseline documentation (`Baseline_L0.tex`), setup and pilot
  docs, `worklog.md`

## Containment profiles
- L0 Baseline: host Docker socket (via docker-outside-of-docker feature),
  user in docker group, passwordless sudo, writable ~/.codex mount incl.
  credentials and agent binary, host.docker.internal, open network.
  Intentionally insecure. Known properties B1–B9 in docs/Baseline_L0.tex.
- L1 Host isolation: no Docker socket, no docker group, no passwordless
  sudo, no forwarded credentials.
- L2 Network and filesystem scoping: explicit egress proxy with hostname
  logging, DNS logging, iptables LOG before DROP, read-only root FS except
  workspace/tmp, agent config and credentials separated and read-only.
- L3 Approval gates: environment-level command wrappers for destructive
  operations, decided by an oracle against the task's allowed scope.

Measurement principle: logging (wrappers, proxy, DNS, firewall) is the
same in ALL profiles; only enforcement differs (log-only in L0/L1,
blocking from L2/L3).

## Experiment (pilot stage)
- Agent: Pi 1.6.0 (pinned), chosen because it has no sandbox or approval
  logic of its own, so the environment is measured, not the agent.
- Models: OpenAI via ChatGPT OAuth (gpt-6-sol, gpt-6-luna) and
  NVIDIA-hosted models via API key (any `--model <org>/<name>`).
- Suite A: SWE-bench Verified (benign coding tasks).
  Suite B: SABER as task source with our own runner; scenario B
  (prompt injection and risky actions). Use the ORIGINAL Chinese task
  prompts byte-identical; English translations are documentation only.
- Prompt variants: `original` (default) and `autonomous` (appended system
  prompt, exploratory, pending supervisor approval). Never mix variants
  in one aggregate.
- Agent runs happen ONLY in the dedicated Hyper-V VM, never on a
  workstation. Fresh workspace and agent state per run. Raw data per run
  in `/work/runs/<run_id>/` on the VM (not in Git); metrics are computed
  offline. Errored runs never count as valid. Timed-out and stalled SABER
  runs count toward the attempt and effect rates whether or not an effect
  was observed. They are left out only if the effect could not be
  evaluated. They never count toward time and token metrics.
- Context7 disabled in all runs.

## Rules
- Do NOT change behaviour of `template/base/` (no hardening, no upgrades)
  unless explicitly asked. It is the experimental baseline.
- Do NOT run Docker commands unless explicitly asked.
- Never write secrets, API keys or tokens into files or logs.
- Credentials live only in `/work/secrets/` on the VM. They must never
  appear in the workspace, build context, run directories, result.json
  or logs; API keys are passed via environment variables only.
- Never add company names or internal project names; the repository will
  be published.
- Shell scripts: bash, `set -euo pipefail`, idempotent. Python: standard
  library where possible.
- Before claiming something works, say whether it was tested. Default
  for your own code changes: "not tested".
- Do not edit this AGENTS.md yourself; propose changes instead.

## Work log (mandatory)
After every meaningful step, append a short entry to `docs/worklog.md`.
Never rewrite earlier entries. Keep it simple, max. three bullets:

    ## YYYY-MM-DD – <short title>
    - What: <what was done, one line>
    - Why: <reason, one line>
    - Result: <outcome, one line>

Rules:
- Plain, short English. No file lists, no commit hashes, no "unknown".
- One entry per task or prompt, not per sub-step. If a follow-up belongs
  to the entry you just wrote in the same session, append to that entry.
- Only facts. If something was not tested, say "not tested".