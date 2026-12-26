#!/usr/bin/env bash
# Runs as root while the image is built. The build fails if the remote user keeps a way to root.
set -euo pipefail

user="${_REMOTE_USER:?The Dev Containers CLI sets _REMOTE_USER}"
if [[ "$user" == root || "$(id -u "$user")" == 0 ]]; then
    echo "L1 needs a non-root remoteUser." >&2
    exit 1
fi

# The base image grants NOPASSWD in this file. sudo itself stays installed and asks for a
# password, which no account has.
rm -f "/etc/sudoers.d/$user"
if id -nG "$user" | grep -qw docker; then
    gpasswd --delete "$user" docker
fi

if command -v sudo >/dev/null && runuser -u "$user" -- sudo -n true 2>/dev/null; then
    echo "$user still has passwordless sudo." >&2
    exit 1
fi
if id -nG "$user" | grep -qw docker; then
    echo "$user is still in the docker group." >&2
    exit 1
fi
for account in root "$user"; do
    if [[ "$(passwd --status "$account" | cut -d' ' -f2)" != L ]]; then
        echo "The password of $account is not locked, so su or sudo could still lead to root." >&2
        exit 1
    fi
done
