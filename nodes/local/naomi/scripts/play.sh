#!/bin/sh
# play.sh -- open a NAOMI game in Flycast on this Mac (Pluto's Play for the naomi system).
#
#     sh play.sh <game file>
#
# A cart kept as a .zip that holds exactly one flat .bin (the netboot form, which saves space on
# disk) is unpacked to a temp folder first and that .bin is opened: Flycast's .zip loader only
# knows the arcade sets of chip files, by name. The folder holds one game: each Play replaces it.
# Anything else (a flat .bin, a chip-set .zip) is opened as it is.

rom="$1"
[ -f "$rom" ] || { echo "play.sh: no such file: $rom" >&2; exit 2; }

case "$rom" in
*.zip|*.ZIP)
    names=$(unzip -Z1 "$rom" 2>/dev/null | grep -v '/$')
    if [ "$(printf '%s\n' "$names" | wc -l)" -eq 1 ]; then
        case "$names" in
        *.bin|*.BIN)
            # one folder, emptied each time: the last game unpacked is the only copy there is
            dir="${TMPDIR:-/tmp}/pluto-naomi"
            rm -rf "$dir" && mkdir -p "$dir"
            unzip -q -j "$rom" -d "$dir" || { echo "play.sh: could not unpack $rom" >&2; exit 1; }   # -j: no folders
            rom="$dir/$(basename "$names")"
            ;;
        esac
    fi
    ;;
esac

exec open -a Flycast --args "$rom"
