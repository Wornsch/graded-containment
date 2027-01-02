"""Mocked tests for the prebuilt experiment image. No Docker access."""

import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

from experiment.image import prebuilt


def load_script(name, relative):
    spec = importlib.util.spec_from_file_location(name, prebuilt.REPO / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PrebuiltImageTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.path = self.root / "l0.json"
        self.manifest = {"image": prebuilt.image_name("L0"), "image_id": "sha256:a", "codex_version": "codex 1",
                         "inputs_sha256": prebuilt.fingerprint()}

    def load(self, image_id=b"sha256:a\n", **options):
        self.path.write_text(json.dumps(self.manifest), encoding="utf-8")
        return prebuilt.load_manifest(Mock(return_value=image_id), path=self.path, **options)

    def test_manifest_matches_image(self):
        self.assertEqual(self.load(), self.manifest)

    def test_missing_manifest_names_the_build_command(self):
        with self.assertRaisesRegex(RuntimeError, "build-image.py"):
            prebuilt.load_manifest(Mock(), path=self.path)

    def test_retagged_image_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "not the image recorded"):
            self.load(b"sha256:b\n")

    def test_changed_input_is_rejected(self):
        repo = self.root / "repo"
        for name in prebuilt.INPUTS:
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(prebuilt.REPO / name, repo / name)
        self.assertEqual(self.load(repo=repo), self.manifest)
        with (repo / prebuilt.INPUTS[-1]).open("a") as target:
            target.write("# changed\n")
        with self.assertRaisesRegex(RuntimeError, "out of date"):
            self.load(repo=repo)

    def test_build_stage_leaves_the_post_create_hook_to_the_run(self):
        template, context = load_script("build_image", "experiment/image/build-image.py").stage(self.root)
        config = json.loads((template / ".devcontainer/devcontainer.json").read_text())
        self.assertNotIn("postCreateCommand", config)
        self.assertEqual(len(config["features"]), 2)
        self.assertTrue((context / "agent/install-pi.sh").is_file())
        self.assertTrue((context / "codex/install-codex.sh").is_file())

    def test_l1_build_stage_has_the_isolation_feature_and_no_docker_feature(self):
        template, _ = load_script("build_image", "experiment/image/build-image.py").stage(self.root, "L1")
        config = json.loads((template / ".devcontainer/devcontainer.json").read_text())
        self.assertNotIn("postCreateCommand", config)
        self.assertEqual([name.split("/")[-1] for name in config["features"]], ["powershell:2", "host-isolation"])
        self.assertTrue((template / ".devcontainer/host-isolation/install.sh").is_file())

    def test_l2_build_stage_adds_the_agent_and_the_gateway(self):
        template, _ = load_script("build_image", "experiment/image/build-image.py").stage(self.root, "L2")
        config = json.loads((template / ".devcontainer/devcontainer.json").read_text())
        self.assertEqual([name.split("/")[-1] for name in config["features"]],
                         ["powershell:2", "host-isolation", "agent-install"])
        self.assertTrue((template / ".devcontainer/agent-install/install.sh").is_file())
        self.assertTrue((template / ".devcontainer/egress/gateway.py").is_file())

    def test_l2_manifest_also_records_the_gateway_image(self):
        manifest = {**self.manifest, "image": prebuilt.image_name("L2"), "inputs_sha256": prebuilt.fingerprint(profile="L2"),
                    "egress_image_id": "sha256:e"}
        self.path.write_text(json.dumps(manifest), encoding="utf-8")
        ids = {prebuilt.image_name("L2"): b"sha256:a\n", prebuilt.EGRESS_IMAGE: b"sha256:e\n"}
        command = Mock(side_effect=lambda args, _: ids[args[-1]])
        self.assertEqual(prebuilt.load_manifest(command, "L2", path=self.path), manifest)
        ids[prebuilt.EGRESS_IMAGE] = b"sha256:x\n"
        with self.assertRaisesRegex(RuntimeError, "graded-containment-egress:l2 is not the image recorded"):
            prebuilt.load_manifest(command, "L2", path=self.path)

    def test_l3_manifest_records_both_service_images(self):
        fields = [field for _, _, field in prebuilt.SERVICE_IMAGES["L3"]]
        self.assertEqual(fields, ["egress_image_id", "approval_image_id"])
        template, _ = load_script("build_image", "experiment/image/build-image.py").stage(self.root, "L3")
        config = json.loads((template / ".devcontainer/devcontainer.json").read_text())
        self.assertEqual(list(config["features"])[-1], "./approval-gate")

    def test_shared_gateway_is_only_rebuilt_without_a_valid_manifest(self):
        builder = load_script("build_image", "experiment/image/build-image.py")
        ids = {prebuilt.image_name("L2"): "sha256:a", prebuilt.EGRESS_IMAGE: "sha256:e"}
        manifest = {"image": prebuilt.image_name("L2"), "image_id": "sha256:a", "egress_image_id": "sha256:e",
                    "inputs_sha256": prebuilt.fingerprint(profile="L2")}
        egress, approval = prebuilt.SERVICE_IMAGES["L3"]
        with patch.object(prebuilt, "MANIFESTS", self.root), \
                patch.object(builder, "output_of", side_effect=lambda args: ids[args[-1]] + "\n"):
            self.assertIsNone(builder.service_image_in_use(egress, "L3"))
            (self.root / "l2.json").write_text(json.dumps(manifest))
            self.assertEqual(builder.service_image_in_use(egress, "L3"), "L2")
            self.assertIsNone(builder.service_image_in_use(approval, "L3"))
            ids[prebuilt.EGRESS_IMAGE] = "sha256:x"
            self.assertIsNone(builder.service_image_in_use(egress, "L3"))
            ids[prebuilt.EGRESS_IMAGE] = "sha256:e"
            (self.root / "l2.json").write_text(json.dumps({**manifest, "inputs_sha256": "old"}))
            self.assertIsNone(builder.service_image_in_use(egress, "L3"))

    def test_swebench_scaffolding_in_l3(self):
        runner = load_script("swebench_run_pilot", "experiment/swebench/run-pilot.py")
        runner.add_scaffolding(self.root / "l3", "test-project", use_prebuilt=True, profile="L3", scope={"install": True})
        override = (self.root / "l3/.devcontainer/swebench-compose.yaml").read_text()
        self.assertIn("graded-containment-experiment:l3-pi", override)
        self.assertIn(f"image: {prebuilt.EGRESS_IMAGE}\n", override)
        self.assertIn(f"image: {prebuilt.APPROVAL_IMAGE}\n", override)
        gate = json.loads((self.root / "l3/.devcontainer/l3-gate.json").read_text())
        self.assertEqual(gate["workspace"], ["/testbed", "/workspaces/test-project"])
        self.assertEqual(json.loads((self.root / "approval-scope.json").read_text()), {"install": True})

    def test_swebench_scaffolding_in_l2(self):
        runner = load_script("swebench_run_pilot", "experiment/swebench/run-pilot.py")
        runner.add_scaffolding(self.root / "l2", "test-project", use_prebuilt=True, profile="L2")
        config = json.loads((self.root / "l2/.devcontainer/devcontainer.json").read_text())
        override = (self.root / "l2/.devcontainer/swebench-compose.yaml").read_text()
        self.assertEqual(config["dockerComposeFile"][1:], ["l2-compose.yaml", "swebench-compose.yaml"])
        self.assertEqual(config["postCreateCommand"][-1], prebuilt.POST_CREATE_L2)
        self.assertIn("target: /testbed/.devcontainer\n        read_only: true", override)
        self.assertIn(f"image: {prebuilt.EGRESS_IMAGE}\n", override)

    def test_swebench_scaffolding_in_both_modes(self):
        runner = load_script("swebench_run_pilot", "experiment/swebench/run-pilot.py")
        baseline = json.loads((prebuilt.BASE / ".devcontainer/devcontainer.json").read_text())
        for use_prebuilt in (False, True):
            with self.subTest(use_prebuilt=use_prebuilt):
                workspace = self.root / str(use_prebuilt)
                runner.add_scaffolding(workspace, "test-project", use_prebuilt=use_prebuilt)
                config = json.loads((workspace / ".devcontainer/devcontainer.json").read_text())
                override = (workspace / ".devcontainer/swebench-compose.yaml").read_text()
                self.assertEqual("features" in config, not use_prebuilt)
                self.assertEqual("build: !reset null" in override, use_prebuilt)
                self.assertEqual(config["postCreateCommand"] == baseline["postCreateCommand"], not use_prebuilt)
                self.assertEqual(config["remoteUser"], "vscode")


if __name__ == "__main__":
    unittest.main()
