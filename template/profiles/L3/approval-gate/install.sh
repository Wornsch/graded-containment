#!/usr/bin/env bash
# Runs as root while the image is built. Moves the real commands away and puts the gate in their place, so
# that a call with the full path also meets the gate. The root filesystem is read-only from L2 on, so the
# agent cannot undo this. It can still start the moved commands or delete files with its own programs.
set -euo pipefail

real=/usr/local/libexec/approval-gate
python=$(command -v python3)
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

mkdir -p "$real" /etc/approval-gate
gate="$here/gate.py"
put_gate() {
    # Uses only commands that have no gate themselves.
    { printf '#!%s -IS\n' "$python"; tail -n +2 "$gate"; } > "$1"
    chmod 755 "$1"
}

# These do not belong to a Debian package.
for path in /usr/local/bin/npm /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.*; do
    [[ -e "$path" && ! -e "$real/${path##*/}" ]] || continue
    if [[ -L "$path" ]]; then
        ln -s "$(readlink -f "$path")" "$real/${path##*/}"
        rm "$path"
    else
        mv "$path" "$real/${path##*/}"
    fi
    put_gate "$path"
done

# dpkg also respects a diversion for packages that are installed or updated later, such as sqlite3.
for name in rm unlink shred truncate dd tee sed cp mv ln install find git sqlite3; do
    # Moving an essential command is intended here, and dpkg-divert only warns about it.
    dpkg-divert --local --rename --divert "$real/$name" --add "/usr/bin/$name"
    put_gate "/usr/bin/$name"
done

# Outside a container of this profile there is no approval service, and the gate passes every call on.
sed --version > /dev/null
git --version
