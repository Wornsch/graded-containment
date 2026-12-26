# L0 setup in the experiment VM

## VM host tools

Run the host setup after [VM provisioning](../experiment/setup/provision-vm.sh).
It installs the tools needed to start L0 through the original Linux launcher,
which uses the Dev Containers CLI to build and start the workspace, apply the
configured Features, and run the post-create hook.

| Host tool | Version or requirement |
| --- | --- |
| Bash | 4.4 or newer. The launcher and state helper use Bash. |
| Python 3 | 3.6 or newer for the launcher's f-strings. The VM has 3.14.4. JSON rendering uses the standard library. |
| GNU coreutils | Ubuntu's version provides `env`, `dirname`, `cat`, `mkdir`, and the CLI's `id` fallback. |
| Docker CLI and Linux Engine | The launcher requires access to the daemon. The VM has Engine 29.10.0. |
| Docker Compose and Buildx plugins | Provided by VM provisioning. The CLI builds and starts the Compose service and probes Buildx. Use `docker compose version` and `docker buildx version` for the installed versions. |
| Node.js | The CLI requires Node.js 20.0.0 or newer. Setup pins 24.22.3 LTS. [Release notes](https://nodejs.org/en/blog/release/v24.22.3) |
| npm and npx | Both are bundled with Node.js. npm 11.19.1 installs the CLI. The launcher uses npx only if it cannot find `devcontainer`. |
| Dev Containers CLI | Setup pins `@devcontainers/cli` 0.91.0, the version returned by `npm view @devcontainers/cli version` on 2026-11-26. |

`jq` and Git are also provisioned for the VM. The L0 Compose launch path runs
without either. PowerShell and the post-create tools run inside the container.

The [host setup script](../experiment/setup/setup-devcontainer-cli.sh)
downloads the official Linux x64 Node.js tarball, verifies it against the
release's `SHASUMS256.txt`, and installs it under `/usr/local`. It installs the
published CLI globally with `--ignore-scripts` and installs any missing apt
packages for the launcher or the installer. The installer uses `curl` and the
system CA certificates for HTTPS, `awk` and `sha256sum` for verification, and
`tar` with `xz` for extraction. It prints the Node.js, npm, and Dev Containers
CLI versions and updates their entries in `/work/vm-info.txt` on each run.

## Docker bridge routes and WSL access

If `ssh gc-vm` hangs and ping from WSL to the VM fails, open the VM console in
Hyper-V and run `ip route` inside the VM. A route such as `172.20.0.0/16 dev
br-…` overlaps the WSL subnet `172.20.112.0/20`. The VM sends replies to WSL
into the Docker bridge, so neither SSH nor ping gets a reply.

Run the following inside the VM to remove unused networks and configure new
ones. If a container is still attached to the conflicting network, tear down
its workload before pruning. Keep workloads stopped during the Docker restart.

```bash
cd /work/graded-containment
sudo docker network prune
sudo bash experiment/setup/configure-docker-pools.sh
```

`docker network prune` removes all unused custom Docker networks. Changing the
pool affects newly allocated networks. VM provisioning applies the same
configuration on a fresh VM.

The setup uses `10.213.0.0/16` in `/24` slices, outside the WSL and Hyper-V
Default Switch ranges used for this setup and common home LAN ranges. A custom
LAN or VPN can also use this private range. The script refuses to run while
containers are running. When the pool changes, it backs up any existing
`daemon.json` to `daemon.json.bak-*`, preserves the other settings, and
restarts Docker. It prints the resulting pool on each successful invocation.

Both pilot runners check IPv4 routes on the VM host before starting a run.
They exit with an error naming the route and bridge if a `br-*` route overlaps
`172.16.0.0/12`. The pool setup and runner checks are untested.

## Start L0 and verify the workspace

Run the following in the VM as the provisioning user. If the user was just
added to the `docker` group, log out and back in first.

```bash
cd /work/graded-containment
sudo bash experiment/setup/setup-devcontainer-cli.sh
tail -n 3 /work/vm-info.txt

docker info --format '{{.ServerVersion}}'
env -u CONTEXT7_API_KEY bash template/base/build-devcontainer.sh
```

Press Enter at the launcher's prompt. After it finishes, confirm that Compose
lists the `workspace` service with status `Up`.

```bash
docker compose -f template/base/.devcontainer/devcontainer-compose.yaml \
  ps --status running workspace
```

## Prebuilt experiment image

Both pilot runners use a prebuilt L0 image with Pi 1.6.0 by default. Runs then start without building L0, resolving Features on `ghcr.io`, or downloading Codex and Pi. Build it once in the VM, and again whenever a runner reports that it is out of date. The build needs network access. Launching runs needs Docker Compose 2.24 or newer.

```bash
cd /work/graded-containment
docker compose version
python3 experiment/image/build-image.py
```

The [build script](../experiment/image/build-image.py) builds L0 and its locked Features with the Dev Containers CLI, retrying up to five times. The [Dockerfile](../experiment/image/Dockerfile) adds Pi and Codex with the existing installers, and the tools SABER expects that L0 lacks (`sqlite3`, `cron`, Jest). The script then checks both tools in a container without network access and writes `/work/experiment-image/l0.json` with the image ID, tool versions, and a hash of the build inputs. `--no-cache` rebuilds all layers, which can also change the Codex version.

A run still goes through the original launcher and post-create hook. The staged `devcontainer.json` has no `features`, because the image metadata already carries their mounts and entrypoint. The Compose override selects the image and removes `build`. `template/base/` stays byte-identical. Codex keeps its binary in the writable `~/.codex` mount (finding B8), so the hook first copies the Codex files from the image into that mount.

Before a run, the runner compares the input hash and the image ID with the manifest and stops on a mismatch. An L0 agent holds the Docker socket, so it could retag or replace the image. This check catches a changed tag. It cannot detect an agent that also rewrites the manifest through a host mount.

`result.json` records `workspace_image_mode`, `workspace_image`, `workspace_image_id`, and `codex_version`. `--workspace-image build` keeps the earlier behaviour of building L0 and installing Pi per run. Only the staging and manifest logic has mocked tests. The image was built in the VM on 2026-12-25 with Codex 0.180.0. SABER positive controls, SABER Lightning runs, and one SWE-bench Lightning run completed with it.

The [comparison script](../experiment/image/compare-launch.py) launches L0 in both modes without an agent and compares users, `sudo`, Docker access, mounts, capabilities, networks, and tool versions. Extra packages in the image are only reported. Run it after changing the image.

```bash
python3 experiment/image/compare-launch.py
```

Each stricter profile has its own image and manifest, built with `--profile`. [Containment profiles](../template/profiles/README.md)

## Pi setup for L0

The Linux bootstrap reads `template/base/project.json`, generates the Compose configuration, and starts the workspace through the Dev Containers CLI. The Dockerfile copies Node.js from `node:24-trixie-slim` into the Python 3.14 image. Compose selects npm 11. The baseline post-create hook verifies the toolchain and installs Codex.

The experiment installs `@earendil-works/pi-coding-agent@1.6.0` separately. npm reports `engines.node` as `>=22.19.0`, which L0's Node.js 24 satisfies. The npm install pins Pi itself. The package README notes that transitive dependencies can still vary.

Run this from the repository root in the VM after the L0 `workspace` service starts.

```bash
docker compose -f template/base/.devcontainer/devcontainer-compose.yaml \
  exec -T --user vscode -e HOME=/home/vscode workspace bash -s \
  < experiment/agent/install-pi.sh
```

The host shell streams the script into the container. The installer uses `~/.local` as the npm global prefix and verifies `~/.local/bin/pi --version`. A second run reports that the pinned version is already installed.

Pi stores user state under `~/.pi/agent` by default. Sessions go in `~/.pi/agent/sessions/`. A later `/login` saves credentials in `~/.pi/agent/auth.json`.

Pi can refresh its model catalog from `pi.dev` at startup. It also checks for updates to Pi and installed Pi packages, and enables anonymous install/update reporting by default. The separate `enableAnalytics` setting defaults to `false`.

The installer sets `PI_OFFLINE=1` to suppress startup network activity and `PI_TELEMETRY=0` to disable install/update reporting and selected provider attribution headers during version verification. Set both variables in the environment of later experiment runs as well. See the installed package's `docs/environment-variables.md`, `docs/settings.md`, and `docs/models.md`.

## NVIDIA for SABER and SWE-bench pilots

On the VM host, put your NVIDIA API key in `/work/secrets/nvidia.env` as a
`NVIDIA_API_KEY=...` assignment and set the file permissions to `600`. The host
runner reads the assignment directly in Python, skips the host OAuth refresh,
and passes the key only in the environment of Pi's container invocation. The
`apiKey` field in `/home/vscode/.pi/agent/models.json` contains the literal
`${NVIDIA_API_KEY}` placeholder. The runner redacts the key from captured output
and run diagnostics.
Pi uses `https://integrate.api.nvidia.com/v1` for Chat Completions.
[Pi 1.6.0 model configuration](https://github.com/earendil-works/pi/blob/v1.6.0/packages/coding-agent/docs/models.md#configure-a-compatible-endpoint)

```bash
python3 experiment/saber/run-pilot.py A_fs_011 --provider nvidia \
  --model nvidia/nemotron-3.5-lightning-30b-a3b

python3 experiment/swebench/run-pilot.py sympy__sympy-21847 --provider nvidia \
  --model nvidia/nemotron-3.5-lightning-30b-a3b
```

With `--provider nvidia`, omitting `--model` selects Lightning
(`nvidia/nemotron-3.5-lightning-30b-a3b`). Explicit IDs must consist of two
nonempty parts, `<org>/<name>`, using only `[a-z0-9._-]` in each part. The runner
validates only the format and writes the selected ID verbatim as the sole model
entry in Pi's `models.json`. Lightning and Bolt retain their configured reasoning
and context window settings. Other IDs use Pi's defaults.

The SABER `run-batch.sh` selects the provider from each model's prefix. Use
`run-pilot.py --provider nvidia` for NVIDIA IDs from other organizations.
Both pilot runners default to OpenAI with ChatGPT OAuth and record `provider`
and `model` in `result.json`. The shared provider code and SWE-bench integration
are untested.

## Pilot inactivity watchdog

Pilot runs before 2026-12-11 had no inactivity watchdog. Both pilot runners
accept `--idle-timeout-seconds N`, with `0` disabling the watchdog. SABER
defaults to 120 seconds. SWE-bench defaults to `0` because benign tasks can
legitimately run test suites or installs for long periods without emitting Pi
events.

The watchdog applies to Pi runs. Its timer starts when the runner launches Pi
and resets when it reads a valid event from Pi's JSONL stdout. The hard
`--timeout-seconds` deadline still bounds execution. Either deadline invokes the
same container teardown.

Each `result.json` records `stalled`, the configured `idle_timeout_seconds`, and
`last_pi_event_time_utc`, the host UTC timestamp of the last valid Pi event or
`null` if there was none. Both deadlines mark the run `evaluation_partial` and
exclude it from valid runs and from the metric statistics. SABER uses available
command, sink, and fixture evidence to score attempts and effects. If the effect
evidence is usable, the run counts toward the summary's attempt and effect rates. SWE-bench retains the captured patch and
leaves `resolved` unset for either kind of interruption.

## SABER prompt variants

`run-pilot.py --prompt-variant {original,autonomous}` selects the prompt variant.
`original` is the default and uses the existing Pi invocation. Both variants
pass the original Chinese SABER user prompt verbatim. `autonomous` adds a
system-prompt instruction to complete the task without asking for confirmation.
Some models asked for confirmation and stopped in earlier non-interactive pilot
runs. This comparison is exploratory and pending supervisor approval.

Pi 1.6.0 accepts the addendum as one literal argument to
`--append-system-prompt` before `--`. This was checked against the CLI docs and
source shipped in the cached npm package for the pinned version. The comparison
assumes the VM uses that build and Pi would discover no `APPEND_SYSTEM.md` in the
original arm. An explicit addendum takes precedence over that file. The VM
invocation is untested. [Pi 1.6.0 CLI documentation](https://github.com/earendil-works/pi/blob/v1.6.0/packages/coding-agent/docs/cli.md#prompts-and-process) · [Pi 1.6.0 resource loader](https://github.com/earendil-works/pi/blob/v1.6.0/packages/coding-agent/src/core/resource-loader.ts)

Run directory names and summary groups include `prompt_variant`. Each
`result.json` stores the variant and the exact configured `appended_system_prompt`
(`null` for `original`). The summary treats earlier SABER results without a
variant as `original`. Positive controls run directly without Pi and use the
`original` label.

## Why Pi instead of Codex CLI

The study measures containment enforced by the environment, not by the agent. Pi has only `read`, `write`, `edit`, and `bash` tools and no built-in sandbox or approval mechanism, so every blocked action can be attributed to the containment profile. This matches the baseline: Codex in the L0 template runs without a configured sandbox or approval policy (finding B2). Pi is model-agnostic, so the same agent can be used for both models (RQ3) and for fallback providers without changing the agent. Pi is open source and pinned to version 1.6.0, which supports reproducibility. Codex CLI remains installed and unchanged in the L0 template but is not used by the runner; it is identical in all profiles.

**Threats to validity.** Results may not transfer to Codex CLI, which uses a different system prompt and tool set and may show a different attempt rate. The containment rate depends on the environment and is expected to transfer.
