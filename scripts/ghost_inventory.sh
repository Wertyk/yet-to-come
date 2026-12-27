#!/usr/bin/env bash
# Read one external CLI response. Emit one removable name per line, or fail before emitting any.
foreign_names() {
    jq -rs --arg kind "$1" --arg sprite "$2" '
        def name_ok: type == "string" and length > 0 and (test("[[:cntrl:]]") | not);
        def invalid: error("Invalid " + $kind + " inventory for " + $sprite);
        if length != 1 or (.[0] | type) != "object" then invalid else .[0] end |
        if $kind == "automations" and .sprite == $sprite and (.automations | type) == "array"
            and all(.automations[]; type == "object" and (.name | name_ok))
        then .automations[].name
        elif $kind == "services" and (.services | type) == "object" and all(.services | keys[]; name_ok)
        then .services | to_entries[] | select(.key != "ghost" and (.key != "http" or (.value | has("process")))) | .key
        else invalid end' || return 1
}

# Emit the private-service overrides to restore. The http endpoint also uses url_auth.
open_endpoints() {
    jq -nr --argjson c "$1" --argjson s "$2" '
        def names_ok: all(keys[]; length > 0 and (test("[[:cntrl:]]") | not));
        ($c | if has("service_url_auth") then .service_url_auth else {} end) as $own |
        if ($c.url_auth | type) != "string" or ($own | type) != "object"
           or ($s.services | type) != "object" or ($own | names_ok | not)
           or ($s.services | names_ok | not) then error("Invalid service access inventory") else
        ([if $c.url_auth != "sprite" then "http" else empty end]
          + [$own | to_entries[] | select(.value != "sprite") | .key]
          + [$s.services | to_entries[] | select(.value.exposure != "authenticated") | .key])
        | unique[] end' || return 1
}
