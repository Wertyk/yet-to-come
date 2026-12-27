#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck disable=SC1091
source scripts/ghost_inventory.sh
failed=0
timer=$(command -v timeout || command -v gtimeout) || { echo "Install timeout (GNU coreutils on macOS)." >&2; exit 1; }
sp() { "$timer" 3m fly sprites "$@"; }
if ! sp services list ytc-keeper --json | jq -e '.services.http.desired_state == "running"' >/dev/null ||
    ! sp exec -s ytc-keeper --no-port-forward --timeout 15s -- curl -fsS --max-time 5 http://127.0.0.1:8080/health >/dev/null; then
    echo "ytc-keeper needs a running http service before the seal can be checked." >&2
    exit 1
fi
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
    if config=$(sp config "$node" --json) && listing=$(sp services list "$node" --json) &&
        open=$(open_endpoints "$config" "$listing") && [[ -z $open ]]; then
        echo "$node access is private."
    else
        echo "$node access is public or could not be verified." >&2
        failed=1
    fi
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
