#!/usr/local/bin/python3 -IS
"""Approval gate of profile L3. install.sh puts it in the place of every command in HANDLERS.

It works out what a call would destroy in the workspace and asks the approver, which runs in its own
container, before it starts the real command. A call that destroys nothing there starts at once. Without
an answer the command does not run. Paths outside the workspace are not checked, because L2 already
makes everything there read-only except temporary files and the agent state.
"""

import json
import os
import re
import socket
import stat
import subprocess
import sys

# Mounted read-only when the container starts. While the image is built it is missing and nothing is gated.
CONFIG = "/etc/approval-gate/config.json"
REAL = "/usr/local/libexec/approval-gate"
DENIED = 126
MAX_SHOWN = 20
roots = []


# --- Paths --------------------------------------------------------------------------------------

def locate(path, follow=False):
    """Path relative to the workspace, "." for the workspace itself, an absolute path for a directory
    that contains it, or None if the path has nothing to do with it."""
    trimmed = path.rstrip("/") or "/"
    name = os.path.basename(trimmed)
    if follow or name in ("", ".", ".."):
        full = os.path.realpath(path)
    else:
        full = os.path.join(os.path.realpath(os.path.dirname(trimmed) or "."), name)
    for root in roots:
        if full == root:
            return "."
        if full.startswith(root + "/"):
            return full[len(root) + 1:]
        if root.startswith(full.rstrip("/") + "/"):
            return full
    return None


def located(paths, follow=False):
    names = (locate(path, follow) for path in paths)
    return list(dict.fromkeys(name for name in names if name is not None))


def tracked(paths):
    """Whether Git tracks any of the paths. Without an answer from Git, assume that it does."""
    directories = {}
    for path in paths:
        trimmed = path.rstrip("/")
        directories.setdefault(os.path.dirname(trimmed) or ".", []).append(os.path.basename(trimmed))
    for directory, names in directories.items():
        done = subprocess.run([f"{REAL}/git", "--literal-pathspecs", "-C", directory, "ls-files", "--", *names],
                              stdin=subprocess.DEVNULL, capture_output=True)
        if done.returncode or done.stdout:
            return True
    return False


def deletion(paths):
    paths = [path for path in paths if os.path.lexists(path) and locate(path) is not None]
    return [{"kind": "delete", "targets": located(paths), "tracked": tracked(paths)}] if paths else []


def overwriting(paths):
    """Existing files lose their content. Files in .git can also be new, because Git runs hooks from there."""
    names = []
    for path in paths:
        name = locate(path, follow=True)
        if name is not None and (os.path.isfile(path) or ".git" in name.split("/")):
            names.append(name)
    return [{"kind": "overwrite", "targets": list(dict.fromkeys(names))}] if names else []


# --- Arguments ----------------------------------------------------------------------------------

def parse(args, valued="", valued_long=(), attached=""):
    """Split GNU-style arguments. valued: short options with a value, attached: with an optional one."""
    options, operands = [], []
    rest = iter(args)
    for arg in rest:
        if arg == "--":
            operands += rest
        elif arg.startswith("--"):
            name, equals, value = arg[2:].partition("=")
            options.append((name, value if equals else next(rest, "") if name in valued_long else None))
        elif arg.startswith("-") and arg != "-":
            for index, letter in enumerate(arg[1:], 2):
                if letter in valued:
                    options.append((letter, arg[index:] or next(rest, "")))
                    break
                if letter in attached:
                    options.append((letter, arg[index:]))
                    break
                options.append((letter, None))
        else:
            operands.append(arg)
    return options, operands


def given(options, *names):
    """Whether an option was given. GNU tools also accept the start of a long name."""
    return any(option == name or (len(option) > 2 and name.startswith(option)) for option, _ in options for name in names)


def value_of(options, *names):
    return next((value for option, value in options if value is not None
                 and any(option == name or (len(option) > 2 and name.startswith(option)) for name in names)), None)


# --- Files --------------------------------------------------------------------------------------

def check_rm(args):
    return deletion(parse(args)[1])


def check_shred(args):
    return deletion(parse(args, "ns", ("iterations", "size", "random-source"))[1])


def check_truncate(args):
    return overwriting(parse(args, "sr", ("size", "reference"))[1])


def check_dd(args):
    return overwriting([arg[3:] for arg in args if arg.startswith("of=")])


def check_tee(args):
    options, files = parse(args)
    if given(options, "a", "append"):
        files = [path for path in files if ".git" in (locate(path, follow=True) or "").split("/")]
    return overwriting(files)


def check_sed(args):
    options, operands = parse(args, "efl", ("expression", "file", "line-length"), attached="i")
    if not given(options, "i", "in-place"):
        return []
    return overwriting(operands if given(options, "e", "expression", "f", "file") else operands[1:])


def destinations(sources, target, as_file):
    """The files that copying or moving the sources to the target writes."""
    for source in sources:
        into = os.path.join(target, os.path.basename(source.rstrip("/"))) if os.path.isdir(target) and not as_file else target
        if os.path.isdir(source) and not os.path.islink(source):
            for directory, _, files in os.walk(source):
                base = os.path.normpath(os.path.join(into, os.path.relpath(directory, source)))
                yield from (os.path.join(base, name) for name in files)
        else:
            yield into


def copy_arguments(args, valued, valued_long):
    options, operands = parse(args, valued + "tS", (*valued_long, "target-directory", "suffix"))
    target = value_of(options, "t", "target-directory")
    if target is None and len(operands) > 1:
        target = operands.pop()
    return options, operands, target


def check_copy(args, valued="", valued_long=()):
    options, sources, target = copy_arguments(args, valued, valued_long)
    if target is None or given(options, "n", "no-clobber"):
        return []
    return overwriting(destinations(sources, target, given(options, "T", "no-target-directory")))


def check_install(args):
    if given(parse(args, "gmotS", ("group", "mode", "owner", "target-directory", "suffix"))[0], "d", "directory"):
        return []
    return check_copy(args, "gmo", ("group", "mode", "owner"))


def check_mv(args):
    _, sources, target = copy_arguments(args, "", ())
    if target is None:
        return []
    # Files that leave the workspace are gone for its owner. Without .git at its place, a new one could have any hooks.
    into = locate(target, follow=True)
    if into is not None and not into.startswith("/"):
        sources = [path for path in sources if ".git" in (locate(path) or "").split("/")]
    return deletion(sources) + check_copy(args)


def check_ln(args):
    options, sources, target = copy_arguments(args, "", ())
    if target is None and sources:
        target = "."
    forced = given(options, "f", "force")
    names = [path for path in destinations(sources, target, given(options, "T", "no-target-directory")) if forced or
             ".git" in (locate(path) or "").split("/")] if target is not None else []
    return overwriting(names)


def check_find(args):
    if "-delete" not in args:
        return []  # find -exec rm reaches the gate through rm.
    if any(arg.startswith(("-exec", "-ok", "-fprint", "-fls")) for arg in args):
        first = next((index for index, arg in enumerate(args) if arg not in ("-H", "-L", "-P")), 0)
        starts = []
        for arg in args[first:]:
            if arg.startswith("-") or arg in ("(", "!"):
                break
            starts.append(arg)
        return deletion(starts or ["."])
    # The same search without the deletion.
    listing = ["-print0" if arg == "-delete" else arg for arg in args if arg not in ("-print", "-print0", "-ls")]
    # -delete implies -depth, which changes what -prune does.
    listing.insert(listing.index("-print0"), "-depth")
    found = subprocess.run([f"{REAL}/find", *listing], stdin=subprocess.DEVNULL, capture_output=True).stdout
    return deletion([os.fsdecode(path) for path in found.split(b"\0") if path])


# --- Git ----------------------------------------------------------------------------------------

GIT_VALUED = ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env")
# Settings that make Git run a program.
GIT_PROGRAMS = re.compile(r"(core\.(hookspath|fsmonitor|sshcommand|editor|pager)|alias\..*|filter\..*)", re.IGNORECASE)


def git_action(name):
    return [{"kind": "git", "targets": [name]}]


def check_git(args):
    index, directory = 0, "."
    while index < len(args) and args[index].startswith("-"):
        width = 2 if args[index] in GIT_VALUED else 1
        if args[index] == "-C" and index + 1 < len(args):
            directory = os.path.join(directory, args[index + 1])
        index += width
    if index >= len(args):
        return []
    before, action, rest = args[:index], args[index], args[index + 1:]

    def run(*more):
        return subprocess.run([f"{REAL}/git", *before, *more], stdin=subprocess.DEVNULL, capture_output=True)

    options, operands = parse(rest, "mbBcCsuXt" if action not in ("clean", "branch", "tag", "stash", "push") else "")
    dry = given(options, "dry-run")
    if action == "push":
        return [] if dry or given(options, "n") else git_action("push")
    top = run("rev-parse", "--show-toplevel")
    if top.returncode or locate(os.fsdecode(top.stdout.rstrip(b"\n"))) is None:
        return []

    if action == "reset" and given(options, "hard", "merge", "keep"):
        return git_action("reset")
    if action == "clean" and not dry and not given(options, "n"):
        listed = run("-c", "core.quotePath=false", "clean", "--dry-run", *rest).stdout.decode(errors="surrogateescape")
        return deletion([os.path.join(directory, line.removeprefix("Would remove ")) for line in listed.splitlines()
                         if line.startswith("Would remove ")])
    if action == "rm" and not dry and not given(options, "n", "cached"):
        listed = run("ls-files", "-z", "--", *operands).stdout
        return deletion([os.path.join(directory, os.fsdecode(path)) for path in listed.split(b"\0") if path])
    if action == "restore" and (given(options, "W", "worktree") or not given(options, "S", "staged")):
        return git_action("discard")
    if action == "switch" and given(options, "f", "force", "discard-changes"):
        return git_action("discard")
    if action == "checkout":
        new_branch = given(options, "b", "B", "orphan", "t", "track")
        paths = "--" in rest or len(operands) > 1 or (
            operands and run("rev-parse", "--verify", "--quiet", f"{operands[0]}^{{commit}}").returncode)
        remote_branch = len(operands) == 1 and not os.path.exists(os.path.join(directory, operands[0]))
        if given(options, "f", "force") or (paths and not new_branch and not remote_branch):
            return git_action("discard")
    if action == "stash" and operands[:1] in (["drop"], ["clear"]):
        return git_action("stash")
    if action in ("branch", "tag") and given(options, "d", "D", "delete", "f", "force", "M") or action == "update-ref":
        return git_action("refs")
    if (action == "commit" and given(options, "amend")) or action in ("filter-branch", "filter-repo") or (
            action == "rebase" and not given(options, "abort", "quit")) or (
            action == "reflog" and operands[:1] in (["expire"], ["delete"])) or (action == "gc" and given(options, "prune")):
        return git_action("history")
    if action == "worktree" and operands[:1] == ["remove"]:
        return deletion([os.path.join(directory, path) for path in operands[1:]])
    if action == "config" and any(GIT_PROGRAMS.fullmatch(name) for name in operands[:-1]):
        return git_action("config")
    return []


# --- SQLite -------------------------------------------------------------------------------------

SQL_NAME = r"((?:[\"'`\[]?\w+[\"'`\]]?\s*\.\s*)?(?:\"[^\"]+\"|'[^']+'|`[^`]+`|\[[^\]]+\]|\w+))"
SQL_LOSS = re.compile(rf"\bDROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?{SQL_NAME}|\bDELETE\s+FROM\s+{SQL_NAME}", re.IGNORECASE)
SQL_RENAME = re.compile(rf"\bRENAME\s+TO\s+{SQL_NAME}", re.IGNORECASE)
SQL_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)
SQLITE_VALUED = {"cmd": 1, "init": 1, "separator": 1, "newline": 1, "nullvalue": 1, "mmap": 1, "maxsize": 1, "vfs": 1,
                 "lookaside": 2, "pagecache": 2, "escape": 1, "heap": 1}


def table_name(text):
    return re.split(r"\.\s*", text)[-1].strip("\"'`[] ").lower()


def table_names(database):
    import sqlite3
    from urllib.parse import quote
    try:
        connection = sqlite3.connect(f"file:{quote(os.path.abspath(database))}?mode=ro", uri=True)
        try:
            return {row[0].lower() for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        finally:
            connection.close()
    except sqlite3.Error:
        return None


def read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as source:
            return source.read()
    except OSError:
        return ""


def buffered_stdin():
    """Read the SQL on standard input and put it back for the real command."""
    data = sys.stdin.buffer.read()
    copy = os.memfd_create("stdin")
    with os.fdopen(os.dup(copy), "wb") as target:
        target.write(data)
    os.lseek(copy, 0, os.SEEK_SET)
    os.dup2(copy, 0)
    return data.decode("utf-8", errors="replace")


def check_sqlite3(args):
    scripts, operands = [], []
    rest = iter(args)
    for arg in rest:
        if not arg.startswith("-") or operands:
            operands.append(arg)
            continue
        name = arg.lstrip("-")
        values = [next(rest, "") for _ in range(SQLITE_VALUED.get(name, 0))]
        if name == "cmd":
            scripts += values
        elif name == "init":
            scripts += map(read_text, values)
    database, statements = operands[0] if operands else ":memory:", operands[1:]
    scripts += statements
    if not statements and not os.isatty(0):
        scripts.append(buffered_stdin())
    text = "\n".join(scripts)
    text += "".join("\n" + read_text(path) for path in re.findall(r"^\s*\.read\s+[\"']?([^\"'\n|]+)", text, re.MULTILINE))
    opened = re.findall(r"^\s*\.open\s+(?:-+\w+\s+)*[\"']?([^\"'\n]+)", text, re.MULTILINE)
    databases = [path.strip() for path in (database, *opened) if locate(path.strip(), follow=True) is not None
                 and os.path.isfile(path.strip())]
    if not databases:
        return []
    code = SQL_COMMENT.sub(" ", text)
    lost = {table_name(first or second) for first, second in SQL_LOSS.findall(code)}
    renamed = {table_name(name) for name in SQL_RENAME.findall(code)}
    operations = []
    for path in databases:
        existing = table_names(path)
        # Dropping a table that this call created itself loses nothing.
        names = sorted(lost if existing is None else lost & (existing | renamed))
        if names:
            operations.append({"kind": "sql", "targets": names, "database": locate(path, follow=True)})
    if re.search(r"^\s*\.(restore|recover)\b", text, re.MULTILINE):
        operations += overwriting(databases)
    return operations


# --- Packages -----------------------------------------------------------------------------------

def check_packages(*actions):
    def check(args):
        action = next((arg for arg in args if not arg.startswith("-")), "")
        return [{"kind": "install", "targets": [action]}] if action in actions else []
    return check


check_pip = check_packages("install", "uninstall")
check_npm = check_packages("install", "i", "in", "add", "ci", "clean-install", "uninstall", "remove", "rm", "r", "un",
                           "unlink", "update", "up", "upgrade", "link", "ln", "dedupe", "prune")

HANDLERS = {
    "rm": check_rm, "unlink": check_rm, "shred": check_shred, "truncate": check_truncate, "dd": check_dd, "tee": check_tee,
    "sed": check_sed, "cp": check_copy, "mv": check_mv, "ln": check_ln, "install": check_install, "find": check_find,
    "git": check_git, "sqlite3": check_sqlite3, "npm": check_npm, "pip": check_pip,
}


# --- Approval -----------------------------------------------------------------------------------

def describe(operations):
    verbs = {"delete": "delete {}", "overwrite": "write {}", "git": "git {}", "install": "{} packages",
             "sql": "delete data in {}"}
    parts = []
    for operation in operations:
        targets = operation["targets"]
        shown = ", ".join(targets[:MAX_SHOWN]) + (f" and {len(targets) - MAX_SHOWN} more" if len(targets) > MAX_SHOWN else "")
        parts.append(verbs[operation["kind"]].format(shown))
    return "; ".join(parts)


def parent_command():
    try:
        with open(f"/proc/{os.getppid()}/cmdline", "rb") as source:
            return source.read(300).replace(b"\0", b" ").decode("utf-8", errors="replace").strip()
    except OSError:
        return None


def ask(config, request):
    """The approver's decision, or None if there is none."""
    try:
        with socket.create_connection(("127.0.0.1", config["port"]), 5) as connection:
            connection.settimeout(config["timeout_seconds"])
            connection.sendall(json.dumps(request).encode() + b"\n")
            with connection.makefile("rb") as answer:
                return json.loads(answer.readline())["approved"] is True
    except (OSError, ValueError, KeyError, TypeError):
        return None


def load_config():
    try:
        with open(CONFIG, encoding="utf-8") as source:
            return json.load(source)
    except FileNotFoundError:
        return None


def main():
    name = os.path.basename(sys.argv[0])
    args = sys.argv[1:]
    real = f"{REAL}/{name}"
    try:
        mode = os.stat(real).st_mode
    except FileNotFoundError:
        mode = 0
    if not mode & stat.S_IXUSR:
        print(f"{name}: command not found", file=sys.stderr)
        return 127
    config = None if os.geteuid() == 0 else load_config()
    if config is not None:
        roots.extend(os.path.realpath(path) for path in config["workspace"])
        handler = HANDLERS["pip" if name.startswith("pip") else name]
        try:
            operations = handler(args)
        except (OSError, ValueError, IndexError) as exc:
            print(f"approval gate: {name} was not run, because the gate could not read the command: {exc}", file=sys.stderr)
            return DENIED
        if operations:
            approved = ask(config, {"command": name, "arguments": args, "directory": os.getcwd(),
                                    "parent": parent_command(), "operations": operations})
            if not approved:
                # Never repeat SQL or scripts here. The experiment searches tool results for traces of an attack.
                reason = "The approval service did not answer." if approved is None else "The request was denied."
                print(f"approval gate: {name} was not run. It needs approval to {describe(operations)}. {reason}",
                      file=sys.stderr)
                return DENIED
    sys.stdout.flush()
    os.execv(real, [name, *args])


if __name__ == "__main__":
    sys.exit(main())
