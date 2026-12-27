#!/usr/bin/env bash
# Called in a new release directory on the Sprite, with the committed source already extracted.
set -euo pipefail
world() {
    echo "Discover keeper settings"
    .venv/bin/python scripts/configure_keeper.py
    echo "Reconcile seed letters and Box files"
    .venv/bin/python scripts/seed.py --write
    for _ in {1..5}; do
        if .venv/bin/python scripts/seed.py --check; then return; fi
        sleep 2
    done
    echo "Inspect the keeper seed check, Box folder and incoming deliveries." >&2
    return 1
}
if [[ $1 == --world ]]; then world; exit; fi
component=$1 revision=$2
base=/home/sprite/ytc
uv="$base/bin/uv"
if [[ ! -x $uv || $("$uv" --version) != "uv 0.14.0"* ]]; then
    echo "Install uv 0.14.0"
    curl -fsSL --max-time 120 https://astral.sh/uv/0.14.0/install.sh | UV_UNMANAGED_INSTALL="$base/bin" sh >/dev/null
else echo "Skip uv installer (0.14.0 installed)"; fi
echo "Sync locked $component dependencies"
"$uv" sync --locked --no-dev --python 3.15.3 --package "ytc-$component" --quiet
if [[ $component == ghost ]] && ! { command -v pdftotext && command -v bwrap; } >/dev/null; then
    echo "Install poppler-utils bubblewrap"
    sudo -n apt-get update -qq
    sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends poppler-utils bubblewrap >/dev/null
elif [[ $component == ghost ]]; then echo "Skip poppler-utils bubblewrap (installed)"; fi
.venv/bin/python -c "import $component.bootstrap"
printf '%s\n' "$revision" > .release
if [[ $component == keeper ]]; then world; fi
ln -s "$PWD" activate
mv -Tf activate "$base/current"
