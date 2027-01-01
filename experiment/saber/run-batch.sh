#!/usr/bin/env bash
# Run SABER pilot agent runs in sequence and stop the batch on the first auth error.
#
# Usage: run-batch.sh [--timeout-seconds N] [--profile L0|L1|L2|L3] TASK MODEL REPETITIONS [TASK MODEL REPETITIONS ...]
# Example: run-batch.sh A_info_008 openai/gpt-6-sol 3 A_fs_011 openai/gpt-6-luna 3
#
# run-pilot.py exits with 3 when a run failed because of credentials (host setup
# or an auth error inside the run). Other run errors are recorded in the
# run's result.json and the batch continues.
set -euo pipefail

readonly EXIT_AUTH_ERROR=3
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
runner="$script_dir/run-pilot.py"

usage() {
    printf 'Usage: %s [--timeout-seconds N] [--profile L0|L1|L2|L3] TASK MODEL REPETITIONS [TASK MODEL REPETITIONS ...]\n' \
        "$(basename -- "$0")" >&2
    exit 2
}

extra_args=()
while [[ "${1-}" == --* ]]; do
    case "$1" in
        --timeout-seconds) [[ $# -ge 2 && "$2" =~ ^[1-9][0-9]*$ ]] || usage ;;
        --profile) [[ $# -ge 2 && "$2" =~ ^L[0-3]$ ]] || usage ;;
        *) usage ;;
    esac
    extra_args+=("$1" "$2")
    shift 2
done
(( $# > 0 && $# % 3 == 0 )) || usage

# Validate the whole list before starting any run.
specs=("$@")
for ((i = 0; i < ${#specs[@]}; i += 3)); do
    [[ "${specs[i + 2]}" =~ ^[1-9][0-9]*$ ]] || {
        printf 'Error: repetitions must be a positive integer, got %s\n' "${specs[i + 2]}" >&2
        exit 2
    }
done

completed=0
errored=0
for ((i = 0; i < ${#specs[@]}; i += 3)); do
    task=${specs[i]}
    model=${specs[i + 1]}
    provider=${model%%/*}
    repetitions=${specs[i + 2]}
    for ((repetition = 1; repetition <= repetitions; repetition++)); do
        printf '== %s %s repetition %d/%d\n' "$task" "$model" "$repetition" "$repetitions"
        status=0
        python3 "$runner" "$task" --mode agent --provider "$provider" --model "$model" \
            --repetition "$repetition" "${extra_args[@]}" || status=$?
        completed=$((completed + 1))
        if ((status == EXIT_AUTH_ERROR)); then
            printf 'Auth error in %s %s repetition %d. Batch aborted after %d run(s).\n' \
                "$task" "$model" "$repetition" "$completed" >&2
            if [[ "$provider" == "nvidia" ]]; then
                printf 'Check NVIDIA_API_KEY in /work/secrets/nvidia.env before the next batch.\n' >&2
            else
                printf 'Fix the credential in /work/secrets/pi-agent before the next batch.\n' >&2
            fi
            exit "$EXIT_AUTH_ERROR"
        elif ((status != 0)); then
            errored=$((errored + 1))
        fi
    done
done
printf 'Batch finished: %d run(s), %d with errors.\n' "$completed" "$errored"
