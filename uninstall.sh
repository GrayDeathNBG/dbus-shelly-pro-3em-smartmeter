#!/bin/sh
set -eu
dir=/data/dbus-shelly-pro-3em-smartmeter
link=/service/dbus-shelly-pro-3em-smartmeter
rc=/data/rc.local
if [ -e "$link" ] || [ -L "$link" ]; then
    [ "$(readlink "$link")" = "$dir/service" ] || {
        echo "Leaving unrelated service untouched" >&2
        exit 1
    }
    svc -d "$link"
    rm "$link"
    svc -x "$dir/service" || echo "Supervisor already stopped"
fi
if [ -f "$rc" ] && grep -Fxq "$dir/install.sh" "$rc"; then
    if [ -L "$rc" ]; then
        echo "Remove the line $dir/install.sh manually from the linked $rc" >&2
        exit 1
    fi
    sed -i '\|^/data/dbus-shelly-pro-3em-smartmeter/install\.sh$|d' "$rc"
fi
echo "Shelly service removed. Files retained in $dir."
