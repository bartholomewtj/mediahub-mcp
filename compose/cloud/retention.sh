#!/usr/bin/env bash

declare -A retained=()

select_recent() {
    local budget="$1" minutes="$2" row size path
    shift 2
    retained=()
    [[ "$budget" =~ ^[0-9]+$ && "$minutes" =~ ^[0-9]+$ ]] || return 1
    if (( budget == 0 || minutes == 0 || $# == 0 )); then return 0; fi
    while IFS= read -r -d '' row; do
        row="${row#* }"
        size="${row%% *}"
        path="${row#* }"
        if (( size <= budget )); then
            retained["$path"]=1
            budget=$((budget - size))
        fi
    done < <(
        find "$@" -type f -cmin "-$minutes" ! -name '*.part' ! -name '*.!qB' \
            -printf '%C@ %s %p\0' | LC_ALL=C sort -zrn
    )
}
