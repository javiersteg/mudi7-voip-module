#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-only
# Install an extracted and verified release bundle on stock GL-E5800 firmware.
set -eu
umask 077
case "${1:-}" in
    '') upgrade=no ;;
    --upgrade) upgrade=yes ;;
    *) printf '%s\n' 'Usage: sh install.sh [--upgrade]' >&2; exit 2 ;;
esac
bundle=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
root=/usr/lib/mudi7-voip
init=/etc/init.d/mudi7-voip
panel=/etc/init.d/mudi7-voip-panel
command=/usr/sbin/mudi7-voip
if [ "$(id -u)" != 0 ]; then
    printf '%s\n' 'Run the installer as root on the router.' >&2
    exit 1
fi
if [ "$(uname -m)" != aarch64 ] || [ "$(uname -r)" != 5.15.170-perf ] ||
    ! printf '%s  %s\n' 465f8a346f5fd68e7ea83cc6f2aaf638f3cc1e44f391c7be1295aea9de8895e5 /sys/kernel/notes | sha256sum -c -; then
    printf '%s\n' 'This bundle requires the exact stock GL-E5800 4.10.4 release1 kernel.' >&2
    exit 1
fi
if [ -e /root/mudi-gateway ] || [ -e /etc/init.d/mudi-call ]; then
    printf '%s\n' 'An existing voice installation needs manual migration. See the installation guide.' >&2
    exit 1
fi
cd "$bundle"
sha256sum -c SHA256SUMS >/dev/null
for target in "$root" "$init" "$panel" "$command"; do
    if [ -L "$target" ]; then
        printf 'The installation path is a symbolic link: %s\n' "$target" >&2
        exit 1
    fi
done
if [ "$upgrade" = yes ]; then
    if ! grep -Fxq 'https://github.com/javiersteg/mudi7-voip-module/tree/v0.1.0-beta.1' "$root/SOURCE.txt" 2>/dev/null &&
       ! grep -Fxq 'https://github.com/javiersteg/mudi7-voip-module/tree/v0.2.0-beta.1' "$root/SOURCE.txt" 2>/dev/null &&
       ! grep -Fxq 'https://github.com/javiersteg/mudi7-voip-module/tree/v0.2.0-beta.2' "$root/SOURCE.txt" 2>/dev/null; then
        printf '%s\n' 'Upgrade requires a recognized community installation.' >&2
        exit 1
    fi
    for name in mudi7-voip mudi7-voip-panel; do
        service=$(ubus call service list "{\"name\":\"$name\"}")
        if printf '%s\n' "$service" | grep -q '"instances"'; then
            printf 'Stop %s while idle before upgrading.\n' "$name" >&2
            exit 1
        fi
    done
    if [ -S /tmp/mudi7-voip/call.sock ]; then
        printf '%s\n' 'Wait for the call controller socket to close before upgrading.' >&2
        exit 1
    fi
else
    for target in "$root" "$init" "$panel" "$command" /etc/mudi7-voip; do
        if [ -e "$target" ]; then
            printf 'The installation path already exists: %s\n' "$target" >&2
            exit 1
        fi
    done
fi
stage=$(mktemp -d /usr/lib/.mudi7-voip.XXXXXX)
installed=no
committed=no
cleanup() {
    if [ "$committed" = no ] && { [ "$installed" = yes ] || [ -d "$stage/previous" ]; }; then
        rm -f "$init" "$panel" "$command"
        rm -rf "$root"
        if [ -d "$stage/previous" ]; then mv "$stage/previous" "$root"; fi
        if [ -f "$stage/init" ]; then cp -p "$stage/init" "$init"; fi
        if [ -f "$stage/panel" ]; then cp -p "$stage/panel" "$panel"; fi
        if [ -f "$stage/command" ]; then cp -p "$stage/command" "$command"; fi
    fi
    rm -rf "$stage"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
mkdir "$stage/next"
cp -R sysroot/usr/lib/mudi7-voip/. "$stage/next/"
chmod -R u=rwX,go= "$stage/next"
if [ "$upgrade" = yes ]; then
    cp -p "$init" "$stage/init"
    cp -p "$command" "$stage/command"
    if [ -f "$panel" ]; then cp -p "$panel" "$stage/panel"; fi
    mv "$root" "$stage/previous"
fi
installed=yes
mv "$stage/next" "$root"
cp sysroot/etc/init.d/mudi7-voip "$init"
cp sysroot/etc/init.d/mudi7-voip-panel "$panel"
cp sysroot/usr/sbin/mudi7-voip "$command"
chmod 0755 "$init" "$panel" "$command"
committed=yes
printf '%s\n' 'VoIP files installed. See docs/INSTALL.md for the panel setup and first call.'
