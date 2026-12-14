#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Build a local GL-E5800 4.10.4 OTA containing the public VoIP application."""

import argparse
from collections import defaultdict
import copy
import hashlib
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile
import zipfile

from package import stage_system
from target import FIRMWARE_SHA256, sha256

BLOCK = 4096
SYSTEM_BLOCKS = 202240
CHUNK = 1024 * 1024
UPDATER = 'META-INF/com/google/android/updater-script'
BLOCK_LIST = 'system.transfer.list'
DATA = 'system.new.dat'
MODIFIED = {UPDATER, BLOCK_LIST, DATA}
CHECK = re.compile(r'(range_sha1\("/dev/block/bootdevice/by-name/system", "([\d,]+)"\) == ")([a-f0-9]{40})(")')
BASE_URL = 'https://fw.gl-inet.com/firmware/e5800/release/e5800-4.10.4_release1-1109-1124-1795508127.zip'


def ranges(expression):
    count, *coordinates = map(int, expression.split(','))
    if count != len(coordinates) or count < 2 or count % 2:
        raise ValueError('malformed firmware block range')
    result = list(zip(coordinates[::2], coordinates[1::2]))
    if any(not 0 <= start < end <= SYSTEM_BLOCKS for start, end in result):
        raise ValueError('range lies outside the system partition')
    return result


def chunks(stream, length):
    while length:
        data = stream.read(min(length, CHUNK))
        if not data:
            raise ValueError('truncated firmware data')
        length -= len(data)
        yield data


def verify_members(archive):
    names = archive.namelist()
    if len(set(names)) != len(names) or archive.comment:
        raise ValueError('OTA must be the supported unsigned stock archive')
    for name in names:
        if (PurePosixPath(name).is_absolute() or '..' in PurePosixPath(name).parts or
                name.startswith('META-INF/') and name.upper().endswith(('.RSA', '.DSA', '.EC', '.SF'))):
            raise ValueError('unsupported signed archive or member path')
    if archive.getinfo('system.patch.dat').file_size != 0:
        raise ValueError('a full stock image is required')


def unpack_system(archive, image):
    verify_members(archive)
    version, count, slots, entries, *operations = archive.read(BLOCK_LIST).decode('ascii').splitlines()
    if (version, slots, entries) != ('3', '0', '0') or not 0 < int(count) <= SYSTEM_BLOCKS:
        raise ValueError('unsupported transfer list header')
    covered = defaultdict(set)
    with archive.open(DATA) as stream, image.open('xb') as target:
        target.truncate(SYSTEM_BLOCKS * BLOCK)
        for row in operations:
            operation, expression = row.split()
            if operation not in ('new', 'zero', 'erase'):
                raise ValueError('only a full block OTA is supported')
            for start, end in ranges(expression):
                positions = range(start, end)
                if covered[operation].intersection(positions):
                    raise ValueError('overlapping transfer ranges')
                covered[operation].update(positions)
                if operation == 'new':
                    target.seek(start * BLOCK)
                    for data in chunks(stream, (end - start) * BLOCK):
                        target.write(data)
        if stream.read(1) or len(covered['new'] | covered['zero']) != int(count):
            raise ValueError('stock system byte count differs from transfer list')
    if covered['new'].intersection(covered['zero'] | covered['erase']):
        raise ValueError('stock update overlaps system data and empty blocks')
    if len(covered['new'] | covered['zero'] | covered['erase']) != SYSTEM_BLOCKS:
        raise ValueError('stock transfer list does not cover the expected partition')
    return covered


def range_sha1(image, expression):
    digest = hashlib.sha1()
    with image.open('rb') as stream:
        for start, end in ranges(expression):
            stream.seek(start * BLOCK)
            for data in chunks(stream, (end - start) * BLOCK):
                digest.update(data)
    return digest.hexdigest()


def debugfs(image, command):
    return subprocess.check_output(['debugfs', '-R', command, str(image)], stderr=subprocess.PIPE)


def add_files(image, tree, work):
    commands = []
    files = sorted(path for path in tree.rglob('*') if path.is_file())
    directories = {parent for file in files for parent in file.relative_to(tree).parents if str(parent) != '.'}
    for relative in sorted(directories, key=lambda p: (len(p.parts), p)):
        path = '/' + relative.as_posix()
        inode = debugfs(image, f'stat {path}')
        if inode:
            if b'Type: directory' not in inode:
                raise ValueError(f'stock path is not a directory: {path}')
        else:
            commands.extend((f'mkdir {path}', f'set_inode_field {path} mode 040755',
                             f'set_inode_field {path} uid 0', f'set_inode_field {path} gid 0'))
    for file in files:
        path = '/' + file.relative_to(tree).as_posix()
        if debugfs(image, f'stat {path}'):
            raise ValueError(f'the image would replace an existing file: {path}')
        mode = '0100755' if file.stat().st_mode & 0o100 else '0100644'
        commands.extend((f'write "{file}" {path}', f'set_inode_field {path} mode {mode}',
                         f'set_inode_field {path} uid 0', f'set_inode_field {path} gid 0'))
    batch = work / 'files.debugfs'
    batch.write_text('\n'.join(commands) + '\n')
    subprocess.run(['debugfs', '-w', '-f', str(batch), str(image)], check=True, capture_output=True)
    subprocess.run(['e2fsck', '-fn', str(image)], check=True, capture_output=True)
    for file in files:
        path = '/' + file.relative_to(tree).as_posix()
        if debugfs(image, 'cat ' + path) != file.read_bytes():
            raise ValueError(f'ext4 payload verification failed for {path}')
        mode = b'0755' if file.stat().st_mode & 0o100 else b'0644'
        if not re.search(rb'Mode:\s+' + mode + rb'\b', debugfs(image, 'stat ' + path)):
            raise ValueError(f'ext4 permissions differ for {path}')
    return len(files)


def zip_digest(archive, name):
    with archive.open(name) as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def build_ota(base, native, output):
    if sha256(base) != FIRMWARE_SHA256:
        raise ValueError('base differs from the verified GL-E5800 4.10.4 release1 ZIP')
    if output.exists():
        raise ValueError('choose a new output file')
    with tempfile.TemporaryDirectory(prefix='mudi7-voip-ota-') as folder, zipfile.ZipFile(base) as archive:
        work = Path(folder)
        image = work / 'system.img'
        unpack_system(archive, image)
        updater = archive.read(UPDATER).decode('ascii')
        checks = list(CHECK.finditer(updater))
        if len(checks) != 2 or any(range_sha1(image, row[2]) != row[3] for row in checks):
            raise ValueError('stock updater range checks differ from the system image')
        stage_system(work / 'overlay', native)
        count = add_files(image, work / 'overlay', work)
        updater = CHECK.sub(lambda m: m[1] + range_sha1(image, m[2]) + m[4], updater)
        changelog = 'system partition verification failed'
        updater = updater.replace('system partition has unexpected non-zero contents after OTA update', changelog)
        transfer = '\n'.join(['3', str(SYSTEM_BLOCKS), '0', '0'] + [
            f'new 2,{start},{min(start+1024, SYSTEM_BLOCKS)}' for start in range(0, SYSTEM_BLOCKS, 1024)
        ]) + '\n'
        image_digest = sha256(image)
        with tempfile.TemporaryDirectory(prefix='.mudi7-voip-', dir=output.absolute().parent) as dest:
            staged = Path(dest) / 'ota.zip'
            with zipfile.ZipFile(staged, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as result:
                for info in archive.infolist():
                    entry = copy.copy(info)
                    if info.filename in (UPDATER, BLOCK_LIST):
                        result.writestr(entry, updater if info.filename == UPDATER else transfer)
                    else:
                        stream = image.open('rb') if info.filename == DATA else archive.open(info)
                        with stream, result.open(entry, 'w') as destination:
                            shutil.copyfileobj(stream, destination, CHUNK)
            with zipfile.ZipFile(staged) as finished:
                if (finished.namelist() != archive.namelist() or finished.testzip() is not None or
                        zip_digest(finished, DATA) != image_digest):
                    raise ValueError('generated OTA archive verification failed')
                for name in archive.namelist():
                    if name not in MODIFIED and zip_digest(archive, name) != zip_digest(finished, name):
                        raise ValueError(f'unexpected OTA member change: {name}')
            # Link atomically without overwriting an existing file.
            output.hardlink_to(staged)
    print(f'OTA: {output}\nInstalled voice files: {count}\nSHA-256: {sha256(output)}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', type=Path, required=True, help=BASE_URL)
    parser.add_argument('--native', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    build_ota(args.base, args.native, args.output)


if __name__ == '__main__':
    main()
