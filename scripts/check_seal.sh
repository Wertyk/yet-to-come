#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
printf '%-18s %-22s %-32s %s\n' 'Sprite' 'Probe' 'Answer' 'Verdict'
failed=0
timer=$(command -v timeout || command -v gtimeout) || { echo "Install timeout (GNU coreutils on macOS)." >&2; exit 1; }
for role in past present future; do
    if ! "$timer" 3m fly sprites exec -s "ytc-ghost-$role" --no-port-forward --stdin --timeout 2m -- \
        /home/sprite/ytc/current/.venv/bin/python - "$role" < scripts/seal_probes.py; then
        echo "Inspect ytc-ghost-$role policy, grants and probe results." >&2
        failed=1
    fi
done
exit "$failed"
