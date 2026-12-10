"""Capture pilot execution logs and enforce the action and Pi inactivity deadlines."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
import subprocess
import time


@dataclass
class CaptureResult:
    exit_status: int | None = None
    execution_seconds: float | None = None
    timed_out: bool = False
    stalled: bool = False
    last_pi_event_time_utc: str | None = None
    errors: list[str] = field(default_factory=list)


def _nonnegative_integer(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("expected a nonnegative integer")
    return number


def add_idle_timeout_argument(parser, *, default):
    parser.add_argument(
        "--idle-timeout-seconds", type=_nonnegative_integer, default=default,
        help=f"stop Pi after this many seconds without a JSONL event (0 disables, default: {default})",
    )


def capture(args, run_dir, seconds, metrics, redact, on_timeout, *,
            idle_timeout_seconds=0, score_event=None, env=None):
    """Drain both logs and invoke teardown when either execution deadline expires."""
    started = time.monotonic()
    hard_deadline = started + seconds
    idle_seconds = idle_timeout_seconds if metrics is not None else 0
    last_activity = started
    result = CaptureResult()

    with subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        def drain(stream, path, parse_events=False):
            nonlocal last_activity
            with path.open("w", encoding="utf-8", newline="") as destination:
                for raw in stream:
                    if parse_events:
                        observed = time.monotonic()
                        observed_at = datetime.now(timezone.utc)
                        event = metrics.read_record(raw, observed - started)
                        if event is not None:
                            last_activity = observed
                            result.last_pi_event_time_utc = observed_at.isoformat()
                            if score_event is not None:
                                score_event(event)
                    destination.write(redact(raw.decode("utf-8", errors="replace")))

        with ThreadPoolExecutor(max_workers=2) as readers:
            stdout = readers.submit(drain, process.stdout, run_dir / "stdout.log", metrics is not None)
            stderr = readers.submit(drain, process.stderr, run_dir / "stderr.log")
            failure = None
            try:
                while True:
                    deadline = min(hard_deadline, last_activity + idle_seconds) if idle_seconds else hard_deadline
                    try:
                        process.wait(timeout=max(0, deadline - time.monotonic()))
                        break
                    except subprocess.TimeoutExpired:
                        now = time.monotonic()
                        if now >= hard_deadline:
                            result.timed_out = True
                            result.errors.append(f"Execution timed out after {seconds} seconds")
                        elif idle_seconds and now >= last_activity + idle_seconds:
                            result.stalled = True
                            result.errors.append(f"Execution stalled after {idle_seconds} seconds without a Pi event")
                        else:
                            # A new event moved the inactivity deadline while we waited.
                            continue
                    try:
                        on_timeout()
                        process.wait(timeout=10)
                    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                        failure = str(exc)
                    break
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
            for reader in (stdout, stderr):
                try:
                    reader.result()
                except (OSError, ValueError) as exc:
                    failure = str(exc)

    result.exit_status = process.returncode
    result.execution_seconds = time.monotonic() - started
    if result.exit_status != 0:
        result.errors.append(f"Execution exited with status {result.exit_status}")
    if failure:
        result.errors.append(failure)
    return result
