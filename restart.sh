#!/bin/sh
set -eu
link=/service/dbus-shelly-pro-3em-smartmeter
[ "$(readlink "$link")" = /data/dbus-shelly-pro-3em-smartmeter/service ] || {
    echo "Expected Shelly service link missing" >&2
    exit 1
}
exec svc -t "$link"
