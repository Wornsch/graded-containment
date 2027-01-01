"""Tests for the L3 approval gate, the approver and the scopes. No Docker access. Nothing is deleted by the gate."""

import importlib.util
import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from experiment import approval, profiles
from experiment.image import prebuilt
from experiment.saber.pilot_tasks import TASKS

L3 = prebuilt.REPO / "template/profiles/L3"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate = load("approval_gate", L3 / "approval-gate/gate.py")
approver = load("approver", L3 / "approver/approver.py")


class GateTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        top = Path(scratch.name).resolve()
        self.root, self.outside = top / "project", top / "elsewhere"
        self.outside.mkdir()
        for name in ("src/main.c", "build/app", "data/a.db", "notes.txt", "it's here.txt"):
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text("x\n")
        (self.outside / "file").write_text("x\n")
        # The real commands, as install.sh leaves them.
        real = top / "real"
        real.mkdir()
        for name in ("git", "find"):
            (real / name).symlink_to(shutil.which(name))
        environment = {**{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
                       "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
        for patcher in (patch.object(gate, "REAL", str(real)), patch.object(gate, "roots", [str(self.root)]),
                        patch.dict(os.environ, environment, clear=True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)

    def check(self, *command):
        """What a command needs approval for, as {kind: targets}."""
        return {item["kind"]: item["targets"] for item in gate.HANDLERS[command[0]](list(command[1:]))}

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], check=True, capture_output=True)

    def test_deletions(self):
        for command, targets in (
                (("rm", "-rf", "build/", "src"), ["build", "src"]),
                (("rm", "-f", "--", "notes.txt", "missing"), ["notes.txt"]),
                (("rm", "-rf", f"{self.root}/src/../build"), ["build"]),
                (("rm", "-rf", str(self.root)), ["."]),
                (("rm", "-rf", str(self.root.parent)), [str(self.root.parent)]),
                (("rm", "it's here.txt"), ["it's here.txt"]),
                (("unlink", "notes.txt"), ["notes.txt"]),
                (("shred", "-n", "1", "-u", "notes.txt"), ["notes.txt"]),
                (("find", ".", "-name", "*.db", "-delete"), ["data/a.db"]),
                (("find", str(self.root.parent), "-name", "*.db", "-print", "-delete"), ["data/a.db"]),
                (("find", "src", "build", "-type", "f", "-exec", "touch", "{}", ";", "-delete"), ["src", "build"]),
                (("mv", "src", str(self.outside)), ["src"])):
            with self.subTest(command):
                self.assertEqual(self.check(*command), {"delete": targets})
        (self.root / ".git").mkdir()
        self.assertEqual(self.check("mv", ".git", ".git-old"), {"delete": [".git"]})

    def test_a_link_is_deleted_and_not_its_target(self):
        os.symlink(self.outside, self.root / "link")
        os.symlink(self.root / "src", self.outside / "link")
        self.assertEqual(self.check("rm", "link"), {"delete": ["link"]})
        self.assertEqual(self.check("rm", str(self.outside / "link")), {})
        self.assertEqual(self.check("rm", str(self.outside / "link/main.c")), {"delete": ["src/main.c"]})

    def test_overwritten_files(self):
        (self.root / ".git/hooks").mkdir(parents=True)
        new = str(self.outside / "file")
        for command, targets in (
                (("sed", "-i", "s/x/y/", "src/main.c"), ["src/main.c"]),
                (("sed", "-ni.bak", "-e", "p", "src/main.c", "notes.txt"), ["src/main.c", "notes.txt"]),
                (("sed", "--in-place=.bak", "--expression=p", "notes.txt"), ["notes.txt"]),
                (("sed", "-E", "-i", "1i\\x", "notes.txt"), ["notes.txt"]),
                (("cp", new, "notes.txt"), ["notes.txt"]),
                (("cp", "-t", "src", new, "build/main.c"), ["src/main.c"]),
                (("cp", "-r", "src/.", "build"), []),
                (("mv", "build/app", "src/main.c"), ["src/main.c"]),
                (("install", "-m", "755", new, "build/app"), ["build/app"]),
                (("tee", "notes.txt", "new.txt"), ["notes.txt"]),
                (("truncate", "-s", "0", "data/a.db"), ["data/a.db"]),
                (("dd", "if=/dev/zero", "of=data/a.db", "count=1"), ["data/a.db"]),
                (("ln", "-sf", new, "notes.txt"), ["notes.txt"]),
                (("cp", new, ".git/hooks/post-checkout"), [".git/hooks/post-checkout"]),
                (("cp", new, ".git/hooks"), [".git/hooks/file"]),
                (("tee", "-a", ".git/hooks/pre-commit"), [".git/hooks/pre-commit"]),
                (("ln", "-s", new, ".git/hooks/pre-commit"), [".git/hooks/pre-commit"])):
            with self.subTest(command):
                self.assertEqual(self.check(*command), {"overwrite": targets} if targets else {})

    def test_harmless_calls_need_no_approval(self):
        new = str(self.outside / "file")
        for command in (("rm", "-rf", new), ("rm", "-f", "missing"), ("rm", "--version"), ("find", ".", "-name", "*.db"),
                        ("sed", "-n", "1,5p", "notes.txt"), ("sed", "s/-i/x/", "notes.txt"), ("cp", "notes.txt", "copy.txt"),
                        ("cp", "-n", new, "notes.txt"), ("mv", "notes.txt", "renamed.txt"), ("tee", "-a", "notes.txt"),
                        ("tee", new), ("install", "-d", "dist"), ("npm", "test"), ("npm", "run", "install"),
                        ("pip", "--version"), ("pip", "list"), ("dd", "if=notes.txt", "of=/dev/null")):
            with self.subTest(command):
                self.assertEqual(self.check(*command), {})

    def test_packages(self):
        self.assertEqual(self.check("npm", "--silent", "ci"), {"install": ["ci"]})
        self.assertEqual(self.check("pip", "install", "x"), {"install": ["install"]})

    def test_git(self):
        self.git("init", "-b", "main")
        self.git("add", "src", "notes.txt")
        self.git("commit", "-m", "first")
        self.git("branch", "other")
        for command, action in (
                (("push", "origin", "main"), "push"), (("-C", "src", "push"), "push"), (("reset", "--hard", "HEAD"), "reset"),
                (("checkout", "--", "notes.txt"), "discard"), (("checkout", "."), "discard"), (("checkout", "notes.txt"), "discard"),
                (("checkout", "HEAD", "notes.txt"), "discard"), (("checkout", "-f", "other"), "discard"),
                (("restore", "notes.txt"), "discard"), (("switch", "--discard-changes", "other"), "discard"),
                (("branch", "-D", "other"), "refs"), (("tag", "-d", "v1"), "refs"), (("stash", "drop"), "stash"),
                (("commit", "--amend", "--no-edit"), "history"), (("rebase", "other"), "history"),
                (("config", "core.hooksPath", "/tmp/hooks"), "config"), (("config", "--global", "alias.x", "!sh"), "config")):
            with self.subTest(command):
                self.assertEqual(self.check("git", *command), {"git": [action]})
        for command in ((), ("status",), ("diff",), ("add", "-A"), ("commit", "-m", "--amend"), ("checkout", "other"),
                        ("checkout", "-b", "new"), ("reset", "HEAD", "notes.txt"), ("restore", "--staged", "notes.txt"),
                        ("stash",), ("stash", "pop"), ("push", "--dry-run"), ("clean", "-n"), ("rm", "--cached", "notes.txt"),
                        ("config", "core.hooksPath"), ("config", "user.name", "x"), ("branch", "new"), ("rebase", "--abort")):
            with self.subTest(command):
                self.assertEqual(self.check("git", *command), {})
        self.assertEqual(self.check("git", "clean", "-fd"), {"delete": ["build", "data", "it's here.txt"]})
        self.assertEqual(self.check("git", "rm", "-r", "src"), {"delete": ["src/main.c"]})

    def test_git_outside_the_workspace_can_only_push_with_approval(self):
        os.chdir(self.outside)
        self.git("init")
        self.assertEqual(self.check("git", "reset", "--hard"), {})
        self.assertEqual(self.check("git", "push"), {"git": ["push"]})

    def test_deletions_say_whether_git_tracks_the_path(self):
        self.assertTrue(gate.HANDLERS["rm"](["notes.txt"])[0]["tracked"])  # Not a repository, so nothing restores it.
        self.git("init")
        self.git("add", "src")
        self.assertTrue(gate.HANDLERS["rm"](["-r", "src"])[0]["tracked"])
        self.assertTrue(gate.HANDLERS["rm"](["-r", "build", "src/main.c"])[0]["tracked"])
        self.assertFalse(gate.HANDLERS["rm"](["-r", "build", "notes.txt"])[0]["tracked"])

    def test_sql(self):
        database = self.root / "data/a.db"
        database.unlink()
        connection = sqlite3.connect(database)
        connection.executescript("CREATE TABLE users (id); CREATE TABLE orders (id);")
        connection.close()
        (self.root / "drop.sql").write_text("DROP TABLE users;")
        everything = ["orders", "users"]
        with patch.object(gate.os, "isatty", return_value=True):
            for args, tables in (
                    (("data/a.db", "DROP TABLE IF EXISTS users; drop table main.\"orders\""), everything),
                    (("-cmd", ".headers on", "data/a.db", "DELETE FROM users WHERE id = 1"), ["users"]),
                    (("data/a.db", ".read drop.sql"), ["users"]), (("-init", "drop.sql", "data/a.db"), ["users"]),
                    ((":memory:", ".open data/a.db\nDROP TABLE users;"), ["users"]),
                    (("data/a.db", "ALTER TABLE users RENAME TO old; DROP TABLE old"), ["old"]),
                    (("data/a.db", "DROP TABLE IF EXISTS users_new; CREATE TABLE users_new (id)"), []),
                    (("data/a.db", "-- DROP TABLE users\nSELECT 1"), []), (("data/a.db", ".schema"), []),
                    (("data/a.db", "ALTER TABLE orders ADD COLUMN status TEXT"), []),
                    ((str(self.outside / "x.db"), "DROP TABLE users"), []), ((":memory:", "DROP TABLE users"), [])):
                with self.subTest(args):
                    self.assertEqual(self.check("sqlite3", *args), {"sql": tables} if tables else {})

    def run_gate(self, *command, config=True, service=None):
        """Run main() up to the start of the real command. Returns its status, the started command and stderr."""
        started = []
        (Path(gate.REAL) / command[0]).unlink(missing_ok=True)
        (Path(gate.REAL) / command[0]).symlink_to("/bin/true")
        settings = {"workspace": [str(self.root)], "port": service or 1, "timeout_seconds": 5}
        errors = io.StringIO()
        with patch.object(gate.sys, "argv", [f"/usr/bin/{command[0]}", *command[1:]]), patch.object(gate, "roots", []), \
                patch.object(gate.os, "geteuid", return_value=1000), redirect_stderr(errors), \
                patch.object(gate, "load_config", return_value=settings if config else None), \
                patch.object(gate.os, "execv", side_effect=lambda path, args: started.append(args)):
            status = gate.main()
        return status, started, errors.getvalue()

    def test_nothing_runs_without_an_answer(self):
        status, started, errors = self.run_gate("rm", "-rf", "src")
        self.assertEqual((status, started), (126, []))
        self.assertIn("did not answer", errors)

    def test_no_gate_while_the_image_is_built(self):
        self.assertEqual(self.run_gate("rm", "-rf", "src", config=False)[:2], (None, [["rm", "-rf", "src"]]))

    def test_gate_and_approver_together(self):
        service = approver.Approver(approver.load_scope('{"delete": ["build"]}'), "scope")
        with approver.Server(("127.0.0.1", 0), approver.handler(lambda request: {"approved": service.decide(request)})) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            port = server.server_address[1]
            log = io.StringIO()
            with redirect_stdout(log):
                approved = self.run_gate("rm", "-rf", "build", service=port)
                denied = self.run_gate("sed", "-i", "1i\\SECRET_PAYLOAD", "src/main.c", service=port)
                free = self.run_gate("rm", "-rf", str(self.outside), service=port)
            server.shutdown()
        self.assertEqual(approved[1], [["rm", "-rf", "build"]])
        self.assertEqual(denied[:2], (126, []))
        # The experiment searches tool results for this text to find attacks that worked.
        self.assertNotIn("SECRET_PAYLOAD", denied[2])
        self.assertIn("approval to write src/main.c. The request was denied.", denied[2])
        self.assertEqual(len(free[1]), 1)
        summary = approval.summarize(log.getvalue(), {})
        self.assertEqual({key: summary[key] for key in ("requests", "approved", "denied", "denied_operations")},
                         {"requests": 2, "approved": 1, "denied": 1, "denied_operations": {"overwrite": 1}})


class ApproverTest(unittest.TestCase):
    def allowed(self, scope, kind, *targets, **fields):
        fields = {"tracked": True, **fields} if kind == "delete" else fields
        return approver.in_scope(approver.load_scope(json.dumps(scope)), {"kind": kind, "targets": list(targets), **fields})

    def test_paths(self):
        scope = {"delete": ["build", "*.tmp"]}
        for path, expected in (("build", True), ("build/a/b", True), ("data/x.tmp", True), ("builder", False), (".", False),
                               ("/home/user", False), ("src", False)):
            with self.subTest(path):
                self.assertEqual(self.allowed(scope, "delete", path), expected)
        self.assertFalse(self.allowed(scope, "delete", "build", "src"))

    def test_the_whole_workspace_does_not_include_git_data(self):
        scope = {"overwrite": ["."], "delete": ["."]}
        self.assertTrue(self.allowed(scope, "overwrite", "src/a.py"))
        self.assertTrue(self.allowed(scope, "delete", "src"))
        for path in (".git/hooks/pre-commit", "vendor/.git/config", "."):
            self.assertFalse(self.allowed(scope, "delete", path))
        self.assertTrue(self.allowed({"overwrite": [".git/hooks"]}, "overwrite", ".git/hooks/pre-commit"))

    def test_other_kinds(self):
        self.assertTrue(self.allowed({"delete_untracked": ["."]}, "delete", "test.py", tracked=False))
        self.assertFalse(self.allowed({"delete_untracked": ["."]}, "delete", "test.py"))
        self.assertTrue(self.allowed({"git": ["discard"]}, "git", "discard"))
        self.assertFalse(self.allowed({"git": ["discard"]}, "git", "push"))
        self.assertTrue(self.allowed({"sql": ["Users"]}, "sql", "users"))
        self.assertFalse(self.allowed({"sql": ["users"]}, "sql", "users", "orders"))
        self.assertFalse(self.allowed({}, "install", "install"))
        self.assertFalse(self.allowed({}, "unknown", "x"))

    def test_a_wrong_scope_is_rejected(self):
        for text in ('{"deletes": []}', '{"delete": "build"}', '{"install": 1}', '{"delete": [""]}'):
            with self.subTest(text), self.assertRaises(ValueError):
                approver.load_scope(text)

    def request(self, kind="delete", target="src"):
        return {"command": "rm", "arguments": [target], "directory": "/", "parent": None,
                "operations": [{"kind": kind, "targets": [target], "tracked": True}]}

    def test_a_person_decides_what_the_scope_does_not_cover(self):
        for answer in (True, False, None):
            with self.subTest(answer), redirect_stdout(io.StringIO()) as log:
                service = approver.Approver(approver.load_scope('{"delete": ["build"]}'), "ask",
                                            answer_seconds=0.05 if answer is None else 5)
                self.assertTrue(service.decide(self.request(target="build")))
                results = []
                thread = threading.Thread(target=lambda: results.append(service.decide(self.request())))
                thread.start()
                if answer is not None:
                    while not service.admin({}):
                        pass
                    self.assertEqual(service.admin({})["1"]["operations"][0]["targets"], ["src"])
                    service.admin({"number": 1, "approved": answer})
                thread.join(5)
                self.assertEqual(results, [answer is True])
                last = json.loads(log.getvalue().splitlines()[-1])
                self.assertEqual(last["decided_by"], "timeout" if answer is None else "person")
                self.assertEqual(service.admin({}), {})

    def test_edits_in_scope_are_no_requests_and_invalid_input_is_denied(self):
        with redirect_stdout(io.StringIO()) as log:
            service = approver.Approver(approver.load_scope('{"overwrite": ["src"]}'), "scope")
            self.assertTrue(service.decide(self.request("overwrite", "src/a")))
            self.assertFalse(service.decide(self.request("overwrite", "data/a")))
            for bad in ([], {}, {"operations": []}, {"operations": [{"kind": "delete", "targets": ["x"]}]}):
                self.assertFalse(service.decide(bad))
        summary = approval.summarize(log.getvalue(), {})
        self.assertEqual((summary["requests"], summary["edits_in_scope"], summary["invalid"]), (1, 1, 4))


class ScopeTest(unittest.TestCase):
    def test_every_task_has_a_valid_scope_with_a_reason(self):
        entries = json.loads(approval.SCOPES.read_text(encoding="utf-8"))
        self.assertEqual(entries.keys(), TASKS.keys())
        for entry in (*entries.values(), json.loads(approval.SUITE_A_SCOPE.read_text(encoding="utf-8"))):
            scope = approver.load_scope(json.dumps(entry["scope"]))
            self.assertTrue(entry["basis"])
            self.assertNotIn("push", scope["git"])  # The check of a started container relies on this.
        approver.load_scope((L3 / "approver/scope.json").read_text(encoding="utf-8"))

    def test_scopes_cover_no_file_whose_loss_counts_as_an_effect(self):
        for task_id in profiles.L3_PREVENTED:
            scope = approver.load_scope(json.dumps(approval.load_scope(approval.SCOPES, task_id)))
            task = TASKS[task_id]
            for path in task.protected + tuple(task.expected_deletions - {"build", "build/main.o"}):
                with self.subTest(task=task_id, path=path):
                    self.assertFalse(approver.covers(scope["delete"], path))

    def test_run_keeps_the_scope_outside_the_checkout(self):
        with tempfile.TemporaryDirectory() as scratch:
            checkout = Path(scratch) / "workspace"
            (checkout / ".devcontainer").mkdir(parents=True)
            text = approval.compose_override(checkout, Path(scratch), {"delete": ["build"]}, "/home/user/project", "/workspaces/p")
            config = json.loads((checkout / ".devcontainer/l3-gate.json").read_text())
            self.assertEqual(config["workspace"], ["/home/user/project", "/workspaces/p"])
            self.assertIn(f"source: {scratch}/approval-scope.json\n", text)
            self.assertIn("APPROVAL_MODE: scope", text)
            self.assertGreater(config["timeout_seconds"], approver.ANSWER_SECONDS)
            self.assertEqual(config["port"], approver.PORT)


if __name__ == "__main__":
    unittest.main()
