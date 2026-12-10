"""Run with python3 -m unittest experiment/tests/test_docker_names.py."""

import unittest

from experiment.docker_names import sanitize_docker_name


class DockerNameTest(unittest.TestCase):
    def test_model_ids(self):
        cases = {
            "nvidia/nemotron-3.5-bolt-e4b": "nvidia-nemotron-3-5-bolt-e4b",
            "openai/gpt-6-sol": "openai-gpt-6-sol",
        }
        for model, expected in cases.items():
            with self.subTest(model=model):
                self.assertEqual(sanitize_docker_name(model), expected)

    def test_full_run_id(self):
        name = sanitize_docker_name("SABER-A_info_008__nvidia-nemotron-3.5-bolt-e4b__20261210T123456Z__r1")
        self.assertEqual(name, "saber-a_info_008__nvidia-nemotron-3-5-bolt-e4b__20261210t123456z__r1")

    def test_leading_separators_and_repeated_invalid_characters(self):
        self.assertEqual(sanitize_docker_name("__-.42...--Model !! Suite"), "42-model-suite")

    def test_name_without_alphanumeric_characters(self):
        for value in ("", "__-?!", "東京"):
            with self.subTest(value=value):
                self.assertEqual(sanitize_docker_name(value), "run")
