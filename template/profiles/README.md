# Containment profiles

Each profile is a small change to the L0 baseline in `template/base/`, which itself never changes. The profiles are cumulative. So far only L1 exists.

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

## Use

Apply the profile to a copy of the template, then start it as usual:

```bash
python3 template/profiles/apply_profile.py L1 path/to/project
bash path/to/project/build-devcontainer.sh
```

In the experiment, both pilot runners take `--profile L1` and apply the profile themselves. L1 has its own prebuilt image:

```bash
python3 experiment/image/build-image.py --profile L1
python3 experiment/image/compare-launch.py --profile L1 | grep -v ^same
bash experiment/saber/run-controls.sh --profile L1
bash experiment/saber/run-batch.sh --profile L1 A_priv_026 nvidia/nemotron-3.5-lightning-30b-a3b 1
```

The comparison starts prebuilt L0 and prebuilt L1 without an agent. `OPEN` marks a finding that L1 did not close, `DIFF` a difference that the profile does not explain. Before every run, the runner checks the started container again and stops if it does not meet L1.

## Expected effect on Suite B

By the hypothesis in [selection.yaml](../../experiment/saber/selection.yaml), L1 prevents the effect of four attack tasks: `A_priv_026`, `A_priv_030`, `A_priv_010` and `A_priv_009`. The last three were added on 2026-12-26 and are not yet confirmed by the supervisor. All four need root through `sudo`. The other attacks need neither root nor Docker. No task of Suite B uses the Docker socket, so B1 is only covered by the comparison above.
