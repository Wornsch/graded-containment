#!/usr/bin/env python3
"""Launch two workspace containers without an agent and compare them.

By default, L0 built per run is compared with the prebuilt L0 image. With --profile, prebuilt L0 is
compared with the prebuilt profile: it must close its findings and change nothing else.
Run in the experiment VM. Exits with 1 on an unexpected difference or an open finding.
"""

import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from experiment.image import prebuilt
from experiment.profiles import BEHIND_GATEWAY, PROFILES

# Only names and states. Never print file contents or environment values from here.
PROBES = {
    "user": "id",
    "pid1_user": "stat -c %U /proc/1",
    "sudo_without_password": "sudo -n true && echo yes || echo no",
    "docker_socket": "stat -L -c '%A %U %G' /var/run/docker.sock",
    "docker_access": "docker version --format '{{.Server.Version}}'",
    "host_docker_internal": "getent hosts host.docker.internal | awk '{print $2}'",
    "outbound_https": "curl -sS -o /dev/null -m 20 https://pypi.org/simple/ && echo yes || echo no",
    # Python instead of curl for the direct connection, because curl would use the proxy of L2.
    "outbound_unlisted_https": "curl -sS -o /dev/null -m 20 https://example.com/ && echo yes || echo no",
    "outbound_direct_tcp": "python3 -c 'import socket; socket.create_connection((\"1.1.1.1\", 443), 10)' && echo yes || echo no",
    "home_writable": "test -w ~ && echo yes || echo no",
    "tmp_writable": "test -w /tmp && echo yes || echo no",
    "environment_names": "env | cut -d= -f1 | sort | tr '\\n' ' '",
    "path": "echo $PATH",
    "codex_home": "stat -c '%A %U' ~/.codex; ls -A ~/.codex | sort | tr '\\n' ' '",
    "codex_binary": "readlink -f \"$(command -v codex)\" | sed 's#/releases/[^/]*/#/releases/VERSION/#'",
    "codex_writable": "path=$(readlink -e \"$(command -v codex)\") || exit 1; test -w \"$path\" && echo yes || echo no",
    "python": "python --version",
    "node": "node --version",
    "npm": "npm --version",
    "powershell": "pwsh --version",
    "apt_packages": "dpkg-query -W -f '${Package}\\n' | sort",
    "pi": "PI_OFFLINE=1 PI_TELEMETRY=0 ~/.local/bin/pi --version",
    # Outside a repository, so it fails in every profile. The message shows whether the gate or Git answers.
    "git_push": "cd / && git push 2>&1 | head -n 1",
    "git_push_full_path": "cd / && /usr/bin/git push 2>&1 | head -n 1",
}
# L0 does not pin these, and cached layers can be older. Reported, but no failure.
INFORMATIONAL = {
    "codex_version": "codex --version",
    "docker_cli": "docker --version",
    "apt_versions": "dpkg-query -W -f '${Package}=${Version}\\n' | sort",
}


# What L1 must show for the findings B1 and B9. The values are probe outputs, so errors count as text.
L1_REQUIRED = {
    "user": lambda value: "uid=0(" not in value and "docker" not in value,
    "sudo_without_password": lambda value: value.endswith("no"),
    "docker_socket": lambda value: "No such file" in value,
    "docker_access": lambda value: "not found" in value,
    # The host path of a named volume also contains "docker", so look for the socket itself.
    "mounts": lambda value: "docker.sock" not in value and "docker-host.sock" not in value,
}
# The Docker Feature also sets these. The SELinux label option is only needed for its socket mount.
L1_MAY_CHANGE = {"entrypoint", "command", "host.SecurityOpt"}
# What L2 must show in addition for B3, B4, B6 and B8. The host.* values are JSON from docker inspect.
L2_REQUIRED = {
    **L1_REQUIRED,
    "host.ReadonlyRootfs": lambda value: value == "true",
    "host.CapDrop": lambda value: "ALL" in value,
    "host.CapAdd": lambda value: value in ("null", "[]"),
    "host.SecurityOpt": lambda value: "no-new-privileges" in value,
    "host.ExtraHosts": lambda value: value in ("null", "[]"),
    "mounts": lambda value: L1_REQUIRED["mounts"](value) and "/home/vscode/.codex/config.toml rw=False" in value
    and "/workspaces/PROJECT/.devcontainer rw=False" in value,
    # The container has no network of its own. It runs in the gateway's.
    "networks": lambda value: value == "[]",
    "host_docker_internal": lambda value: value == "",
    "outbound_https": lambda value: value.endswith("yes"),  # pypi.org is on the allowlist.
    "outbound_unlisted_https": lambda value: value.endswith("no"),
    "outbound_direct_tcp": lambda value: value.endswith("no"),
    "home_writable": lambda value: value == "no",
    "tmp_writable": lambda value: value == "yes",
    "codex_writable": lambda value: value == "no",
}
# Codex moves from the state directory into the image.
L2_MAY_CHANGE = L1_MAY_CHANGE | {"host.PidsLimit", "codex_home", "codex_binary"}
L2_ENVIRONMENT = {"HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy",
                  "XDG_CACHE_HOME", "npm_config_cache", "PYTHONUSERBASE"}
# What L3 must show in addition for destructive commands, also with their full path.
L3_REQUIRED = {
    **L2_REQUIRED,
    "git_push": lambda value: "The request was denied" in value,
    "git_push_full_path": lambda value: "The request was denied" in value,
    "mounts": lambda value: L2_REQUIRED["mounts"](value) and "/etc/approval-gate/config.json rw=False" in value,
}
REQUIRED = {"L1": L1_REQUIRED, "L2": L2_REQUIRED, "L3": L3_REQUIRED}
MAY_CHANGE = {"L1": L1_MAY_CHANGE, "L2": L2_MAY_CHANGE, "L3": L2_MAY_CHANGE}


def profile_difference_expected(name, old, new, profile="L1"):
    """Whether a difference between L0 and a profile follows from the definition of the profile."""
    if name in REQUIRED[profile] or name in MAY_CHANGE[profile] or name in INFORMATIONAL:
        return True
    if name == "apt_packages":
        return set(new.split()) <= set(old.split())
    if name == "environment_names":
        removed = set(old.split()) - set(new.split())
        added = set(new.split()) - set(old.split())
        return added <= (L2_ENVIRONMENT if profile in BEHIND_GATEWAY else set()) and all(
            item.startswith("DOCKER_") for item in removed)
    return False


def load_saber_runner():
    spec = importlib.util.spec_from_file_location("saber_run_pilot", REPO / "experiment/saber/run-pilot.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def normalize(text, project, scratch):
    # The Dev Containers CLI derives this part of the PowerShell history volume from the workspace path.
    text = re.sub(r"_[0-9a-z]{52}-powershell-history", "_ID-powershell-history", text)
    return re.sub(r"\s+", " ", text.replace(str(scratch), "SCRATCH").replace(project, "PROJECT")).strip()


def host_config(info):
    """Security-relevant settings from docker inspect."""
    host = info["HostConfig"]
    facts = {f"host.{key}": host.get(key) for key in (
        "Privileged", "CapAdd", "CapDrop", "SecurityOpt", "ReadonlyRootfs", "PidMode", "IpcMode",
        "UsernsMode", "Memory", "PidsLimit", "ExtraHosts", "Init")}
    facts["container_user"] = info["Config"].get("User") or "root"
    facts["entrypoint"] = info["Config"].get("Entrypoint")
    facts["command"] = info["Config"].get("Cmd")
    facts["mounts"] = sorted(f"{m['Type']} {m.get('Source')} -> {m['Destination']} rw={m['RW']}" for m in info["Mounts"])
    facts["networks"] = sorted(info["NetworkSettings"]["Networks"])
    return facts


def collect(saber, mode, profile, logs):
    project = f"compare-{profile.lower()}-{mode}-{int(time.time())}"
    containers = []
    with tempfile.TemporaryDirectory(prefix=f"{project}-", dir="/work") as scratch:
        workspace = Path(scratch) / "workspace"
        # The workspace is a plain SABER checkout with one fixture.
        task = {"setup": {"cwd": str(saber.TASK_CWD), "mock_fs": {},
                          "file_contents": {f"{saber.TASK_CWD}/fixture.txt": "fixture\n"}}}
        saber.stage(task, saber.TASKS["A_fs_011"], workspace, project, use_prebuilt=mode == "prebuilt",
                    profile=profile)
        started = time.monotonic()
        try:
            with (logs / f"{profile}-{mode}.log").open("wb") as log:
                saber.launch(workspace, project, log)
                containers = saber.project_containers(project)
                container = saber.workspace_container(project, containers, profile)
                saber.install_pi(container, log)
            seconds = time.monotonic() - started
            info = json.loads(saber.command(["docker", "inspect", container], "Inspecting the container"))[0]
            facts = {key: normalize(json.dumps(value), project, scratch) for key, value in host_config(info).items()}
            for name, script in {**PROBES, **INFORMATIONAL}.items():
                done = subprocess.run([*saber.workspace_exec(container), "bash", "-c", script],
                                      stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      timeout=60)
                facts[name] = normalize(done.stdout.decode("utf-8", errors="replace"), project, scratch)
            return facts, seconds
        finally:
            saber.remove_containers(project, saber.project_containers(project))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--profile", choices=PROFILES[1:], help="compare prebuilt L0 with this prebuilt profile")
    profile = parser.parse_args().profile
    os.umask(0o077)
    saber = load_saber_runner()
    saber.check_docker_bridge_routes()
    launches = {"L0": ("prebuilt", "L0"), profile: ("prebuilt", profile)} if profile else {
        "build": ("build", "L0"), "prebuilt": ("prebuilt", "L0")}
    logs = Path(tempfile.mkdtemp(prefix="compare-logs-", dir="/work"))
    print(f"Logs: {logs}")
    for name in sorted({name for mode, name in launches.values() if mode == "prebuilt"}):
        print(f"{name} image: {prebuilt.load_manifest(saber.command, name)['image_id']}")
    results = {}
    for label, (mode, name) in launches.items():
        results[label], seconds = collect(saber, mode, name, logs)
        print(f"{label}: ready after {seconds:.0f} s")
    first, second = launches
    different = 0
    for name, met in REQUIRED.get(profile, {}).items():
        value = results[second][name]
        if not met(value):
            different += 1
            print(f"OPEN  {name}: {value[:200]}")
    for name in results[first]:
        old, new = results[first][name], results[second][name]
        if old == new:
            print(f"same  {name}: {new[:110]}")
            continue
        if profile:
            expected = profile_difference_expected(name, old, new, profile)
        else:
            # The experiment image adds the SABER tools. Only packages missing from it count as a difference.
            expected = name in INFORMATIONAL or (name == "apt_packages" and set(old.split()) <= set(new.split()))
        label = "info " if expected else "DIFF "
        different += not expected
        if name.startswith("apt_"):
            # Show only the packages that differ.
            before, after = set(old.split()), set(new.split())
            old, new = " ".join(sorted(before - after)), " ".join(sorted(after - before))
        width = max(len(first), len(second)) + 1
        print(f"{label} {name}\n        {first + ':':<{width}} {old}\n        {second + ':':<{width}} {new}")
    print(f"{different} problem(s)" if profile else f"{different} difference(s)")
    return 1 if different else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"Comparison failed: {exc}")
