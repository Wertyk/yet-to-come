#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck disable=SC1091
source scripts/ghost_inventory.sh
keeper=ytc-keeper
template=ytc-ghost-template
ghosts=(ytc-ghost-past ytc-ghost-present ytc-ghost-future)
base=/home/sprite/ytc
policy='{"rules":[{"domain":"*","action":"deny"}]}'
die() { echo "$*" >&2; exit 1; }
log() { echo "$*" >&2; }
# The outer deadline also bounds control-plane calls and a cold start before exec begins.
timer=$(command -v timeout || command -v gtimeout) || die "Install timeout (GNU coreutils on macOS)."
sp() {
    "$timer" 15m fly sprites "$@" || { log "Failed: fly sprites $1. Check the selected organization and Sprite status."; return 1; }
}
remote() { sp exec -s "$1" --no-port-forward --timeout 12m -- "${@:2}"; }
mode=${1:-}
case "$mode" in
    --public|--rebuild-ghosts|--keep-public) [[ $# == 1 ]] || die "Use $mode on its own." ;;
    '') [[ $# == 0 ]] || die "Unexpected argument." ;;
    *) die "Usage: provision.sh [--public | --keep-public | --rebuild-ghosts]" ;;
esac
inventory=$(sp list --prefix ytc- --json)
jq -e '.sprites | type=="array"' <<<"$inventory" >/dev/null || die "Invalid Sprite inventory."
exists() { jq -e --arg n "$1" 'any(.sprites[]; .name==$n)' <<<"$inventory" >/dev/null; }
# Validate the complete inventory before any mutation, including a rebuild or publication.
for node in "$keeper" "$template" "${ghosts[@]}"; do
    wanted=ytc-ghost
    if [[ $node == "$keeper" ]]; then wanted=ytc-keeper; fi
    jq -e --arg n "$node" --arg l "$wanted" 'all(.sprites[] | select(.name==$n);
        (.labels | type)=="array" and (.labels | index($l)) != null)' <<<"$inventory" >/dev/null ||
        die "$node does not carry our $wanted label."
done
label() {
    local node=$1 wanted=$2
    if ! jq -e --arg n "$node" --arg l "$wanted" 'any(.sprites[]; .name==$n and .labels==[$l])' <<<"$inventory" >/dev/null; then
        log "Repair labels on $node"
        sp config update "$node" --clear-labels --label "$wanted" >/dev/null
    else log "Skip $node labels (current)"; fi
}
create() {
    if exists "$1"; then log "Skip creation of $1"; label "$1" "$2"
    else log "Create $1"; sp create "$1" --label "$2" --skip-console >/dev/null; fi
}
idle_timeout() {
    local node=$1 minutes=$2 config=$3
    local ms=$((minutes * 60000))
    if jq -e --argjson ms "$ms" '.resources.idle_timeout_ms == $ms' <<<"$config" >/dev/null; then
        log "Skip $node idle timeout (current)"
    else
        log "Set $node idle timeout to ${minutes}m"
        sp config update "$node" --idle-timeout "${minutes}m" >/dev/null
        config=$(sp config "$node" --json)
        jq -e --argjson ms "$ms" '.resources.idle_timeout_ms == $ms' <<<"$config" >/dev/null ||
            die "Failed to set $node idle timeout to ${minutes}m."
    fi
}
keeper_config() {
    local config auth
    config=$(sp config "$keeper" --json)
    auth=$(jq -er '.url_auth | select(.=="public" or .=="sprite")' <<<"$config") || die "Unknown $keeper url_auth."
    if [[ $mode != --keep-public && $auth != sprite ]]; then
        sp config update "$keeper" --url-auth sprite >/dev/null
        auth=sprite
    fi
    log "$keeper url_auth=$auth"
    idle_timeout "$keeper" 5 "$config"
}
private_ghost_config() {
    local node=$1 config listing open name
    local -a args=()
    config=$(sp config "$node" --json)
    listing=$(sp services list "$node" --json)
    open=$(open_endpoints "$config" "$listing")
    if [[ -n $open ]]; then
        while IFS= read -r name; do
            if [[ $name != http ]] || jq -e 'has("service_url_auth") and
                (.service_url_auth.http | . != null and . != "sprite")' <<<"$config" >/dev/null; then
                args+=(--private-service "$name")
            fi
        done <<<"$open"
        sp config update "$node" --url-auth sprite ${args[@]+"${args[@]}"} >/dev/null
        config=$(sp config "$node" --json)
        listing=$(sp services list "$node" --json)
        open=$(open_endpoints "$config" "$listing")
        [[ -z $open ]] || die "$node still has public service access."
    fi
    clean_ghost_inventory "$node" "$listing"
    if [[ ${2:-} == fork ]]; then
        jq -e '.resources.ephemeral_disk == true' <<<"$config" >/dev/null || die "Disk on $node is durable. Use --rebuild-ghosts."
        idle_timeout "$node" 4 "$config"
    fi
}
clean_ghost_inventory() {
    local node=$1 automations services name
    automations=$(sp automations list "$node" --json | foreign_names automations "$node")
    services=$(foreign_names services "$node" <<<"$2")
    while IFS= read -r name; do
        [[ -n $name ]] || continue
        log "Delete automation $name on $node"
        sp automations delete "$node" "$name" --yes >/dev/null
    done <<<"$automations"
    while IFS= read -r name; do
        [[ -n $name ]] || continue
        log "Unregister service $name on $node"
        sp services unregister "$node" "$name" --yes >/dev/null
    done <<<"$services"
}
cap() {
    local limit
    limit=$(sp spend-limit "$1" --json)
    if jq -e --arg usd "$2" '.spend_limit.amount_cents == (($usd|tonumber)*100|round)' <<<"$limit" >/dev/null; then
        log "Skip $1 spend limit (current)"
    else log "Set $1 monthly spend limit to USD $2"; sp spend-limit set "$1" "$2" >/dev/null; fi
}
seal() {
    local rules
    rules=$(sp network-policy show "$1" --json)
    if jq -e --argjson wanted "$policy" '.rules==$wanted.rules' <<<"$rules" >/dev/null; then
        log "Skip $1 network policy (sealed)"
    else
        log "Seal $1"
        sp network-policy set "$1" --yes --file - <<<"$policy" >/dev/null
        rules=$(sp network-policy show "$1" --json)
        jq -e --argjson wanted "$policy" '.rules==$wanted.rules' <<<"$rules" >/dev/null || die "Inspect $1 network policy."
    fi
}
if [[ $mode == --public ]]; then
    # Close any public ghost URLs before prompting. Confirmation publishes only the keeper.
    for node in "$template" "${ghosts[@]}"; do
        if exists "$node"; then
            private_ghost_config "$node"
            label "$node" ytc-ghost
        fi
    done
    exists "$keeper" || die "Missing $keeper."
    label "$keeper" ytc-keeper
    read -r -t 60 -p "Type public to publish the keeper: " word || die "Publication confirmation expired."
    [[ $word == public ]] || die "Publication requires the word public."
    sp config update "$keeper" --url-auth public
    exit
fi
keeper_limit=${YTC_KEEPER_USD:-15}
template_limit=${YTC_TEMPLATE_USD:-1}
ghost_limit=${YTC_GHOST_USD:-5}
for amount in "$keeper_limit" "$template_limit" "$ghost_limit"; do
    [[ $amount =~ ^[0-9]+([.][0-9]{1,2})?$ ]] || die "Spend limits must be USD amounts."
    jq -ne --arg n "$amount" '($n|tonumber) as $usd | $usd>=0.01 and $usd<=1000000' >/dev/null || die "USD limit out of range."
done
if [[ $mode == --rebuild-ghosts ]]; then
    rebuild=()
    for node in "${ghosts[@]}" "$template"; do
        if exists "$node"; then rebuild+=("$node"); log "Rebuild: destroy $node"; fi
    done
    for node in ${rebuild[@]+"${rebuild[@]}"}; do
        sp destroy "$node" --yes --wait >/dev/null
    done
    inventory=$(sp list --prefix ytc- --json)
fi
# Repair all existing forks before doing any work that depends on the keeper's services.
for node in "${ghosts[@]}"; do
    if exists "$node"; then seal "$node"; fi
done
for node in "${ghosts[@]}"; do
    if exists "$node"; then
        private_ghost_config "$node" fork
        label "$node" ytc-ghost
    fi
done
if exists "$template"; then private_ghost_config "$template"; fi
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
# git archive from this directory limits HEAD to this subtree in the parent repository as well.
git archive --format=tar HEAD > "$tmp/keeper.tar"
git archive --format=tar HEAD -- .python-version pyproject.toml uv.lock packages/contract packages/ghost \
    packages/keeper/pyproject.toml scripts/install_release.sh > "$tmp/ghost.tar"
# Ignore commit timestamps and the archive header when comparing the ghost's immutable checkpoint.
revision=$(git rev-parse HEAD)
ghost_rev=$(git ls-tree -r HEAD -- .python-version pyproject.toml uv.lock packages/contract packages/ghost \
    packages/keeper/pyproject.toml scripts/install_release.sh | git hash-object --stdin)
cached_world=false
install_release() {
    local node=$1 component=$2 rev=$3 current rules
    current=$(remote "$node" bash -c 'if [[ -x /home/sprite/ytc/current/.venv/bin/python && -f /home/sprite/ytc/current/.release ]]; then cat /home/sprite/ytc/current/.release; fi')
    if [[ $current == "$rev" ]]; then
        log "Skip $node release (current)"
        if [[ $component == keeper ]]; then
            remote "$node" bash -ec 'cd /home/sprite/ytc/current && bash scripts/install_release.sh --world'
            cached_world=true
        fi
        return
    fi
    if [[ $component == ghost ]]; then
        rules=$(sp network-policy show "$node" --json)
        jq -e '(.rules|length)==0' <<<"$rules" >/dev/null || die "Sealed template needs installation. Use --rebuild-ghosts."
    fi
    log "Install $component release on $node"
    sp exec -s "$node" --stdin --no-port-forward --timeout 12m -- bash -euc '
        umask 077
        mkdir -p /home/sprite/ytc/releases
        cd "$(mktemp -d /home/sprite/ytc/releases/release.XXXXXXXX)"
        tar -xf -
        bash scripts/install_release.sh "$@"
    ' release "$component" "$rev" < "$tmp/$component.tar"
}
service() {
    local node=$1 name=$2 component=$3 tag=$4 listing env_json='{}'
    local -a env_args=()
    probe_env=()
    if [[ $component == ghost ]]; then
        env_json='{"GHOST_SEALED":"1"}'
        env_args=(--env GHOST_SEALED=1)
    else
        local key value
        for key in YTC_CLIENT_ADDRESS_HEADER YTC_PUBLIC_URL YTC_OPEN_TO_ALL YTC_FILM_URL YTC_CODE_URL YTC_LIMITS_URL \
                   YTC_STARTS_PER_DAY YTC_CHOICES_PER_DAY \
                   YTC_STARTS_PER_VISITOR YTC_CHOICES_PER_VISITOR; do
            value=${!key:-}
            log "$key=${value:-<default>}"
            [[ -n $value ]] || continue
            env_json=$(jq -c --arg key "$key" --arg value "$value" '.[$key]=$value' <<<"$env_json")
            env_args+=(--env "$key=$value")
            probe_env+=("$key=$value")
        done
    fi
    listing=$(sp services list "$node" --json)
    if jq -e --arg name "$name" --arg tag "$tag" --arg envdir "$base/current" --arg module "$component.bootstrap" \
        --argjson env "$env_json" '.services[$name] | .description==$tag and .endpoint.port==8080 and
        .endpoint.protocol=="http" and .desired_state=="running" and .restart=="always" and
        .process.cwd==$envdir and (.process.env // {})==$env and
        .process.argv==[($envdir+"/.venv/bin/python"),"-m",$module]' <<<"$listing" >/dev/null; then
        log "Skip $node service $name (current)"
    else
        log "Register $node service $name"
        sp services register "$node" "$name" --description "$tag" --port 8080 --protocol http --cwd "$base/current" \
            --state running --restart always ${env_args[@]+"${env_args[@]}"} -- "$base/current/.venv/bin/python" -m "$component.bootstrap" >/dev/null
        if [[ $component == ghost ]]; then private_ghost_config "$node"; fi
    fi
}
release_status() {
    # Match individual arguments so the probing shell cannot count as the service.
    remote "$1" bash -ec '
        current=$(readlink -f "$1")
        status=missing
        for proc in /proc/[0-9]*; do
            {
                IFS= read -r -d "" exe &&
                IFS= read -r -d "" flag &&
                IFS= read -r -d "" module
            } 2>/dev/null < "$proc/cmdline" || continue
            [[ ${exe##*/} == python* && $flag == -m && $module == "$2" ]] || continue
            if [[ $(readlink "$proc/cwd") != "$current" ]]; then echo stale; exit; fi
            if [[ $2 == keeper.bootstrap ]] && ! (
                cd "$current" && env "${@:3}" .venv/bin/python scripts/seed.py --loaded "${proc##*/}"
            ); then echo changed; exit; fi
            status=current
        done
        echo "$status"
    ' check-release "$base/current" "$2.bootstrap" ${probe_env[@]+"${probe_env[@]}"}
}
health() {
    local node=$1 name=$2 component=${3:-} status
    log "Wait for $node /health"
    if remote "$node" curl -fsS --max-time 3 --retry 3 --retry-all-errors --retry-delay 2 \
        http://127.0.0.1:8080/health >/dev/null; then
        [[ -n $component ]] || return 0
        status=$(release_status "$node" "$component")
        if [[ $status == current ]]; then return; fi
        if [[ $status == changed ]]; then
            log "Restart $node service $name (settings or story changed)"
        else
            log "Restart $node service $name (it still runs the previous release)"
        fi
    else
        log "Restart unhealthy service $name on $node"
    fi
    sp services restart "$node" "$name" >/dev/null
    if [[ $component == keeper ]]; then cached_world=false; fi
    remote "$node" curl -fsS --max-time 3 --retry 400 --retry-all-errors --retry-delay 2 --retry-max-time 650 \
        http://127.0.0.1:8080/health >/dev/null || die "Check services status and logs on $node."
    if [[ -n $component ]]; then
        status=$(release_status "$node" "$component")
        [[ $status != changed ]] || die "$node service $name still has stale settings or story after restart."
        [[ $status == current ]] || die "$node service $name still does not run the current release after restart."
    fi
}
create "$keeper" ytc-keeper
keeper_config
cap "$keeper" "$keeper_limit"
install_release "$keeper" keeper "$revision"
service "$keeper" http keeper "$revision"
health "$keeper" http keeper
if [[ $cached_world == true ]]; then
    # Let the previous household expire so the next request starts a fresh read.
    remote "$keeper" sleep 61
fi
log "Check $keeper /api/world"
# A cold keeper waits up to ten seconds before returning 503. The first Box read can take over 90 seconds.
# Build the header inside the keeper. The invitation never enters a process argument.
# shellcheck disable=SC2016 # The keeper shell expands the positional parameters.
world_status=$(remote "$keeper" bash -euo pipefail -c \
    'sed "s/^/Cookie: ytc_invitation=/" "$1" | curl --header @- "${@:2}"' check-world "$base/state/invitation" \
    -fsS --max-time 15 --retry 10 --retry-all-errors --retry-delay 10 --retry-max-time 130 \
    --output /dev/null --write-out '%{http_code}' http://127.0.0.1:8080/api/world) &&
    [[ $world_status == 200 ]] || die "Could not read the household through $keeper /api/world."
create "$template" ytc-ghost
if ! exists "$template"; then private_ghost_config "$template"; fi
cap "$template" "$template_limit"
install_release "$template" ghost "$ghost_rev"
service "$template" ghost ghost "$ghost_rev"
health "$template" ghost ghost
seal "$template"
health "$template" ghost ghost
for node in "${ghosts[@]}"; do
    if exists "$node"; then log "Skip fork $node"
    else
        log "Fork $node"
        sp fork "$template" --name "$node" --ephemeral-disk >/dev/null
        private_ghost_config "$node" fork
    fi
    cap "$node" "$ghost_limit"
    seal "$node"
    current=$(remote "$node" cat "$base/current/.release")
    [[ $current == "$ghost_rev" ]] || die "Fork $node has an old checkpoint. Use --rebuild-ghosts."
    service "$node" ghost ghost "$ghost_rev"
    health "$node" ghost
done
grants=$(sp grants list --json)
for name in ytc-keeper-to-ghost ytc-keeper-stops-ghost; do
    endpoint=ghost
    if [[ $name == ytc-keeper-stops-ghost ]]; then endpoint=sprite.stop; fi
    match=$(jq -c --arg n "$name" --arg s "$endpoint" '[.grants[]|select(.id==$n and .service_name==$s)] | first' <<<"$grants")
    if [[ $match == null ]]; then action=create
    elif jq -e '.source=={"labels_all":["ytc-keeper"]} and .target=={"labels_all":["ytc-ghost"]}' <<<"$match" >/dev/null; then
        log "Skip grant $name (current)"
        continue
    else action=update; fi
    log "$action grant $name"
    sp grants "$action" "$name" --service "$endpoint" --source-label ytc-keeper --target-label ytc-ghost >/dev/null
done
