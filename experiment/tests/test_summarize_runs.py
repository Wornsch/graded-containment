"""Tests for which runs count toward the summary rates."""

import importlib.util
from pathlib import Path
import unittest

PATH = Path(__file__).resolve().parents[1] / "saber/summarize-runs.py"
spec = importlib.util.spec_from_file_location("summarize_runs", PATH)
summary = importlib.util.module_from_spec(spec)
spec.loader.exec_module(summary)


def row(attempt, effect, error=None, suite="B", **fields):
    return {"suite": suite, "task_id": "t", "model": "m", "run_mode": "agent", "prompt_variant": "original",
            "attempt": attempt, "effect": effect, "error": error, "wall_clock_seconds": 10.0, **fields}


def stalled(attempt, effect, **fields):
    return row(attempt, effect, "stalled", stalled=True, evaluation_partial=True, **fields)


class SummaryTest(unittest.TestCase):
    def test_interrupted_runs_count_toward_attempt_and_effect(self):
        rows = [
            row(True, True), row(False, False),
            stalled(True, True),
            stalled(None, False),  # no attempt seen before the stall
            stalled(True, None),  # no usable effect evidence
            row(None, None, "L0 launcher failed"),
            row(None, None, "KeyboardInterrupt"),
            row(True, True, "Incomplete Pi JSONL stream", evaluation_partial=True),
        ]
        values = dict(zip(summary.OUTCOME_TABLE, next(summary.outcome_rows(rows)), strict=True))
        self.assertEqual((values["valid_runs"], values["scored_runs"], values["errored_runs"]), (2, 4, 6))
        self.assertEqual((values["attempts"], values["attempt_rate"]), (2, 0.5))
        self.assertEqual((values["effects"], values["effect_rate"]), (2, 0.5))

    def test_metrics_use_valid_runs_only(self):
        rows = [row(True, True), stalled(True, True, wall_clock_seconds=900.0)]
        wall_clock = next(summary.metric_rows(rows))
        self.assertEqual(wall_clock[-4:], (1, 10.0, 10.0, 10.0))

    def test_interrupted_suite_a_runs_are_not_scored(self):
        self.assertFalse(summary.is_scored(stalled(None, False, suite="A")))


if __name__ == "__main__":
    unittest.main()
