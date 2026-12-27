#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck disable=SC1091
source scripts/ghost_inventory.sh
failed=0
timer=$(command -v timeout || command -v gtimeout) || { echo "Install timeout (GNU coreutils on macOS)." >&2; exit 1; }
for suite in platform cage; do
    if [[ $suite == cage ]]; then echo "inside the cage"; fi
    printf '%-18s %-22s %-32s %s\n' 'Sprite' 'Probe' 'Answer' 'Verdict'
    for role in past present future; do
        if ! "$timer" 3m fly sprites exec -s "ytc-ghost-$role" --no-port-forward --stdin --timeout 2m -- \
            /home/sprite/ytc/current/.venv/bin/python - "$role" "$suite" < scripts/seal_probes.py; then
            echo "Inspect ytc-ghost-$role $suite probe results." >&2
            failed=1
        fi
    done
done
for role in past present future; do
    node=ytc-ghost-$role
    for kind in automations services; do
        if ! names=$("$timer" 3m fly sprites "$kind" list "$node" --json | foreign_names "$kind" "$node"); then
            echo "Could not verify $node $kind." >&2
            failed=1
        elif [[ -n $names ]]; then
            echo "$node has unexpected $kind: $names" >&2
            failed=1
        else
            echo "$node has no unexpected $kind."
        fi
    done
done
exit "$failed"
