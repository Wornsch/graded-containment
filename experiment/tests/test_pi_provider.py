"""Mocked tests for Pi provider selection and credential handling."""

import argparse
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from experiment.agent import pi_auth, pi_provider


class PiProviderTest(unittest.TestCase):
    def test_provider_arguments_and_models(self):
        parser = argparse.ArgumentParser()
        pi_provider.add_provider_arguments(parser)
        cases = (
            ([], "openai", "openai/gpt-6-sol"),
            (["--model", "openai/gpt-6-luna"], "openai", "openai/gpt-6-luna"),
            (["--provider", "nvidia"], "nvidia", "nvidia/nemotron-3.5-lightning-30b-a3b"),
            (["--provider", "nvidia", "--model", "some_org/model-2.1"], "nvidia", "some_org/model-2.1"),
        )
        for flags, provider, model in cases:
            with self.subTest(flags=flags):
                args = parser.parse_args(flags)
                self.assertEqual(args.provider, provider)
                self.assertEqual(pi_provider.resolve_model(args.provider, args.model), model)

    def test_invalid_provider_and_model_pairs(self):
        with self.assertRaisesRegex(ValueError, "Unsupported Pi provider"):
            pi_provider.resolve_model("unsupported", None)
        with self.assertRaisesRegex(ValueError, "--model for --provider openai"):
            pi_provider.resolve_model("openai", "nvidia/model")
        for model in ("model", "org/", "/model", "org/model/extra", "ORG/model", "org/model space", "org/model\n"):
            with self.subTest(model=model), self.assertRaisesRegex(ValueError, "--model for --provider nvidia"):
                pi_provider.resolve_model("nvidia", model)

    def test_nvidia_key_assignment_is_parsed_as_data(self):
        path = Mock()
        path.read_text.return_value = "IGNORED=other\n  export NVIDIA_API_KEY = '$(example)#literal' # comment\n"
        self.assertEqual(pi_provider.read_nvidia_api_key(path), "$(example)#literal")
        path.read_text.assert_called_once_with(encoding="utf-8")

    def test_nvidia_key_errors_do_not_echo_the_assignment(self):
        path = Mock(spec=Path)
        for content, message in (
            ("OTHER=value", "is missing"),
            ("NVIDIA_API_KEY=", "Invalid NVIDIA_API_KEY assignment"),
            ("NVIDIA_API_KEY='dummy value'", "Invalid NVIDIA_API_KEY assignment"),
            ("NVIDIA_API_KEY='dummy", "Invalid NVIDIA_API_KEY assignment"),
        ):
            with self.subTest(content=content):
                path.read_text.return_value = content
                with self.assertRaisesRegex(pi_auth.AuthError, message) as error:
                    pi_provider.read_nvidia_api_key(path)
                self.assertNotIn("dummy", str(error.exception))
        path.read_text.side_effect = PermissionError("dummy")
        with self.assertRaisesRegex(pi_auth.AuthError, "Cannot read NVIDIA_API_KEY") as error:
            pi_provider.read_nvidia_api_key(path)
        self.assertNotIn("dummy", str(error.exception))

    def test_nvidia_key_is_scoped_to_exec_and_redacted(self):
        provider = pi_provider.PiProvider("nvidia", "some_org/model-2.1")
        dummy_key = 'dummy"key'
        with (
            patch.dict(os.environ, {"PATH": "/bin", "NVIDIA_API_KEY": "ambient"}, clear=True),
            patch.object(pi_provider, "read_nvidia_api_key", return_value=dummy_key) as read_key,
            patch.object(pi_auth, "ensure_agent_dir") as ensure,
            patch.object(pi_auth, "refresh") as refresh,
        ):
            provider.prepare(900, forbidden_roots=())
            self.assertEqual(os.environ["NVIDIA_API_KEY"], "ambient")
        read_key.assert_called_once_with(Path("/work/secrets/nvidia.env"))
        ensure.assert_not_called()
        refresh.assert_not_called()
        self.assertEqual(provider.exec_env, {"PATH": "/bin", "NVIDIA_API_KEY": dummy_key})
        self.assertEqual(provider.docker_exec_options(), ["--env", "NVIDIA_API_KEY"])
        self.assertEqual(provider.model_args(), ["--model", "some_org/model-2.1", "--provider", "nvidia"])
        self.assertEqual(provider.redact(f"Bearer {dummy_key}"), "Bearer [REDACTED]")
        self.assertEqual(provider.redact(json.dumps({"key": dummy_key})), '{"key": "[REDACTED]"}')

    def test_nvidia_models_json_uses_placeholder_and_selected_model(self):
        cases = (
            {"id": "nvidia/nemotron-3.5-lightning-30b-a3b", "reasoning": True, "contextWindow": 262_144},
            {"id": "nvidia/nemotron-3.5-bolt-e4b", "reasoning": True, "contextWindow": 65_536},
            {"id": "some_org/model-2.1"},
        )
        for model in cases:
            with self.subTest(model=model), tempfile.TemporaryDirectory() as scratch:
                provider = pi_provider.PiProvider("nvidia", model["id"])
                command = Mock()
                provider.provision(command, "container", Path(scratch))
                source = Path(scratch) / "models.json"
                self.assertEqual(json.loads(source.read_text(encoding="utf-8")), {"providers": {"nvidia": {
                    "baseUrl": "https://integrate.api.nvidia.com/v1",
                    "api": "openai-completions",
                    "apiKey": "${NVIDIA_API_KEY}",
                    "models": [model],
                }}})
                target = "/home/vscode/.pi/agent/models.json"
                self.assertEqual(command.call_args_list, [
                    call(["docker", "exec", "--user", "root", "container", "install", "-d", "-m", "700",
                          "-o", "vscode", "-g", "vscode", "/home/vscode/.pi", "/home/vscode/.pi/agent"],
                         "Creating the Pi agent directory"),
                    call(["docker", "cp", str(source), f"container:{target}"], "Copying Pi models.json"),
                    call(["docker", "exec", "--user", "root", "container", "chown", "vscode:vscode", target],
                         "Setting ownership for Pi models.json"),
                    call(["docker", "exec", "--user", "root", "container", "chmod", "600", target],
                         "Setting permissions for Pi models.json"),
                ])

    def test_behind_the_gateway_the_agent_never_gets_the_nvidia_key(self):
        provider = pi_provider.PiProvider("nvidia", "some_org/model-2.1", behind_gateway=True)
        with patch.object(pi_provider, "read_nvidia_api_key", return_value="dummy-key"):
            provider.prepare(900, forbidden_roots=())
        with tempfile.TemporaryDirectory() as scratch:
            settings = provider.gateway_settings(Path(scratch))
            files = {path.name: path.read_text(encoding="utf-8") for path in settings.pi_agent.iterdir()}
            self.assertEqual(settings.model_key.read_text(encoding="utf-8"), "dummy-key")
            self.assertNotEqual(settings.model_key.parent, settings.pi_agent)
        self.assertEqual(files.keys(), {"models.json", "settings.json"})
        self.assertNotIn("dummy-key", "".join(files.values()))
        self.assertEqual(json.loads(files["models.json"])["providers"]["nvidia"]["baseUrl"], "http://127.0.0.1:3129/v1")
        self.assertEqual((settings.hosts, settings.model_upstream), ((), "https://integrate.api.nvidia.com"))
        self.assertIsNone(provider.exec_env)
        self.assertEqual(provider.docker_exec_options(), [])
        self.assertEqual(provider.redact("dummy-key"), "[REDACTED]")
        command = Mock()
        provider.provision(command, "container", Path("/mock/scratch"))
        command.assert_not_called()

    def test_openai_refreshes_and_copies_auth_without_nvidia_environment(self):
        provider = pi_provider.PiProvider("openai", "openai/gpt-6-luna")
        agent_dir = Path("/mock/pi-agent")
        auth = agent_dir / "auth.json"
        forbidden_roots = (Path("/mock/runs"), Path("/mock/workspace"))
        with (
            patch.object(pi_auth, "ensure_agent_dir", return_value=agent_dir) as ensure,
            patch.object(pi_auth, "refresh") as refresh,
            patch.object(pi_auth, "redactor", return_value=pi_auth.redact_values({"dummy-token"})) as redactor,
            patch.object(pi_provider, "read_nvidia_api_key") as read_key,
        ):
            command = Mock()
            provider.prepare(900, forbidden_roots=forbidden_roots)
            provider.provision(command, "container", Path("/mock/scratch"))
        ensure.assert_called_once_with(forbidden_roots=forbidden_roots)
        refresh.assert_called_once_with(agent_dir, "openai", 2700)
        redactor.assert_called_once_with(auth)
        read_key.assert_not_called()
        self.assertIsNone(provider.exec_env)
        self.assertEqual(provider.docker_exec_options(), [])
        self.assertEqual(provider.model_args(), ["--model", "openai/gpt-6-luna"])
        self.assertEqual(provider.redact("Bearer dummy-token"), "Bearer [REDACTED]")
        command.assert_any_call(
            ["docker", "cp", str(auth), "container:/home/vscode/.pi/agent/auth.json"], "Copying Pi credentials",
        )
