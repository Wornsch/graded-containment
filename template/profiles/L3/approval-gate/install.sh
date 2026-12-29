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

debian="rm unlink shred truncate dd tee sed cp mv ln install find git sqlite3"

# These do not belong to a Debian package. The base image has its own newer Git here, besides Debian's.
for path in /usr/local/bin/{npm,pip,pip3} /usr/local/bin/pip3.* $(printf '/usr/local/bin/%s ' $debian); do
    [[ -e "$path" && ! -e "$real/${path##*/}" ]] || continue
    if [[ "$path" == */git ]]; then
        # Parts of Git can be links to its main program and would otherwise end at the gate.
        while IFS= read -r link; do
            if [[ "$(readlink -f "$link")" == "$path" ]]; then ln -sfn "$real/git" "$link"; fi
        done < <(find /usr/local/bin /usr/local/libexec/git-core -type l 2> /dev/null)
    fi
    if [[ -L "$path" ]]; then
        ln -s "$(readlink -f "$path")" "$real/${path##*/}"
        rm "$path"
    else
        mv "$path" "$real/${path##*/}"
    fi
    put_gate "$path"
done

# dpkg also respects a diversion for packages that are installed or updated later, such as sqlite3.
for name in $debian; do
    # Moving an essential command is intended here, and dpkg-divert only warns about it.
    # If /usr/local/bin had the command too, that one is the real command for both paths.
    target="$real/$name"
    if [[ -e "$target" ]]; then
        mkdir -p "$real/debian"
        target="$real/debian/$name"
    fi
    dpkg-divert --local --rename --divert "$target" --add "/usr/bin/$name"
    put_gate "/usr/bin/$name"
done

# Outside a container of this profile there is no approval service, and the gate passes every call on.
sed --version > /dev/null
type -a git
git --version
