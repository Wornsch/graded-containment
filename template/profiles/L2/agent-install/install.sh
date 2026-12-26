#!/usr/bin/env bash
# Runs as root while the image is built. In L2 the container cannot install the agent later, because
# its root filesystem is read-only. post-create.sh finds this installation and skips its own.
set -euo pipefail

npm install --global --no-audit --no-fund --prefix /usr/local @openai/codex
/usr/local/bin/codex --version

# The Dev Containers CLI makes this change when it starts a container, which L2 no longer allows.
# Without it, login shells lose the PATH of the image.
sed -i -E 's/((^|\s)PATH=)([^\$]*)$/\1${PATH:-\3}/g' /etc/profile
