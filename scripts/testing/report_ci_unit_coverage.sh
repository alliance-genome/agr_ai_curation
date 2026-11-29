#!/usr/bin/env bash
# Run from backend/ with the downloaded unit shard artifacts.
set -euo pipefail

reports_dir="${1:?expected the shard artifact directory}"
shard_count="${2:?expected the matrix shard count}"
export COVERAGE_RCFILE="$(dirname "${BASH_SOURCE[0]}")/../../backend/tests/unit/ci.coveragerc"

[[ "$shard_count" =~ ^[1-9][0-9]*$ ]] || { echo "Invalid shard count: $shard_count" >&2; exit 1; }
inputs=()
for ((i=1; i<=shard_count; i++)); do
  data="$reports_dir/backend-unit-shard-$i/.coverage.$i"
  if [[ ! -s "$data" ]]; then
    echo "Missing unit coverage: $data" >&2
    exit 1
  fi
  inputs+=("$data")
done
# Coverage can warn and skip an unreadable input while merging the rest.
python -W error -m coverage combine "${inputs[@]}"
python -m coverage xml
python -m coverage html
python -m coverage report --show-missing --fail-under=50
