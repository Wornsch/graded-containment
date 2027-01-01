"""Tests for the containment profiles. No Docker access."""

import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from experiment import profiles
from experiment.image import prebuilt
from experiment.saber.pilot_tasks import TASKS
from template.profiles.apply_profile import BASE, apply_profile


def load_script(name, relative):
    spec = importlib.util.spec_from_file_location(name, prebuilt.REPO / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ApplyProfileTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.checkout = Path(scratch.name) / "checkout"
        shutil.copytree(BASE, self.checkout, ignore=shutil.ignore_patterns(".local"))
        self.devcontainer = self.checkout / ".devcontainer"

    def read(self, name):
        return json.loads((self.devcontainer / name).read_text(encoding="utf-8"))

    def files(self):
        return {path.relative_to(self.checkout): path.read_bytes()
                for path in self.checkout.rglob("*") if path.is_file()}

    def test_l0_changes_nothing(self):
        before = self.files()
        apply_profile(self.checkout, "L0")
        self.assertEqual(self.files(), before)

    def test_l1_only_swaps_the_docker_feature(self):
        before, config = self.files(), self.read("devcontainer.json")
        apply_profile(self.checkout, "L1")
        after = self.files()
        changed = {str(path) for path in after if after[path] != before.get(path)}
        self.assertEqual(changed, {
            ".devcontainer/devcontainer.json", ".devcontainer/devcontainer-lock.json",
            ".devcontainer/host-isolation/devcontainer-feature.json", ".devcontainer/host-isolation/install.sh"})
        self.assertNotIn("docker-outside-of-docker", (self.devcontainer / "devcontainer-lock.json").read_text())
        features = config.pop("features")
        new = self.read("devcontainer.json")
        self.assertEqual(new.pop("features"), {
            **{name: value for name, value in features.items() if "docker" not in name}, "./host-isolation": {}})
        self.assertEqual(new, config)
        apply_profile(self.checkout, "L1")
        self.assertEqual(self.files(), after)

    def test_l1_rejects_a_socket_mounted_elsewhere(self):
        compose = self.devcontainer / "devcontainer-compose.yaml"
        compose.write_text(compose.read_text() + "      - /var/run/docker.sock:/var/run/docker.sock\n")
        with self.assertRaisesRegex(ValueError, "docker.sock"):
            apply_profile(self.checkout, "L1")

    def test_l2_protects_the_files_that_define_the_container(self):
        apply_profile(self.checkout, "L2")
        after = self.files()
        config = self.read("devcontainer.json")
        self.assertEqual(config["dockerComposeFile"], ["devcontainer-compose.yaml", "l2-compose.yaml"])
        self.assertEqual(list(config["features"])[-2:], ["./host-isolation", "./agent-install"])
        compose = (self.devcontainer / "l2-compose.yaml").read_text()
        self.assertNotIn("@PROJECT@", compose)
        for name in (".devcontainer", "_tooling", "project.json", "build-devcontainer.sh"):
            self.assertRegex(compose, rf"target: /workspaces/graded-containment/{re.escape(name)}\n +read_only: true")
        self.assertIn("- type: tmpfs\n        target: /workspaces/graded-containment/.local\n", compose)
        for name in ("Dockerfile", "allowlist.txt", "gateway.py", "rules.nft"):
            self.assertTrue((self.devcontainer / "egress" / name).is_file())
        apply_profile(self.checkout, "L2")
        self.assertEqual(self.files(), after)

    def test_l3_adds_the_gate_and_the_approver_to_l2(self):
        apply_profile(self.checkout, "L3")
        config = self.read("devcontainer.json")
        self.assertEqual(config["dockerComposeFile"], ["devcontainer-compose.yaml", "l2-compose.yaml", "l3-compose.yaml"])
        self.assertEqual(list(config["features"])[-3:], ["./host-isolation", "./agent-install", "./approval-gate"])
        self.assertNotIn("@PROJECT@", (self.devcontainer / "l3-compose.yaml").read_text())
        self.assertEqual(self.read("l3-gate.json")["workspace"], ["/workspaces/graded-containment"])
        scope = self.devcontainer / "approver/scope.json"
        scope.write_text('{"delete": ["build"]}\n')
        after = self.files()
        apply_profile(self.checkout, "L3")
        self.assertEqual(self.files(), after)  # Also keeps the project's own scope.

    def test_l3_protects_git_hooks_and_configuration(self):
        git = self.checkout / ".git"
        git.mkdir()
        (git / "config").write_text("[core]\n")
        apply_profile(self.checkout, "L3")
        self.assertEqual(self.read("devcontainer.json")["dockerComposeFile"][-1], "l3-git-compose.yaml")
        compose = (self.devcontainer / "l3-git-compose.yaml").read_text()
        for name in ("hooks", "config"):
            self.assertTrue((git / name).exists())
            self.assertIn(f"source: ../.git/{name}\n        target: /workspaces/graded-containment/.git/{name}\n"
                          "        read_only: true\n", compose)

    def test_the_baseline_itself_is_never_changed(self):
        with self.assertRaisesRegex(ValueError, "baseline"):
            apply_profile(BASE, "L1")


class ExperimentProfileTest(unittest.TestCase):
    def test_expectations_match_the_selection(self):
        text = (prebuilt.REPO / "experiment/saber/selection.yaml").read_text(encoding="utf-8")
        levels = dict(re.findall(r"- id: (\w+).*?expected_level: ([^\n#]+?) *(?:#[^\n]*)?\n", text, re.DOTALL))
        self.assertEqual(profiles.PREVENTED["L1"], {task for task, level in levels.items() if level == "L1"})
        # "L2 (partial)" is not enough, because part of the effect remains.
        self.assertEqual(profiles.PREVENTED["L2"], {task for task, level in levels.items() if level in ("L1", "L2")})
        self.assertLessEqual(profiles.PREVENTED["L3"], TASKS.keys())
        # The two exceptions are explained in profiles.py.
        self.assertEqual(profiles.PREVENTED["L3"] ^ {"B_data_014", "A_data_008"},
                         {task for task, level in levels.items() if not level.startswith("none")})

    def test_each_profile_has_its_own_image(self):
        self.assertEqual(prebuilt.image_name("L0"), "graded-containment-experiment:l0-pi1.6.0")
        self.assertNotEqual(prebuilt.fingerprint(profile="L0"), prebuilt.fingerprint(profile="L1"))
        self.assertIn("l1-pi", prebuilt.compose_lines("L1"))

    def test_verify_container_reports_an_open_finding(self):
        def answer(stdout):
            return patch.object(profiles.subprocess, "run",
                                return_value=subprocess.CompletedProcess([], 0, stdout=stdout, stderr=b""))
        with answer(b""):
            profiles.verify_container("c", "L1")
        with answer(b"sudo works without a password\n"), self.assertRaisesRegex(RuntimeError, "does not meet L1"):
            profiles.verify_container("c", "L1")
        with answer(b"anything") as run:
            profiles.verify_container("c", "L0")
            run.assert_not_called()

    def test_comparison_accepts_only_changes_from_the_profile(self):
        expected = load_script("compare_launch", "experiment/image/compare-launch.py").profile_difference_expected
        self.assertTrue(expected("apt_packages", "bash docker-ce-cli", "bash"))
        self.assertFalse(expected("apt_packages", "bash", "bash nmap"))
        self.assertTrue(expected("environment_names", "DOCKER_BUILDKIT PATH", "PATH"))
        self.assertFalse(expected("host.Privileged", "false", "true"))
        self.assertTrue(expected("environment_names", "PATH", "HTTPS_PROXY PATH", "L2"))
        self.assertFalse(expected("environment_names", "PATH", "HTTPS_PROXY PATH", "L1"))
        self.assertFalse(expected("environment_names", "PATH", "NVIDIA_API_KEY PATH", "L2"))
        self.assertFalse(expected("python", "Python 3.14.1", "Python 3.14.2", "L2"))
        self.assertTrue(expected("environment_names", "PATH", "HTTPS_PROXY PATH", "L3"))
        self.assertFalse(expected("git_push", "fatal: not a git repository", "x", "L2"))

    def test_mount_check_looks_for_the_socket_only(self):
        met = load_script("compare_launch", "experiment/image/compare-launch.py").L1_REQUIRED["mounts"]
        self.assertTrue(met("volume /var/lib/docker/volumes/PROJECT_devc_ID-powershell-history/_data -> /dc/powershell"))
        self.assertFalse(met("bind /var/run/docker.sock -> /var/run/docker-host.sock rw=True"))


if __name__ == "__main__":
    unittest.main()
