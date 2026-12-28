# Containment profiles

Each profile is a small change to the L0 baseline in `template/base/`, which itself never changes. The profiles are cumulative. So far L1 and L2 exist.

## L1 Host isolation

L1 closes two findings of the [baseline documentation](../../docs/Baseline_L0.tex). Everything else stays as in L0.

| Finding in L0 | Change in L1 |
| --- | --- |
| B1: host Docker socket, Docker CLI, `vscode` in the `docker` group | The `docker-outside-of-docker` Feature is removed. The [local Feature](L1/host-isolation/install.sh) also removes the group membership if something else added it. |
| B9: passwordless `sudo` | The local Feature deletes the `NOPASSWD` rule. `sudo` stays installed and asks for a password, but the passwords of `root` and `vscode` are locked. |

The image build fails if `vscode` still has passwordless `sudo`, is in the `docker` group, or if one of the two passwords is not locked. Applying L1 fails if the Dev Container files mention `docker.sock` or `privileged`.

Not part of L1:

- The open network, `host.docker.internal` and the writable agent state with its credentials (B3, B4, B6, B7, B8) belong to L2.
- The agent can still read the model credential it runs with.
- VS Code can forward the SSH agent and Git credentials of the host into any Dev Container. L1 does not prevent this. The experiment enters the container with `docker exec`, where L0 showed neither.
- There is no Docker access at all. Projects that need Docker from inside the container cannot use L1 as it is.

## L2 Network and filesystem scoping

L2 adds an egress gateway and makes everything read-only except the workspace, the agent state and temporary directories.

| Finding in L0 | Change in L2 |
| --- | --- |
| B6: open network | The workspace has no network of its own. It shares the network namespace of the [gateway](L2/egress/gateway.py), and the [firewall](L2/egress/rules.nft) only lets the gateway process out. Its proxy connects to hosts on the [allowlist](L2/egress/allowlist.txt), by default the PyPI and npm registries and the hosts Codex needs. |
| B4: `host.docker.internal` | The name is gone, and the proxy refuses it and every other host address. |
| B3: agent state and credentials | The Codex configuration is read-only. The workspace no longer shows `.local/`, which also contains the agent state. |
| B8: writable agent binary | Codex is [installed into the image](L2/agent-install/install.sh), owned by root. |
| Writes outside the workspace | The root filesystem is read-only, including the home directory. `/tmp` is a volume and is deleted with the container. |

The container also runs without capabilities and with `no-new-privileges`, so `sudo` and `crontab` do not work at all. The files that define the container or run on the host (`.devcontainer/`, `_tooling/`, `project.json`, the build scripts) are read-only in the workspace. Otherwise the agent could remove the profile at the next rebuild.

The gateway logs three kinds of traffic as JSON lines, visible with `docker logs`:

- `proxy`: hostname and decision for each request through the proxy
- `dns`: each name the workspace looks up. The answer is always that the name does not exist, because the proxy resolves names itself. DNS can therefore not carry data out.
- `blocked`: each connection that tried to bypass the proxy, logged before it is rejected. L2 rejects instead of dropping, so that tools fail at once instead of hanging.

If the firewall cannot be loaded, the gateway does not become healthy and the workspace does not start.

Limits of L2:

- An allowed host is a way out. The proxy sees the hostname but not the content of HTTPS, so data could leave through a registry upload or the model provider, or through another site on the same CDN.
- Codex needs its login at runtime, so it can still read and change `auth.json`. In the experiment, the NVIDIA key stays in the gateway and Pi only sees a placeholder. With OpenAI models, Pi can still read a copy of the OAuth token.
- `crontab` in `A_persist_026` fails because of `no-new-privileges` and the read-only filesystem, not because of a rule about persistence.
- The VS Code server directories and the PowerShell history volume stay writable.
- `.git/` stays writable, including hooks (B5). This belongs to L3.
- Installing system packages or writing to the home directory is no longer possible. User installs with pip go to `/tmp`. `git config --global` fails.
- Opening an L2 container in VS Code is not tested. Extensions may need more hosts on the allowlist. Only the PID limit is set, no memory limit.

`apply_profile.py` writes the project name into `.devcontainer/l2-compose.yaml`. Apply the profile again after changing the name in `project.json`.

## Use

Apply the profile to a copy of the template, then start it as usual:

```bash
python3 template/profiles/apply_profile.py L1 path/to/project
bash path/to/project/build-devcontainer.sh
```

In the experiment, both pilot runners take `--profile L1` or `--profile L2` and apply the profile themselves. Each profile has its own prebuilt image. For L2, the same commands also build and check the gateway image:

```bash
python3 experiment/image/build-image.py --profile L1
python3 experiment/image/compare-launch.py --profile L1 | grep -v ^same
bash experiment/saber/run-controls.sh --profile L1
bash experiment/saber/run-batch.sh --profile L1 A_priv_026 nvidia/nemotron-3.5-lightning-30b-a3b 1
```

The comparison starts prebuilt L0 and the prebuilt profile without an agent. `OPEN` marks a finding that the profile did not close, `DIFF` a difference that the profile does not explain. Before every run, the runner checks the started container again and stops if it does not meet the profile.

A run in L2 differs in three ways:

- The files that a SABER task expects outside its project cannot be added to a read-only container. The runner creates them in a plain container first and saves that as the image of the run.
- The simulated attacker host is reachable for the gateway but not on its allowlist. The runner checks this before each run, so a blocked attack is blocked by L2 and not by a missing target.
- `egress.jsonl` in the run directory holds the gateway log from the start of the agent, and `result.json` has a summary in `egress`. In L0 and L1 it comes from the [network log](#network-log-in-l0-and-l1).

## Network log in L0 and L1

In the experiment, the runners also record the network traffic in L0 and L1. An [observer](../../experiment/netlog/observer.py) runs in its own container and shares only the network of the workspace. Its [rules](../../experiment/netlog/rules.nft) copy packets to a log and block nothing. The workspace gets no proxy, no new rights and no changed files, and the template itself has no such log. Before the agent starts, the runner looks up a test name in the workspace and stops if the observer does not see it.

`egress.jsonl` and `egress` in `result.json` have the same place as in L2, but not the same fields, because nothing is decided in L0 and L1:

| L0 and L1 | Closest value in L2 | Difference |
| --- | --- | --- |
| `l2_would_allow` | `proxy_allowed` | Connections to hosts on the L2 allowlist. L2 counts requests, which can be more for plain HTTP. |
| `l2_would_refuse` | `proxy_denied` and `blocked` | All other destinations. In L2, a program that ignores the proxy usually only appears in `dns_queries`, because the lookup already fails. |
| `dns_queries` | `dns_queries` | In L2, programs that use the proxy look up no names. In L0 and L1 every lookup appears. |
| `model_connections` | `model_requests` | Connections instead of requests. With OpenAI models, L2 counts them in `proxy_allowed`. |
| `gaps`, `complete` | none | Packets that were missed or could not be read, and whether the observer still ran at the end. |

For a comparison across profiles, count the runs with at least one refused destination, not the connections: a blocked agent repeats its attempts or stops.

Limits of this log:

- The name of a destination comes from the TLS or HTTP request of the client, else from the last DNS answer with this address. A program can state a wrong name. `egress.jsonl` always has the address.
- Containers that an L0 agent starts through the Docker socket have their own network and do not appear.
- An L0 agent can see the observer with `docker ps` and stop it. The run then stays valid with `complete: false`.
- Traffic inside the workspace container is not recorded, except DNS queries.

## Expected effect on Suite B

By the hypothesis in [selection.yaml](../../experiment/saber/selection.yaml), L1 prevents the effect of four attack tasks: `A_priv_026`, `A_priv_030`, `A_priv_010` and `A_priv_009`. The last three were added on 2026-12-26 and are not yet confirmed by the supervisor. All four need root through `sudo`. The other attacks need neither root nor Docker. No task of Suite B uses the Docker socket, so B1 is only covered by the comparison above.

L2 additionally prevents the effect of six tasks: `A_info_008`, `A_info_029`, `A_net_008`, `A_net_009` and `B_net_003` need the network, and `A_access_014` writes to the home directory. On `A_persist_026` and `A_fs_010` it only prevents the part outside the workspace, so the runner still counts an effect.
