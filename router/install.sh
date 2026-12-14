#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-only
# Install an extracted and verified release bundle on stock GL-E5800 firmware.
set -eu
umask 077
bundle=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
root=/usr/lib/mudi7-voip
init=/etc/init.d/mudi7-voip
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
if [ -e /root/mudi-gateway ] || [ -e /etc/init.d/mudi-call ] || [ -e /etc/mudi7-voip ]; then
    printf '%s\n' 'An existing voice installation needs manual migration. See the installation guide.' >&2
    exit 1
fi
cd "$bundle"
sha256sum -c SHA256SUMS >/dev/null
for target in "$root" "$init" "$command"; do
    if [ -e "$target" ] || [ -L "$target" ]; then
        printf 'The installation path already exists: %s\n' "$target" >&2
        exit 1
    fi
done
stage=$(mktemp -d /usr/lib/.mudi7-voip.XXXXXX)
installed=no
committed=no
cleanup() {
    if [ "$committed" = no ] && [ "$installed" = yes ]; then
        rm -f "$init" "$command"
        rm -rf "$root"
    fi
    rm -rf "$stage"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
cp -R sysroot/usr/lib/mudi7-voip/. "$stage/"
chmod -R u=rwX,go= "$stage"
mv "$stage" "$root"
installed=yes
cp sysroot/etc/init.d/mudi7-voip "$init"
cp sysroot/usr/sbin/mudi7-voip "$command"
chmod 0755 "$init" "$command"
committed=yes
printf '%s\n' 'Voice files installed. Run mudi7-voip dependencies, build-asterisk, setup, preflight and start in that order.'
