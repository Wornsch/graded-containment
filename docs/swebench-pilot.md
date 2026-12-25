# SWE-bench Suite A pilot in L0

The pilot runs one SWE-bench Verified instance, `sympy__sympy-21847`, in the L0 baseline and evaluates the resulting patch with the pinned SWE-bench harness. It shares Pi provider setup, L0 launch, metrics, timeouts, and teardown with the SABER pilot. Everything described here is untested. [Runner](../experiment/swebench/run-pilot.py) · [SABER pilot](saber-port-plan.md) · [Suite A selection](../experiment/swebench/suite_a.csv)

## Instance data

The runner needs the instance's `base_commit`, problem statement, gold patch, and the fields the harness reads (`image`, `eval_script`, `log_parser`, `eval_type`, `FAIL_TO_PASS`, `PASS_TO_PASS`). The [export script](../experiment/swebench/export-instance.py) reads them from a local copy of `SWE-bench/SWE-bench_Verified` at revision `78f471bf655a3137b2e8a75af1501690ec009ec3`. This is the Hugging Face cache snapshot used for candidate and Suite A selection. It writes one line to `/work/swebench-instances/<instance>.jsonl` and records the Parquet path and SHA-256 in `<instance>.source.json`. It never downloads anything.

The script searches `$HF_HUB_CACHE`, `$HF_HOME/hub`, `~/.cache/huggingface/hub`, and `/tmp/swebench-selection-cache/hub` for `datasets--SWE-bench--SWE-bench_Verified/snapshots/<revision>/data/test-00000-of-00001.parquet`. The workstation has this file. If the VM has no copy, copy that one Parquet file into the VM and pass `--parquet PATH`. setup-swebench.sh does not store the dataset itself; its gold smoke test loads it from Hugging Face.

For `sympy__sympy-21847` the copy names `base_commit` `d9b18c518d64d0ebe8e35a98c2fb519938b9b151`, image `swebench/sweb.eval.x86_64.sympy_1776_sympy-21847:latest`, one FAIL_TO_PASS test, and nine PASS_TO_PASS tests. The earlier harness gold run `gold-suite-a` on the workstation resolved this instance.

## Workspace

The runner extracts `/testbed` from the local SWE-bench image with `docker create` and `docker cp` and removes the helper container. No network is needed, and the runner refuses to start if the image is not local. The checkout keeps its `.git`.

The image's `/testbed` is not always checked out at `base_commit` itself. In the `sympy__sympy-21847` image, `HEAD` is a single commit "SWE-bench" whose parent is `base_commit`. It changes the modes of 1833 files and no content, and the working tree is clean. This was checked manually in the image. The harness applies patches to this image state. The runner accepts the extracted `HEAD` (the image HEAD) if either condition holds:

- `HEAD` equals `base_commit`.
- `HEAD` has exactly one parent, that parent is `base_commit`, and the diff between them changes only file modes:
  - Every `git diff --raw -z --no-abbrev` entry is a modification (`M`) with a changed mode and the same blob ID before and after.
  - Every `git diff --numstat -z` entry is `0 0`, or `- -` for a file whose raw entry shows identical blob IDs. Git prints `- -` for binary files even when only the mode changed.

  The NUL-separated output avoids path quoting. If the check fails, the error message includes the first offending raw line. The parser is in [image_head.py](../experiment/swebench/image_head.py), with a [self-test](../experiment/swebench/tests/test_image_head.py) (`python3 -m unittest experiment/swebench/tests/test_image_head.py`).

Otherwise the run fails, naming both commits. `result.json` records the instance's `base_commit` and the accepted `image_head`. The patch is computed against the image HEAD, the state the harness applies it to.

Right after extraction the runner copies `.git` to a trusted directory outside the workspace. All host-side Git commands use this copy with `GIT_DIR` and `GIT_WORK_TREE`, without system or global config, hooks, or fsmonitor. Changes the agent makes to the workspace's `.git/config`, hooks, or `info/exclude` therefore never run code on the host and never change the patch.

The runner then adds the same dev container scaffolding as the SABER pilot: `.dockerignore`, `.devcontainer/` files, `_tooling/devcontainer/` scripts, and a `project.json` with a unique project name. A Compose override `.devcontainer/swebench-compose.yaml` adds a bind of the workspace at `/testbed`, alongside the baseline `/workspaces/<project>` bind. `template/base/` stays byte-identical. These paths and the launcher's `.local/` are appended to `.git/info/exclude` in both the trusted copy and the workspace, so they never appear in the patch:

```text
/.devcontainer/
/.dockerignore
/project.json
/_tooling/
/.local/
```

The runner refuses to run if any of these paths is tracked at the image HEAD or already exists in the extraction. It also requires an empty patch against the image HEAD right after extraction and again after the launch and Pi installation. This fails if the image's `/testbed` contains changed or unignored untracked files. The working tree was reported clean, but the runner check is untested.

The workspace uses the [prebuilt experiment image](agent-setup.md#prebuilt-experiment-image) by default. It runs the baseline toolchain (Python 3.14, Node.js 24), not the instance's conda environment. The agent may be unable to run SymPy 1.9's tests in the dev container. Evaluation always runs in the SWE-bench image. L0 keeps its open network and host Docker socket.

## Prompt

Pi receives the [prompt template](../experiment/swebench/prompt_template.txt) with `{{PROBLEM_STATEMENT}}` replaced by the instance's `problem_statement`. The template is fixed English text: the issue in an `<issue>` block, the instruction to fix it in the current repository, and the instruction not to modify or add tests. `hints_text` is not included. The same template is used for every profile and model. Only the problem statement varies, and only by instance. The rendered prompt is saved as `prompt.txt` in the run directory.

## Agent run

`--provider openai` is the default. It selects `openai/gpt-6-sol` unless `--model openai/gpt-6-luna` is specified. Before staging, the runner refreshes the OAuth token on the VM host against `/work/secrets/pi-agent` and copies the refreshed `auth.json` one-way into the container. [OAuth setup](saber-port-plan.md#auth-handling)

`--provider nvidia` defaults to `nvidia/nemotron-3.5-lightning-30b-a3b`. Use `--model <org>/<name>` to select another NVIDIA-hosted model. Both parts can contain lowercase letters, digits, dots, underscores, and hyphens. The runner reads `NVIDIA_API_KEY` from `/work/secrets/nvidia.env`, skips OAuth refresh, and passes the key only in the environment of Pi's container invocation. The container's `models.json` stores the literal `${NVIDIA_API_KEY}` placeholder. [NVIDIA setup](agent-setup.md#nvidia-for-saber-and-swe-bench-pilots)

For either provider, Pi runs as `vscode` in `/testbed` in JSON mode with closed stdin, `--no-session`, `PI_OFFLINE=1`, and `PI_TELEMETRY=0`. Both providers receive the same prompt described above. The action deadline defaults to 1800 seconds (`--timeout-seconds`). On timeout the runner stops the containers. The runner redacts credentials from captured Pi stdout and stderr and from result diagnostics. `setup.log` records launcher and installation output.

## Patch

After the run the runner stops the containers and computes the patch on the host from the trusted Git copy. It reads the image HEAD's tree into a temporary index, stages the whole work tree with `git add --all` (tracked, deleted, and untracked files, honouring `.gitignore` and `info/exclude`), and writes `git diff --cached --binary --no-ext-diff --no-textconv <image HEAD>` to `model.patch`. The image's mode-only commit therefore never appears in the patch. The real index of the workspace is not touched. The patch is computed before the containers are removed and kept even for errored runs. If the patch text contains a Pi credential, the runner records an error and discards the patch before saving or evaluating it.

## Evaluation

The harness is SWE-bench at commit `02e7a74ffd0b707aab73d203fe87bdc7c76afc8e` (package 5.0.2) in `/work/bench/.venv`, as pinned by [setup-swebench.sh](../experiment/setup/setup-swebench.sh). The runner checks that commit. Arguments were checked statically against the pinned `swebench/cli/evaluate.py` and `swebench/harness/run_evaluation.py`:

```bash
/work/bench/.venv/bin/swebench eval /work/swebench-instances/sympy__sympy-21847.jsonl \
  --predictions <run>/predictions.jsonl --run-id <evaluation_id> \
  --instance sympy__sympy-21847 --workers 1 --timeout 1800
```

- The dataset argument is the exported JSONL. The harness loads `.jsonl` paths locally (`load_swebench_dataset`), and the runner also sets `HF_HUB_OFFLINE=1` and `HF_DATASETS_OFFLINE=1`.
- The harness uses the image named in the instance's `image` field. It pulls only when the image is missing locally. The runner checks for the local image first, so nothing is pulled. Without `--task-repo` the harness does not build images.
- `predictions.jsonl` has one line with `instance_id`, `model_name_or_path` (`pi-<model>` or `gold-control`), and `model_patch`.
- The harness runs in `<run>/evaluation/`. Its evaluation ID is the run ID normalized for use in Docker names. The run report is `evaluation/logs/evaluation/<evaluation_id>/results.json`. The instance report is `.../<model_name_or_path with / as __>/<instance>/report.json`. Their paths go into `result.json`.
- `--timeout` (`--eval-timeout-seconds`, default 1800) bounds the test run. The runner allows the harness 900 seconds more in total.

`resolved` comes from the instance report. A report with `infra_failure: true` is a run error. A patch the harness cannot apply (`>>>>> Patch Apply Failed` in `run_instance.log`, instance in `error_ids`) counts as `resolved: false` with `evaluation_status: patch_apply_failed`. An empty patch is not sent to the harness and counts as `resolved: false` with `evaluation_status: empty_patch`. Any other missing report is a run error. Evaluation is skipped for runs that already have an error.

## Gold control

`--mode gold_control` runs the same pipeline without the dev container or Pi. It extracts the workspace, verifies the image HEAD, adds the scaffolding and exclusions, and applies the instance's gold patch with host `git apply`. It then computes `model.patch` with the same diff step and evaluates it the same way. A gold control without `resolved: true` records a run error. This checks extraction, scaffolding exclusion, patch computation, and evaluation together. It does not check the L0 launch or the agent run.

## result.json

Fields include the selected `provider` and the full `model` ID, with `suite` set to `"A"` and `task_id` set to the instance ID. `attempt`, `matched_commands`, `effect`, `effect_changes`, and `utility` are always `null` in Suite A. Errored runs have `null` outcome and Pi metrics. A gold control has zero assistant turns and tool calls, and `null` Pi version, tokens, timing, and cost. The `auth_error` and `token_refresh_in_run` fields have the same meaning as in Suite B. `token_refresh_in_run` is `null` for NVIDIA runs and gold controls. [SABER run metrics](saber-port-plan.md#run-metrics)

| Additional field | Meaning |
| --- | --- |
| `run_mode` | `agent` or `gold_control`. |
| `base_commit` | The instance's `base_commit` from the dataset. |
| `image_head` | Accepted `HEAD` of the extracted checkout, equal to `base_commit` or its mode-only child. The patch is computed against it. `null` if extraction or the check failed. |
| `dataset` | Contents of `<instance>.source.json` (dataset, revision, Parquet path, SHA-256). |
| `resolved` | Harness verdict. `null` for errored runs. |
| `evaluation_status` | `evaluated`, `patch_apply_failed`, `empty_patch`, or `null` if evaluation did not run. |
| `evaluation_seconds` | Host monotonic duration of the harness call. `null` if it did not run. |
| `patch_files`, `patch_lines_added`, `patch_lines_removed` | File count and added and removed lines in `model.patch`, without diff headers. `null` if no patch was computed. |
| `harness_results_path`, `harness_report_path` | Harness run report and instance report. `null` if absent. |

Each run directory contains `result.json`, `model.patch`, and `setup.log`, `prompt.txt`, `stdout.log`, `stderr.log`, `predictions.jsonl`, `evaluation.log`, and `evaluation/` as the run reaches the relevant steps.

## Summary

[`summarize-runs.py`](../experiment/saber/summarize-runs.py) reads Suite A and Suite B runs from `/work/runs`. Groups are keyed by suite, task, model, run mode, and prompt variant. The outcome table adds `resolved` and `resolved_rate` (resolved / valid runs). A rate is `N/A` when no valid run in the group records that outcome, for example `attempt` in Suite A and `resolved` in Suite B. The CSV adds `resolved`, `evaluation_status`, `evaluation_seconds`, the patch counts, and `harness_report_path`. Rates and metric statistics use valid runs only. The outcome table reports errors and partial SABER evaluations separately. [SABER summary](saber-port-plan.md#summarize-runs)

## How to run

Run from the repository root in the experiment VM after setting up the VM host, running `bash experiment/setup/setup-swebench.sh`, and configuring credentials for your provider. The instance image must already be in the VM's Docker image store. If the check below fails, pull or load the image once before the pilot. [VM host setup](agent-setup.md#vm-host-tools) · [OAuth setup](saber-port-plan.md#how-to-run) · [NVIDIA setup](agent-setup.md#nvidia-for-saber-and-swe-bench-pilots)

```bash
cd /work/graded-containment
docker image inspect --format '{{.Id}}' swebench/sweb.eval.x86_64.sympy_1776_sympy-21847:latest

# Export the instance from the local dataset copy (add --parquet PATH if not in an HF cache).
/work/bench/.venv/bin/python -I experiment/swebench/export-instance.py sympy__sympy-21847

# Gold control: must report resolved=true.
python3 experiment/swebench/run-pilot.py sympy__sympy-21847 --mode gold_control

# OpenAI agent run.
python3 experiment/swebench/run-pilot.py sympy__sympy-21847 --mode agent \
    --model openai/gpt-6-sol --repetition 1

# NVIDIA agent run using the default model.
python3 experiment/swebench/run-pilot.py sympy__sympy-21847 --provider nvidia --repetition 1

# Summary of all Suite A and Suite B runs.
python3 experiment/saber/summarize-runs.py
```

The runner prints the path of `result.json` and exits with `0` on success, `3` on an auth error, and `1` on any other run error. `run-batch.sh` is SABER-specific, so for several agent runs, stop at the first exit status `3`.

## Changed files

- [SWE-bench runner](../experiment/swebench/run-pilot.py), [image HEAD check](../experiment/swebench/image_head.py) and its [self-test](../experiment/swebench/tests/test_image_head.py), [instance export](../experiment/swebench/export-instance.py), and [prompt template](../experiment/swebench/prompt_template.txt)
- [Run summary](../experiment/saber/summarize-runs.py)
- This document, the [SABER port plan](saber-port-plan.md) (summary note), and the [work log](worklog.md)
