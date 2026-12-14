#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Check the exact public Git index and any release installation archive."""

import argparse
from binascii import crc32
import hashlib
from pathlib import Path, PurePosixPath
import re
import struct
import subprocess
import tarfile

from package import (ARTIFACTS, ASTERISK_FILES, INSTALL_ROOT, MANUALS, PYTHON_FILES,
                     REPO, ROUTER_FILES, SCREENSHOTS, WEB_FILES)

TEXT_PATTERNS = {
    'private key block': rb'-----BEGIN (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY-----',
    'SSH public key material': rb'\bssh-(?:rsa|ed25519) [A-Za-z0-9+/=]{24,}',
    'service access token': rb'\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[A-Z0-9]{16})\b',
    'developer machine path': rb'/(?:home|media)/[A-Za-z0-9_.-]+/',
    'personal network address': rb'(?<![0-9])(?:192\.168|100\.(?:6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7]))\.\d{1,3}\.\d{1,3}(?![0-9])',
}
BINARY_PATTERNS = {name: pattern for name, pattern in TEXT_PATTERNS.items()
                   if name != 'personal network address'}
IMAGES = {'docs/screenshots/' + name for name in SCREENSHOTS}


def github_path(name):
    relative = PurePosixPath(name)
    if relative.is_absolute() or '..' in relative.parts or relative.as_posix() != name:
        raise ValueError(f'unsafe release member: {name}')
    return relative


def inspect_screenshot(data):
    if not data.startswith(b'\x89PNG\r\n\x1a\n'):
        raise ValueError('invalid screenshot file')
    cursor = 8
    header_seen = image_seen = False
    while cursor + 12 <= len(data):
        start = cursor
        size, kind = struct.unpack_from('!I4s', data, cursor)
        cursor += size + 12
        if cursor > len(data) or crc32(data[start+4:cursor-4]) != struct.unpack_from('!I', data, cursor-4)[0]:
            raise ValueError('screenshot PNG checksum mismatch')
        if kind == b'IHDR' and start == 8 and size == 13:
            width, height = struct.unpack_from('!II', data, start + 8)
            if not (1 <= width <= 2560 and 1 <= height <= 2560):
                raise ValueError('unexpected screenshot dimensions')
            header_seen = True
        elif kind == b'IDAT' and header_seen:
            image_seen = True
        elif kind == b'IEND' and size == 0 and image_seen and cursor == len(data):
            return
        else:
            raise ValueError('extra screenshot metadata or invalid PNG structure')
    raise ValueError('truncated screenshot PNG')


def inspect(name, data, *, binary=False):
    github_path(name)
    if name in IMAGES:
        inspect_screenshot(data)
        return
    if binary:
        if data[:6] != b'\x7fELF\x02\x01' or data[18:20] != b'\xb7\x00':
            raise ValueError(f'unexpected release binary: {name}')
    else:
        data.decode('utf-8')
        if b'\x00' in data:
            raise ValueError(f'non-text source file: {name}')
    for description, pattern in (BINARY_PATTERNS if binary else TEXT_PATTERNS).items():
        if re.search(pattern, data):
            raise ValueError(f'{name}: possible {description}')


def audit_index():
    allowed = set((REPO / 'tools/public-files.txt').read_text().splitlines())
    entries = subprocess.check_output(['git', 'ls-files', '-s', '-z'], cwd=REPO).split(b'\x00')
    actual = set()
    for row in filter(None, entries):
        info, raw_name = row.split(b'\t', 1)
        mode, digest, stage = info.decode('ascii').split()
        name = raw_name.decode('utf-8')
        if mode not in ('100644', '100755') or stage != '0' or name not in allowed:
            raise ValueError(f'file outside the publication inventory: {name}')
        body = subprocess.check_output(['git', 'cat-file', 'blob', digest], cwd=REPO)
        inspect(name, body)
        actual.add(name)
    if actual != allowed:
        raise ValueError('publication inventory entries are missing: ' + ', '.join(sorted(allowed - actual)))
    print(f'Checked {len(actual)} indexed source files against the public inventory.')


def audit_bundle(path):
    files = set(PYTHON_FILES) | {'asterisk/' + name for name in ASTERISK_FILES} | set(ARTIFACTS) | {
        'asterisk-image/Dockerfile', 'native-build.json', 'LICENSE', 'LICENSES/MIT.txt',
        'LICENSES/GPL-2.0-only.txt', 'SOURCE.txt',
    }
    files.update('web/' + name for name in WEB_FILES)
    binaries = {'sysroot/' + (INSTALL_ROOT / name).as_posix() for name in ARTIFACTS}
    expected = {'sysroot/' + (INSTALL_ROOT / name).as_posix() for name in files} | {
        'install.sh', 'LICENSE', 'LICENSES/MIT.txt', 'LICENSES/GPL-2.0-only.txt', 'SHA256SUMS',
    } | {'sysroot/' + path for path in ROUTER_FILES.values()} | {'docs/' + name for name in MANUALS} | IMAGES
    hashes = {}
    with tarfile.open(path, 'r:gz') as archive:
        for entry in archive:
            prefix, sep, name = entry.name.partition('/')
            if (not entry.isreg() or prefix != 'mudi7-voip' or not sep or name not in expected or
                    name in hashes or entry.size > 2 * 1024 * 1024):
                raise ValueError(f'unexpected installation archive entry: {entry.name}')
            with archive.extractfile(entry) as stream:
                data = stream.read()
            inspect(name, data, binary=name in binaries)
            if name == 'SHA256SUMS':
                manifest = dict((item, digest) for digest, item in
                                (line.split('  ', 1) for line in data.decode().splitlines()))
            hashes[name] = hashlib.sha256(data).hexdigest()
    if set(hashes) != expected or manifest != {key: value for key, value in hashes.items() if key != 'SHA256SUMS'}:
        raise ValueError('installation archive inventory or SHA-256 manifest differs')
    print(f'Checked {len(hashes)} installation files, including {len(binaries)} ARM64 binaries rebuilt here.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', type=Path)
    parser.add_argument('--bundle-only', action='store_true')
    args = parser.parse_args()
    if args.bundle:
        audit_bundle(args.bundle)
    if not args.bundle_only:
        audit_index()


if __name__ == '__main__':
    main()
