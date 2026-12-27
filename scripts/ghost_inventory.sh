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
        then .services | keys[] | select(. != "ghost" and . != "http")
        else invalid end' || return 1
}
