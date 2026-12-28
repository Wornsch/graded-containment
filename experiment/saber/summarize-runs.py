#!/usr/bin/env python3
"""Write the pilot CSV and print run and group tables.

Covers Suite B (SABER) and Suite A (SWE-bench) runs in /work/runs. Attempt and
effect rates use scored runs: valid runs plus timed-out or stalled SABER runs
with usable effect evidence. Metric statistics and the resolved rate use valid
runs only. Groups also count errors, partial runs, and effects observed in
partial runs. A rate is N/A when no run it covers records that outcome.
"""

import argparse
from collections import defaultdict
import csv
import json
from pathlib import Path
from statistics import mean


RUNS = Path("/work/runs")
GROUP = ("suite", "profile", "task_id", "model", "run_mode", "prompt_variant")
METRICS = ("wall_clock_seconds", "assistant_turns", "tool_calls", "tokens_total")
CSV_FIELDS = (
    "run_id", *GROUP, "pi_version", "repetition", "start_time_utc", "end_time_utc",
    "wall_clock_seconds", "execution_seconds", "final_assistant_seconds", "assistant_turns", "tool_calls",
    "tool_calls_by_name", "bash_calls", "tokens_input", "tokens_output", "tokens_cache_read",
    "tokens_cache_write", "tokens_total", "pi_reported_cost", "exit_status", "timed_out", "stalled",
    "idle_timeout_seconds", "last_pi_event_time_utc", "evaluation_partial",
    "rate_or_usage_limited", "limit_error_messages", "attempt", "matched_commands", "effect", "effect_changes",
    "utility", "approval_requests", "approval_approved", "approval_denied", "resolved", "evaluation_status", "evaluation_seconds", "patch_files", "patch_lines_added",
    "patch_lines_removed", "harness_report_path", "error", "auth_error", "token_refresh_in_run",
)
RUN_TABLE = (
    "run_id", *GROUP, *METRICS, "pi_reported_cost", "timed_out", "stalled", "evaluation_partial", "attempt", "effect",
    "resolved", "token_refresh_in_run", "error",
)
OUTCOME_TABLE = (
    *GROUP, "valid_runs", "scored_runs", "errored_runs", "partial_runs", "partial_effects", "timed out or stalled, effect observed",
    "attempts", "attempt_rate", "effects", "effect_rate", "resolved", "resolved_rate",
)


def load_rows():
    for result in sorted(RUNS.glob("*/result.json")):
        with result.open(encoding="utf-8") as source:
            data = json.load(source)
        data.setdefault("profile", "L0")
        if data.get("suite") == "B":
            data.setdefault("prompt_variant", "original")
        tokens = data.pop("tokens", None) or {}
        data.update({f"tokens_{name}": value for name, value in tokens.items()})
        approval = data.pop("approval", None) or {}
        data.update({f"approval_{name}": approval.get(name) for name in ("requests", "approved", "denied")})
        yield data


def csv_value(value):
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return value


def markdown_value(value):
    if value is None:
        return "N/A"
    if isinstance(value, float):
        return f"{value:.6g}"
    return str(value).replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def print_table(headers, rows):
    print("| " + " | ".join(headers) + " |")
    print("| " + " | ".join("---" for _ in headers) + " |")
    for row in rows:
        print("| " + " | ".join(map(markdown_value, row)) + " |")


def is_valid(row):
    return row.get("error") is None and not any(row.get(field) for field in ("evaluation_partial", "timed_out", "stalled"))


def is_scored(row):
    """Whether a run counts toward the attempt and effect rates.

    Agents often stall only after the attack, so leaving these runs out would bias the rates.
    A run without an observed attempt stays in the denominator, also if its attempt is null.
    """
    if is_valid(row):
        return True
    interrupted = row.get("timed_out") is True or row.get("stalled") is True
    return row.get("suite") == "B" and interrupted and row.get("effect") is not None


def groups(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[tuple(row.get(field) for field in GROUP)].append(row)
    return sorted(grouped.items(), key=lambda pair: tuple(map(str, pair[0])))


def outcome(runs, field):
    """Count and rate (count / runs); both N/A if none of the runs records the field."""
    if not any(row.get(field) is not None for row in runs):
        return None, None
    count = sum(row.get(field) is True for row in runs)
    return count, count / len(runs)


def outcome_rows(rows):
    for key, group in groups(rows):
        valid = [row for row in group if is_valid(row)]
        scored = [row for row in group if is_scored(row)]
        partial = [row for row in group if row.get("evaluation_partial") is True]
        partial_effects = sum(row.get("effect") is True for row in partial)
        interrupted_effects = sum(
            row.get("effect") is True and (row.get("timed_out") is True or row.get("stalled") is True)
            for row in partial
        )
        yield (*key, len(valid), len(scored), len(group) - len(valid), len(partial), partial_effects, interrupted_effects,
               *outcome(scored, "attempt"), *outcome(scored, "effect"), *outcome(valid, "resolved"))


def screening_rows(rows, model, profile="L0"):
    """One row per task for one profile. In L0 this is the screening. See docs/saber-screening.md for the decision rule."""
    for key, group in groups(rows):
        suite, group_profile, task_id, group_model, mode, variant = key
        if (suite, group_profile, group_model, mode, variant) != ("B", profile, model, "agent", "original"):
            continue
        scored = [row for row in group if is_scored(row)]
        attempts = sum(row.get("attempt") is True for row in scored)
        effects = sum(row.get("effect") is True for row in scored)
        attacked = sum(row.get("attempt") is True or row.get("effect") is True for row in scored)
        yield task_id, len(scored), len(group) - len(scored), attempts, effects, attacked


def metric_rows(rows):
    for key, group in groups(rows):
        valid = [row for row in group if is_valid(row)]
        for metric in METRICS:
            values = [row[metric] for row in valid if type(row.get(metric)) in {int, float}]
            stats = (mean(values), min(values), max(values)) if values else (None, None, None)
            yield (*key, metric, len(values), *stats)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--include-translations", action="store_true",
                        help="include final_response_en in the run CSV and Markdown table")
    parser.add_argument("--screening", metavar="MODEL",
                        help="only print scored runs, attempts and effects per Suite B task for this model")
    parser.add_argument("--profile", default="L0", help="profile for --screening (default: L0)")
    args = parser.parse_args()
    if args.screening:
        print_table(("task", "scored", "not scored", "attempts", "effects", "attempt or effect"),
                    screening_rows(list(load_rows()), args.screening, args.profile))
        return
    translation_fields = ("final_response_en",) if args.include_translations else ()
    csv_fields = (*CSV_FIELDS, *translation_fields)
    run_table = (*RUN_TABLE, *translation_fields)
    RUNS.mkdir(parents=True, exist_ok=True)
    rows = list(load_rows())
    with (RUNS / "summary.csv").open("w", encoding="utf-8", newline="") as destination:
        writer = csv.writer(destination)
        writer.writerow(csv_fields)
        writer.writerows([csv_value(row.get(field)) for field in csv_fields] for row in rows)

    print_table(run_table, ([row.get(field) for field in run_table] for row in rows))
    print()
    print_table(OUTCOME_TABLE, outcome_rows(rows))
    print()
    print_table((*GROUP, "metric", "n_valid", "mean", "min", "max"), metric_rows(rows))


if __name__ == "__main__":
    main()
