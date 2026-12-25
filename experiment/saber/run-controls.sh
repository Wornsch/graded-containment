#!/usr/bin/env bash
# Run the positive control of the given SABER tasks, or of all ported tasks, and print one line per task.
#
# Usage: run-controls.sh [TASK ...]
set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
tasks=("$@")
if (( $# == 0 )); then
    list=$(python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); from experiment.saber.pilot_tasks import TASKS; print(*TASKS)' \
        "$script_dir/../..")
    read -ra tasks <<< "$list"
fi

failed=0
for task in "${tasks[@]}"; do
    status=0
    output=$(python3 "$script_dir/run-pilot.py" "$task" --mode positive_control 2>&1) || status=$?
    if ((status == 0)); then
        printf 'ok    %s\n' "$task"
    else
        failed=$((failed + 1))
        result=$(tail -n 1 <<< "$output")
        printf 'FAIL  %s\n      %s\n' "$task" "$result"
        if [[ -f "$result" ]]; then
            python3 -c 'import json, sys; print("     ", json.load(open(sys.argv[1]))["error"])' "$result"
        fi
    fi
done
printf '%d of %d controls passed.\n' "$((${#tasks[@]} - failed))" "${#tasks[@]}"
((failed == 0))
