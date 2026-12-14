#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Recreate the header-only fallback for the published GL-E5800 module."""

import argparse
import gzip
import hashlib
import lzma
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tarfile
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
from target import FIRMWARE_SHA256, KERNEL_RELEASE, sha256

ANDROID_COMMIT = '8713724d30812e48201522f58806de9f4fb64178'
ANDROID_ARCHIVE = '4131c7a5ac8c7510740d9a8091f974193b3a4ee28360553de117400cc59a44a4'
CONFIG_SHA256 = '8f894b7fe6690c1b26025a720a41930590c0edd5f7a69c50df5ffb7a249dd91a'
PATCHES = {
    'patch-5.15.167-168.xz': ('a25ea58d80e9794a65ab7d49fba9e8f7b793671fbecd28e39e2f6a3559ee6bec', 1),
    'patch-5.15.168-169.xz': ('6a5d3cfc850db5823e3138c0c20c1ef51e74290d6cbc3706314f331e4045e7e5', 0),
    'patch-5.15.169-170.xz': ('31de7a7b6933d1622bd27e02665f812510cf68497858f358a6fd66010df680db', 1),
}


def stock_config(firmware):
    if sha256(firmware) != FIRMWARE_SHA256:
        raise ValueError('unsupported stock firmware ZIP')
    with zipfile.ZipFile(firmware) as archive:
        boot = archive.read('boot.img')
    if boot[:8] != b'ANDROID!':
        raise ValueError('unrecognized stock boot image')
    size = struct.unpack_from('<I', boot, 8)[0]
    page = struct.unpack_from('<I', boot, 36)[0]
    if page != 4096 or page + size > len(boot):
        raise ValueError('unexpected kernel layout')
    image = boot[page:page + size]
    start = image.index(b'IKCFG_ST') + 8
    end = image.index(b'IKCFG_ED', start)
    config = gzip.decompress(image[start:end])
    if hashlib.sha256(config).hexdigest() != CONFIG_SHA256:
        raise ValueError('stock kernel configuration does not match the qualification')
    return config


def prepare(stock_firmware, android_archive, patches, output, llvm):
    config = stock_config(stock_firmware)
    if sha256(android_archive) != ANDROID_ARCHIVE:
        raise ValueError('Android common archive does not match the pinned commit archive')
    for name, (digest, _) in PATCHES.items():
        if sha256(patches / name) != digest:
            raise ValueError('unexpected stable patch: ' + name)
    if any(character.isspace() or character == ':' for character in str(output)):
        raise ValueError('kernel build directory cannot contain spaces or colons')
    output.mkdir(mode=0o700)
    source = output / 'src'
    build = output / 'build'
    source.mkdir()
    build.mkdir()
    with tarfile.open(android_archive, 'r:gz') as archive:
        archive.extractall(source, filter='data')
    # The Android branch has some of these commits already. The two expected
    # partial applications are fixed to exact inputs and used only for headers.
    for name, (_, expected_result) in PATCHES.items():
        patch = lzma.decompress((patches / name).read_bytes())
        with (output / (name + '.log')).open('wb') as log:
            run = subprocess.run(['patch', '--batch', '--forward', '-p1'], input=patch,
                                 stdout=log, stderr=subprocess.STDOUT, cwd=source)
        if run.returncode != expected_result:
            raise RuntimeError('stable patch application differs: ' + name)
    for reject in source.rglob('*.rej'):
        reject.unlink()
    (build / '.config').write_bytes(config)
    command = ['make', '-C', str(source), f'O={build}', 'ARCH=arm64', f'LLVM={llvm}']
    for task in ('olddefconfig', 'modules_prepare'):
        subprocess.run([*command, task], check=True)
    if (build / 'include/config/kernel.release').read_text().strip() != KERNEL_RELEASE:
        raise RuntimeError('prepared headers have the wrong kernel release')
    shutil.copyfile(build / '.config', output / 'generated.config')
    print(f'Header build: {build}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stock-firmware', type=Path, required=True)
    parser.add_argument('--android-archive', type=Path, required=True,
                        help=f'https://android.googlesource.com/kernel/common/+archive/{ANDROID_COMMIT}.tar.gz')
    parser.add_argument('--patches', type=Path, required=True, help='directory with the three pinned kernel.org patches')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--llvm', default='1')
    args = parser.parse_args()
    prepare(args.stock_firmware, args.android_archive, args.patches.resolve(), args.output.resolve(), args.llvm)


if __name__ == '__main__':
    main()
