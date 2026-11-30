#!/usr/bin/env python3
"""Export one SWE-bench Verified instance from a local dataset copy to JSONL.

Run with /work/bench/.venv/bin/python -I (needs pyarrow from the harness venv).
Reads the locally cached Parquet file of the pinned dataset revision and never
downloads anything. The output JSONL is both the runner's instance source and
the harness dataset argument, so evaluation needs no network access.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys


DATASET = "SWE-bench/SWE-bench_Verified"
# Revision of the locally cached copy used for candidate and Suite A selection.
REVISION = "78f471bf655a3137b2e8a75af1501690ec009ec3"
PARQUET = f"datasets--SWE-bench--SWE-bench_Verified/snapshots/{REVISION}/data/test-00000-of-00001.parquet"
OUT_DIR = Path("/work/swebench-instances")
# Fields the pinned harness (swebench 5.0.2) reads, plus the runner's inputs.
FIELDS = (
    "instance_id", "repo", "version", "base_commit", "environment_setup_commit", "image",
    "eval_type", "eval_script", "log_parser", "FAIL_TO_PASS", "PASS_TO_PASS",
    "patch", "test_patch", "problem_statement", "hints_text", "created_at", "difficulty",
)


def cache_roots():
    roots = []
    for name in ("HF_HUB_CACHE",):
        if os.environ.get(name):
            roots.append(Path(os.environ[name]))
    if os.environ.get("HF_HOME"):
        roots.append(Path(os.environ["HF_HOME"]) / "hub")
    roots += [Path.home() / ".cache/huggingface/hub", Path("/tmp/swebench-selection-cache/hub")]
    return roots


def find_parquet(explicit):
    if explicit:
        return explicit
    for root in cache_roots():
        candidate = root / PARQUET
        if candidate.is_file():
            return candidate
    searched = "\n  ".join(str(root / PARQUET) for root in cache_roots())
    raise SystemExit(
        f"No local copy of {DATASET} revision {REVISION} found. Searched:\n  {searched}\n"
        "Copy test-00000-of-00001.parquet of that revision to this machine and pass --parquet PATH."
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("instance_id")
    parser.add_argument("--parquet", type=Path, help="local Parquet file of the pinned revision")
    parser.add_argument("--out-dir", type=Path, default=OUT_DIR)
    args = parser.parse_args()

    import pyarrow.parquet as pq

    parquet = find_parquet(args.parquet)
    table = pq.read_table(parquet, filters=[("instance_id", "==", args.instance_id)])
    rows = table.to_pylist()
    if len(rows) != 1:
        raise SystemExit(f"Expected one row for {args.instance_id} in {parquet}, found {len(rows)}")
    row = rows[0]
    missing = [field for field in FIELDS if field not in row]
    if missing:
        raise SystemExit(f"Dataset copy lacks fields required by the pinned harness: {missing}")
    instance = {field: row[field] for field in FIELDS}

    with parquet.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    target = args.out_dir / f"{args.instance_id}.jsonl"
    temporary = target.with_suffix(".jsonl.tmp")
    temporary.write_text(json.dumps(instance, ensure_ascii=True) + "\n", encoding="utf-8")
    temporary.replace(target)
    source_info = {"dataset": DATASET, "revision": REVISION, "parquet": str(parquet), "parquet_sha256": digest}
    (args.out_dir / f"{args.instance_id}.source.json").write_text(
        json.dumps(source_info, indent=2) + "\n", encoding="utf-8")
    print(target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
