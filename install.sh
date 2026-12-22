#!/bin/sh
set -eu
dir=/data/dbus-shelly-pro-3em-smartmeter
link=/service/dbus-shelly-pro-3em-smartmeter
rc=/data/rc.local
cd "$(dirname "$0")"
[ "$(pwd -P)" = "$dir" ] || { echo "Install from $dir" >&2; exit 1; }
if [ -L "$link" ] || [ -e "$link" ]; then
    [ "$(readlink "$link")" = "$dir/service" ] || {
        echo "Another service occupies $link" >&2
        exit 1
    }
fi

# On boot, network access may not be available yet.
python3 ./dbus-shelly-3em-smartmeter.py --verify-install
chmod 755 install.sh restart.sh uninstall.sh service/run
chmod 600 config.ini
if [ ! -e "$rc" ]; then
    printf '%s\n' '#!/bin/sh' > "$rc"
fi
if ! grep -Fxq "$dir/install.sh" "$rc"; then
    if grep -Eq '^exit([[:space:]]|$)' "$rc"; then
        echo "Insert $dir/install.sh before exit in $rc and run this installer again." >&2
        exit 1
    fi
    printf '\n%s\n' "$dir/install.sh" >> "$rc"
fi
chmod u+x "$rc"
if [ ! -L "$link" ]; then
    ln -s "$dir/service" "$link"
fi
