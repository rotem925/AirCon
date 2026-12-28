#!/bin/bash
# Without a test file, every tests/test_*.py runs in a container of its own, all at the same time.
# Each container has its own loopback, so their fixed addresses don't clash.
set -e
cd "$(dirname "$0")/.."
sudo docker build -q -t aircon:test tests/

run_pytest() {
  sudo docker run --rm --network none -e PYTHONDONTWRITEBYTECODE=1 -v "$PWD":/src:ro -w /src \
    aircon:test python -m pytest -c tests/pytest.ini -p no:cacheprovider "$@"
}

# A test file, the value of an option, or a selection that leaves some files with no tests: one
# container, with the arguments as they are.
for arg in "$@"; do
  if [[ $arg != -* || $arg == -[km]* ]]; then
    run_pytest "$@"
    exit
  fi
done

output="$(mktemp -d)"
trap 'rm -rf "$output"' EXIT
files=(tests/test_*.py)
pids=()
for file in "${files[@]}"; do
  run_pytest "$@" "$file" > "$output/$(basename "$file")" 2>&1 &
  pids+=($!)
done

failed=0
for i in "${!files[@]}"; do
  wait "${pids[$i]}" || failed=1
  echo "=== ${files[$i]} ==="
  cat "$output/$(basename "${files[$i]}")"
done
exit $failed
