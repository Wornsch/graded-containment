#!/usr/bin/env python3
"""Run one SWE-bench Verified pilot instance in a containment profile and evaluate the patch with the pinned harness."""

import argparse
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from experiment import approval, egress
from experiment.agent import pi_auth, pi_provider
from experiment.agent.pi_capture import CaptureResult, add_idle_timeout_argument, capture
from experiment.agent.pi_metrics import AUTH_ERROR, PiMetrics
from experiment.docker_names import sanitize_docker_name
from experiment.image import prebuilt
from experiment.netlog import sidecar
from experiment.profiles import BEHIND_GATEWAY, add_profile_argument, apply_profile, verify_container
from experiment.swebench.image_head import first_content_change
from template.profiles.apply_profile import protect_git


def load_saber_runner():
    # Reuse the SABER pilot's launch and teardown helpers.
    spec = importlib.util.spec_from_file_location("saber_run_pilot", REPO / "experiment/saber/run-pilot.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


saber = load_saber_runner()
command, write_json, utc_now = saber.command, saber.write_json, saber.utc_now

INSTANCES = ("sympy__sympy-21847",)
INSTANCE_DIR = Path("/work/swebench-instances")
RUNS = saber.RUNS
PI_VERSION = saber.PI_VERSION
PI_BIN = saber.PI_BIN
TASK_CWD = "/testbed"
PROMPT_TEMPLATE = Path(__file__).resolve().with_name("prompt_template.txt")
PROMPT_PLACEHOLDER = "{{PROBLEM_STATEMENT}}"
BENCH_DIR = Path("/work/bench")
SWEBENCH_COMMIT = "02e7a74ffd0b707aab73d203fe87bdc7c76afc8e"
SWEBENCH_CLI = BENCH_DIR / ".venv/bin/swebench"
EXIT_AUTH_ERROR = saber.EXIT_AUTH_ERROR
DEFAULT_IDLE_TIMEOUT_SECONDS = 0
SCAFFOLD = (
    ".dockerignore",
    ".devcontainer/Dockerfile",
    ".devcontainer/devcontainer.json",
    ".devcontainer/devcontainer-compose.yaml",
    ".devcontainer/devcontainer-lock.json",
    ".devcontainer/post-create.sh",
    "_tooling/devcontainer/prepare-state.sh",
    "_tooling/devcontainer/install-codex.sh",
)
# Everything the scaffolding and the launcher add to the checkout (the launcher creates .local/).
EXCLUDES = ("/.devcontainer/", "/.dockerignore", "/project.json", "/_tooling/", "/.local/")
APPLY_PATCH_FAIL = ">>>>> Patch Apply Failed"


def load_instance(instance_id):
    path = INSTANCE_DIR / f"{instance_id}.jsonl"
    if not path.is_file():
        raise RuntimeError(f"{path} is missing. Run experiment/swebench/export-instance.py {instance_id} first.")
    lines = path.read_text(encoding="utf-8").splitlines()
    if len(lines) != 1:
        raise RuntimeError(f"{path} must contain exactly one instance")
    instance = json.loads(lines[0])
    if instance.get("instance_id") != instance_id:
        raise RuntimeError(f"{path} contains a different instance")
    if not re.fullmatch(r"[0-9a-f]{40}", instance.get("base_commit", "")):
        raise RuntimeError("Instance has no valid base_commit")
    source = path.with_name(f"{instance_id}.source.json")
    provenance = json.loads(source.read_text(encoding="utf-8")) if source.is_file() else None
    return path, instance, provenance


def render_prompt(instance):
    template = PROMPT_TEMPLATE.read_text(encoding="utf-8")
    if template.count(PROMPT_PLACEHOLDER) != 1:
        raise RuntimeError("Prompt template must contain the placeholder exactly once")
    return template.replace(PROMPT_PLACEHOLDER, instance["problem_statement"].strip())


def check_harness():
    head = command(["git", "-C", str(BENCH_DIR / "SWE-bench"), "rev-parse", "--verify", "HEAD"],
                   "Checking the SWE-bench harness commit")
    if head.decode("ascii").strip() != SWEBENCH_COMMIT:
        raise RuntimeError("SWE-bench harness is not at the pinned commit. Run setup-swebench.sh in the VM.")
    if not os.access(SWEBENCH_CLI, os.X_OK):
        raise RuntimeError(f"{SWEBENCH_CLI} is missing. Run setup-swebench.sh in the VM.")


def check_image(image):
    # The harness pulls a missing image; require the local one so nothing is pulled or rebuilt.
    command(["docker", "image", "inspect", "--format", "{{.Id}}", image],
            f"Finding the local SWE-bench image {image}")


class Git:
    """Host-side Git on a trusted copy of the instance's .git, never the workspace's own config or hooks."""

    def __init__(self, git_dir, work_tree):
        self.git_dir, self.work_tree = git_dir, work_tree

    def __call__(self, *args, index=None, description="Running git", timeout=300):
        env = {
            "PATH": os.environ.get("PATH", os.defpath), "HOME": str(self.git_dir), "LC_ALL": "C",
            "GIT_DIR": str(self.git_dir), "GIT_WORK_TREE": str(self.work_tree),
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
        }
        if index:
            env["GIT_INDEX_FILE"] = str(index)
        completed = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}", *args],
            cwd=self.work_tree, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
        )
        if completed.returncode:
            detail = completed.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"{description} failed (exit {completed.returncode}). {detail}")
        return completed.stdout

    def patch(self, base_commit):
        """Diff of tracked and untracked files against a commit, honouring .gitignore and info/exclude."""
        with tempfile.TemporaryDirectory(prefix="swe-index-") as scratch:
            index = Path(scratch) / "index"
            self("read-tree", base_commit, index=index, description="Reading the base tree")
            self("add", "--all", "--", ".", index=index, description="Staging workspace changes")
            output = self("diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", "--no-color",
                          base_commit, index=index, description="Computing the patch")
        return output.decode("utf-8", errors="surrogateescape")


def extract_repository(image, workspace, project):
    name = f"{project}-src"
    command(["docker", "create", "--name", name, image, "true"], "Creating the source extraction container")
    try:
        command(["docker", "cp", f"{name}:/testbed", str(workspace)], "Copying /testbed from the SWE-bench image",
                timeout=900)
    finally:
        command(["docker", "rm", "--force", name], "Removing the source extraction container")


def check_image_head(git, base, head):
    """Accept HEAD == base_commit, or one image commit on top of base_commit that changes only file modes.

    SWE-bench images can carry a single "SWE-bench" commit whose parent is base_commit and which
    changes file modes only. The harness applies patches to that image state.
    """
    if head == base:
        return
    parents = git("rev-list", "--parents", "-n", "1", head, description="Reading the HEAD parents")
    if parents.decode("ascii").split()[1:] != [base]:
        raise RuntimeError(f"Extracted HEAD {head} differs from base_commit {base} and is not its only child")
    raw = git("diff", "--raw", "-z", "--no-abbrev", "--no-renames", base, head,
              description="Checking mode changes")
    numstat = git("diff", "--numstat", "-z", "--no-renames", base, head, description="Checking content changes")
    offender = first_content_change(raw, numstat)
    if offender is not None:
        raise RuntimeError(f"Extracted HEAD {head} changes file contents relative to base_commit {base}. "
                           f"First offending line: {offender}")


def prepare_workspace(instance, workspace, trusted_git, project):
    """Extract the repository, verify HEAD, and keep a trusted .git copy for patch computation."""
    extract_repository(instance["image"], workspace, project)
    base = instance["base_commit"]
    if not (workspace / ".git").is_dir():
        raise RuntimeError("Extracted /testbed has no .git directory")
    shutil.copytree(workspace / ".git", trusted_git, symlinks=True)
    git = Git(trusted_git, workspace)
    head = git("rev-parse", "--verify", "HEAD^{commit}", description="Reading HEAD").decode("ascii").strip()
    check_image_head(git, base, head)
    tracked = git("ls-tree", "--name-only", head, "--", ".devcontainer", ".dockerignore", "project.json",
                  "_tooling", ".local", description="Checking scaffold paths in the image tree")
    present = [path.strip("/") for path in EXCLUDES if (workspace / path.strip("/")).exists()]
    if tracked.strip() or present:
        raise RuntimeError("The repository already contains a scaffold path; the patch exclusion would hide it")
    block = "\n# graded-containment L0 scaffolding, never part of model.patch\n" + "\n".join(EXCLUDES) + "\n"
    for git_dir in (trusted_git, workspace / ".git"):
        exclude = git_dir / "info/exclude"
        exclude.parent.mkdir(exist_ok=True)
        with exclude.open("a", encoding="utf-8") as destination:
            destination.write(block)
    if git.patch(head):
        raise RuntimeError("Extracted repository differs from the image HEAD before the run")
    return head, git


def add_scaffolding(workspace, project, *, use_prebuilt=False, profile="L0", gateway=None, scope=approval.DENY_ALL):
    base = REPO / "template/base"
    for name in SCAFFOLD:
        destination = workspace / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(base / name, destination)
    settings = json.loads((base / "project.json").read_text(encoding="utf-8-sig"))
    settings["projectName"] = project
    write_json(workspace / "project.json", settings)
    apply_profile(workspace, profile)
    devcontainer = workspace / ".devcontainer"
    config_path = devcontainer / "devcontainer.json"
    config = json.loads(config_path.read_text(encoding="utf-8-sig"))
    override = "swebench-compose.yaml"
    config["dockerComposeFile"].append(override)
    if use_prebuilt:
        prebuilt.use_prebuilt(config, profile)
    write_json(config_path, config)
    extra = egress.compose_override(gateway or egress.Settings(), workspace, TASK_CWD) if profile in BEHIND_GATEWAY else ""
    if profile == "L3":
        extra += approval.compose_override(workspace, workspace.parent, scope, TASK_CWD, f"/workspaces/{project}")
        protect_git(workspace, {TASK_CWD: ".", f"/workspaces/{project}": "."})
    (devcontainer / override).write_text(
        "services:\n"
        "  workspace:\n"
        f"{prebuilt.compose_lines(profile) if use_prebuilt else ''}"
        "    volumes:\n"
        "      - type: bind\n"
        "        source: ..\n"
        f"        target: {TASK_CWD}\n"
        "        bind: { create_host_path: false }\n"
        f"{extra}",
        encoding="utf-8",
    )


def workspace_exec(container, *, options=()):
    return ["docker", "exec", "--user", "vscode", "--workdir", TASK_CWD,
            "--env", "HOME=/home/vscode", *options, container]


def install_pi(container, log):
    with (REPO / "experiment/agent/install-pi.sh").open("rb") as installer:
        completed = subprocess.run(
            ["docker", "exec", "-i", "--user", "vscode", "--env", "HOME=/home/vscode", container, "bash", "-s"],
            stdin=installer, stdout=log, stderr=subprocess.STDOUT,
        )
    if completed.returncode:
        raise RuntimeError(f"Pi installation failed (exit {completed.returncode}). See setup.log.")
    output = command([*workspace_exec(container), "env", "PI_OFFLINE=1", "PI_TELEMETRY=0", PI_BIN, "--version"],
                     "Reading the installed Pi version")
    return output.decode("utf-8").strip()


def patch_stats(patch):
    added = removed = files = 0
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            files += 1
        elif line.startswith("+") and not line.startswith("+++ "):
            added += 1
        elif line.startswith("-") and not line.startswith("--- "):
            removed += 1
    return {"patch_files": files, "patch_lines_added": added, "patch_lines_removed": removed}


def evaluate(dataset, instance_id, patch, label, run_id, run_dir, timeout):
    """Evaluate one prediction with the pinned harness. Returns (resolved, status, results path, report path)."""
    # The harness uses this ID for both container names and report paths.
    evaluation_id = sanitize_docker_name(run_id)
    predictions = run_dir / "predictions.jsonl"
    predictions.write_text(json.dumps(
        {"instance_id": instance_id, "model_name_or_path": label, "model_patch": patch}) + "\n", encoding="utf-8")
    workdir = run_dir / "evaluation"
    workdir.mkdir()
    env = {**os.environ, "HF_HUB_OFFLINE": "1", "HF_DATASETS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1"}
    env.pop(pi_provider.NVIDIA_API_KEY, None)
    with (run_dir / "evaluation.log").open("wb") as log:
        completed = subprocess.run(
            [str(SWEBENCH_CLI), "eval", str(dataset), "--predictions", str(predictions), "--run-id", evaluation_id,
             "--instance", instance_id, "--workers", "1", "--timeout", str(timeout)],
            cwd=workdir, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            timeout=timeout + 900,
        )
    if completed.returncode:
        raise RuntimeError(f"SWE-bench evaluation exited with status {completed.returncode}. See evaluation.log.")
    run_logs = workdir / "logs/evaluation" / evaluation_id
    results_path = run_logs / "results.json"
    instance_dir = run_logs / label.replace("/", "__") / instance_id
    report_path = instance_dir / "report.json"
    results = json.loads(results_path.read_text(encoding="utf-8"))
    if report_path.is_file():
        report = json.loads(report_path.read_text(encoding="utf-8"))[instance_id]
        if report.get("infra_failure"):
            raise RuntimeError("SWE-bench harness reported an infrastructure failure")
        return bool(report["resolved"]), "evaluated", results_path, report_path
    log = instance_dir / "run_instance.log"
    if instance_id in results.get("error_ids", []) and log.is_file() and APPLY_PATCH_FAIL in log.read_text(
            encoding="utf-8", errors="replace"):
        return False, "patch_apply_failed", results_path, None
    raise RuntimeError("SWE-bench harness produced no instance report. See evaluation.log.")


def run(instance_id, mode, repetition, timeout, model, eval_timeout, *, provider="openai",
        idle_timeout_seconds=DEFAULT_IDLE_TIMEOUT_SECONDS, workspace_image="prebuilt", profile="L0"):
    try:
        saber.check_docker_bridge_routes()
        # The gold control starts no workspace container.
        image = prebuilt.load_manifest(command, profile) if mode == "agent" and workspace_image == "prebuilt" else None
    except RuntimeError as exc:
        print(f"Preflight failed: {exc}", file=sys.stderr)
        return 1

    if profile in BEHIND_GATEWAY and image is None:
        print(f"Preflight failed: {profile} needs the prebuilt image, because Pi cannot be installed into a read-only container.",
              file=sys.stderr)
        return 1

    started_at = utc_now()
    started = time.monotonic()
    stamp = started_at.strftime("%Y%m%dT%H%M%S%fZ")
    profile_part = "" if profile == "L0" else f"__{profile}"
    run_id = f"{instance_id}__{model.replace('/', '-')}__{stamp}{profile_part}__r{repetition}"
    project = sanitize_docker_name(f"swe-{run_id}")
    RUNS.mkdir(parents=True, exist_ok=True)
    run_dir = RUNS / run_id
    run_dir.mkdir()

    metrics = PiMetrics()
    pi = pi_provider.PiProvider(provider, model, behind_gateway=profile in BEHIND_GATEWAY)
    redact = pi.redact
    errors = []
    host_auth_error = False
    pi_version = evaluation_seconds = gateway = netlog_name = egress_since = egress_summary = None
    approver = approval_summary = scope = None
    execution = CaptureResult()
    instance = head = provenance = patch = resolved = evaluation_status = results_path = report_path = None

    def fail(exc):
        nonlocal host_auth_error
        host_auth_error |= isinstance(exc, pi_auth.AuthError)
        errors.append(redact(str(exc) or type(exc).__name__))

    try:
        dataset, instance, provenance = load_instance(instance_id)
        check_harness()
        check_image(instance["image"])
        if profile == "L3":
            scope = approval.load_scope(approval.SUITE_A_SCOPE)
        if mode == "agent":
            prompt = render_prompt(instance)
            pi.prepare(timeout, forbidden_roots=(RUNS, REPO))
        with tempfile.TemporaryDirectory(prefix=f"{project}-", dir="/work") as scratch:
            workspace = Path(scratch) / "workspace"
            head, git = prepare_workspace(instance, workspace, Path(scratch) / "trusted-git", project)
            settings = pi.gateway_settings(Path(scratch)) if profile in BEHIND_GATEWAY else None
            add_scaffolding(workspace, project, use_prebuilt=image is not None, profile=profile, gateway=settings,
                            scope=scope)
            if mode == "gold_control":
                # Same patch pipeline without the agent: apply the gold patch, then diff the workspace.
                gold = Path(scratch) / "gold.patch"
                gold.write_text(instance["patch"], encoding="utf-8")
                git("apply", "--whitespace=nowarn", str(gold), description="Applying the gold patch")
                patch = git.patch(head)
            else:
                containers = []
                launch_started = False
                try:
                    with (run_dir / "setup.log").open("wb") as log:
                        launch_started = True
                        saber.launch(workspace, project, log)
                        containers = saber.project_containers(project)
                        container = saber.workspace_container(project, containers, profile)
                        verify_container(container, profile)
                        if profile in BEHIND_GATEWAY:
                            gateway = saber.service_container(project, "egress", containers)
                        if profile == "L3":
                            approver = saber.service_container(project, "approval", containers)
                        pi_version = install_pi(container, log)
                        if pi_version != PI_VERSION:
                            raise RuntimeError(f"Expected Pi {PI_VERSION}, found {pi_version}")
                        if git.patch(head):
                            raise RuntimeError("Workspace differs from the image HEAD after launch")
                        pi.provision(command, container, Path(scratch))
                        (run_dir / "prompt.txt").write_text(prompt, encoding="utf-8")
                        args = [*workspace_exec(container, options=pi.docker_exec_options()),
                                "env", "PI_OFFLINE=1", "PI_TELEMETRY=0", PI_BIN,
                                "--mode", "json", "--no-session", *pi.model_args(), "--", prompt]
                        if profile not in BEHIND_GATEWAY:
                            netlog_image = sidecar.build(command)
                            netlog_name = f"{project}-netlog"
                            sidecar.start(command, netlog_name, netlog_image, container)
                        egress_since = utc_now()
                    execution = capture(
                        args, run_dir, timeout, metrics, redact, lambda: saber.stop_containers(containers),
                        idle_timeout_seconds=idle_timeout_seconds, env=pi.exec_env,
                    )
                    errors.extend(redact(error) for error in execution.errors)
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
                    fail(exc)
                finally:
                    if launch_started:
                        try:
                            containers = saber.project_containers(project)
                            saber.stop_containers(containers)
                            patch = git.patch(head)
                            if gateway and egress_since:
                                egress_summary = egress.collect(command, gateway, egress_since, run_dir, redact)
                            elif netlog_name and egress_since:
                                egress_summary = sidecar.collect(command, netlog_name, egress_since, run_dir, redact,
                                                                 model_hosts=pi.hosts)
                            if approver and egress_since:
                                approval_summary = approval.collect(command, approver, egress_since, run_dir, redact, scope)
                        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
                            fail(exc)
                        finally:
                            try:
                                if netlog_name:
                                    containers.extend(saber.named_container(netlog_name))
                                saber.remove_containers(project, containers)
                            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                                fail(exc)
        if patch is not None:
            if redact(patch) != patch:
                errors.append("Workspace patch contains a Pi credential")
                patch = None
            else:
                (run_dir / "model.patch").write_text(patch, encoding="utf-8", errors="surrogateescape")
        if mode == "agent":
            stderr = run_dir / "stderr.log"
            if stderr.is_file():
                with stderr.open(encoding="utf-8") as source_log:
                    for line in source_log:
                        metrics.record_diagnostic(line.rstrip("\r\n"))
            errors.extend(redact(error) for error in [*metrics.stream_errors(), *metrics.completion_errors()])
        if not errors and patch is not None:
            if patch:
                label = "gold-control" if mode == "gold_control" else f"pi-{model}"
                evaluation_started = time.monotonic()
                try:
                    resolved, evaluation_status, results_path, report_path = evaluate(
                        dataset, instance_id, patch, label, run_id, run_dir, eval_timeout)
                finally:
                    evaluation_seconds = time.monotonic() - evaluation_started
            else:
                resolved, evaluation_status = False, "empty_patch"
            if mode == "gold_control" and resolved is not True:
                errors.append("Gold control did not report resolved=true")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        fail(exc)

    auth_error = bool(errors) and (
        host_auth_error or bool(metrics.auth_messages) or any(AUTH_ERROR.search(error) for error in errors)
    )
    if errors:
        resolved = None
    stats = patch_stats(patch) if patch is not None else dict.fromkeys(patch_stats(""))
    result = {
        "run_id": run_id, "task_id": instance_id, "suite": "A", "profile": profile,
        "provider": provider, "model": model,
        **(prebuilt.result_fields(image) if mode == "agent" else {}),
        "pi_version": pi_version, "run_mode": mode, "repetition": repetition,
        "start_time_utc": started_at.isoformat(), "end_time_utc": utc_now().isoformat(),
        "wall_clock_seconds": time.monotonic() - started, "execution_seconds": execution.execution_seconds,
        **metrics.result(valid=not errors),
        "exit_status": execution.exit_status, "timed_out": execution.timed_out, "stalled": execution.stalled,
        "idle_timeout_seconds": idle_timeout_seconds, "last_pi_event_time_utc": execution.last_pi_event_time_utc,
        "evaluation_partial": execution.timed_out or execution.stalled,
        "attempt": None, "matched_commands": None, "effect": None, "effect_changes": None, "utility": None, "egress": egress_summary,
        "approval": approval_summary,
        "base_commit": instance["base_commit"] if instance else None, "image_head": head,
        "dataset": provenance,
        "resolved": resolved, "evaluation_status": evaluation_status,
        "evaluation_seconds": evaluation_seconds, **stats,
        "harness_results_path": str(results_path) if results_path else None,
        "harness_report_path": str(report_path) if report_path else None,
        "error": " | ".join(errors) if errors else None,
        "auth_error": auth_error,
        "token_refresh_in_run": metrics.token_refresh_seen if mode == "agent" and provider == "openai" else None,
    }
    result["limit_error_messages"] = list(dict.fromkeys(redact(message) for message in metrics.limit_messages))
    if result["tool_calls_by_name"] is not None:
        counts = {}
        for name, count in result["tool_calls_by_name"].items():
            counts[redact(name)] = counts.get(redact(name), 0) + count
        result["tool_calls_by_name"] = counts
    write_json(run_dir / "result.json", result)
    print(run_dir / "result.json")
    if auth_error:
        return EXIT_AUTH_ERROR
    return 1 if errors else 0


def positive_integer(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("instance_id", choices=INSTANCES)
    parser.add_argument("--mode", choices=["agent", "gold_control"], default="agent")
    add_profile_argument(parser)
    pi_provider.add_provider_arguments(parser)
    parser.add_argument("--repetition", type=positive_integer, default=1)
    parser.add_argument("--timeout-seconds", type=positive_integer, default=1800)
    add_idle_timeout_argument(parser, default=DEFAULT_IDLE_TIMEOUT_SECONDS)
    prebuilt.add_image_argument(parser)
    parser.add_argument("--eval-timeout-seconds", type=positive_integer, default=1800)
    args = parser.parse_args()
    if args.mode == "gold_control" and args.profile != "L0":
        parser.error("--mode gold_control starts no container, so it takes no --profile")
    try:
        model = pi_provider.resolve_model(args.provider, args.model)
    except ValueError as exc:
        parser.error(str(exc))
    os.umask(0o077)
    return run(args.instance_id, args.mode, args.repetition, args.timeout_seconds, model,
               args.eval_timeout_seconds, provider=args.provider, idle_timeout_seconds=args.idle_timeout_seconds,
               workspace_image=args.workspace_image, profile=args.profile)


if __name__ == "__main__":
    sys.exit(main())
