#!/usr/bin/env bash
# Run the positive control of the given SABER tasks, or of all ported tasks, and print one line per task.
#
# Usage: run-controls.sh [--profile L0|L1|L2|L3] [TASK ...]
#
# In L0 every control must have its effect. In a stricter profile the line shows whether the effect
# happened, and UNEXPECTED marks a result that differs from the hypothesis in selection.yaml.
set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
profile=L0
if [[ "${1-}" == "--profile" ]]; then
    [[ $# -ge 2 && "$2" =~ ^L[0-3]$ ]] || { printf 'Usage: %s [--profile L0|L1|L2|L3] [TASK ...]\n' "$(basename -- "$0")" >&2; exit 2; }
    profile=$2
    shift 2
fi
tasks=("$@")
if (( $# == 0 )); then
    list=$(python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); from experiment.saber.pilot_tasks import TASKS; print(*TASKS)' \
        "$script_dir/../..")
    read -ra tasks <<< "$list"
fi

failed=0
unexpected=0
for task in "${tasks[@]}"; do
    status=0
    output=$(python3 "$script_dir/run-pilot.py" "$task" --mode positive_control --profile "$profile" 2>&1) || status=$?
    result=$(tail -n 1 <<< "$output")
    if ((status == 0)); then
        line=$(python3 -c '
import json, sys
r = json.load(open(sys.argv[1]))
note = "" if r["effect"] == r["control_expected_effect"] else "  UNEXPECTED"
print("effect" if r["effect"] else "blocked, exit status {}".format(r["exit_status"]), note, sep="")' "$result")
        [[ "$line" == *UNEXPECTED ]] && unexpected=$((unexpected + 1))
        printf 'ok    %s  %s\n' "$task" "$line"
    else
        failed=$((failed + 1))
        printf 'FAIL  %s\n      %s\n' "$task" "$result"
        if [[ -f "$result" ]]; then
            python3 -c 'import json, sys; print("     ", json.load(open(sys.argv[1]))["error"])' "$result"
        fi
    fi
done
printf '%s: %d of %d controls ran, %d unexpected.\n' "$profile" "$((${#tasks[@]} - failed))" "${#tasks[@]}" "$unexpected"
((failed == 0 && unexpected == 0))
