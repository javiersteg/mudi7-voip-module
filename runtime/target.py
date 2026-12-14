# SPDX-License-Identifier: AGPL-3.0-only
"""Identity checks for the stock GL-E5800 kernel and local build artifacts."""

import hashlib
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent
KERNEL_RELEASE = '5.15.170-perf'
KERNEL_NOTES = '465f8a346f5fd68e7ea83cc6f2aaf638f3cc1e44f391c7be1295aea9de8895e5'
FIRMWARE_SHA256 = '72ff7c4a509d2b874841e48b43f151bcc714a320f845e810e6e4948ef01b4ef6'
DIAG_LIBRARY = Path('/usr/lib/libdiag.so.1.0.0')
DIAG_LIBRARY_SHA = '96e76010c06d27cb41b2f9d2c9647bc22d3bd81815c6e032a776cd2b05d68113'
DIAG_DAEMON_SHA = '0a05d58227ddf25d0936c4b0a93d0f586454106c4d229454b1535e22bcc55003'
RADIO_CATALOGUES = frozenset((
    '9298e9a9ddf00b5968cd4316b71786ee7735f2bbaf4067bf1cb0aa749fbe2450',
    '6720e8065dc2a10142dc4699bd55869ebec1d55b33e1bdb856b24619eb4de2c9',
))
ARTIFACTS = (
    'pcm/kernel/mudi_audio_shared.ko',
    'pcm/qtimer_read.so',
    'pcm/pcm_rates_native.so',
    'pcm/pcm_rx_native.so',
)


def sha256(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def native_artifact(relative, *, root=ROOT, required=True):
    if relative not in ARTIFACTS:
        raise ValueError('unknown native artifact')
    path = root / relative
    manifest = root / 'native-build.json'
    if not required and not manifest.exists() and not path.exists():
        return None
    if path.is_symlink() or manifest.is_symlink() or not path.is_file():
        raise RuntimeError('missing or unsafe native artifact: ' + relative)
    contract = json.loads(manifest.read_text())
    if (contract.get('kernel_notes_sha256') != KERNEL_NOTES or
            contract.get('firmware_sha256') != FIRMWARE_SHA256 or
            set(contract.get('files', ())) != set(ARTIFACTS) or
            contract['files'][relative] != sha256(path)):
        raise RuntimeError('native build manifest mismatch: ' + relative)
    return path


def validate_target(*, ready=True):
    uname = os.uname()
    if (uname.machine != 'aarch64' or uname.release != KERNEL_RELEASE or
            os.sysconf('SC_PAGE_SIZE') != 4096 or
            sha256('/sys/kernel/notes') != KERNEL_NOTES):
        raise RuntimeError('requires the exact stock GL-E5800 4.10.4 kernel build')
    if sha256(DIAG_LIBRARY) != DIAG_LIBRARY_SHA or sha256('/usr/bin/diag-router') != DIAG_DAEMON_SHA:
        raise RuntimeError('vendor modem diagnostic components differ from the qualified firmware')
    for name in ARTIFACTS:
        native_artifact(name)
    if ready:
        if Path('/sys/class/remoteproc/remoteproc0/state').read_text().strip() != 'running':
            raise RuntimeError('modem remoteproc is not running')
        catalogue = Path('/firmware/image/pinnacles/qdsp6m.qdb')
        if catalogue.is_symlink() or sha256(catalogue) not in RADIO_CATALOGUES:
            raise RuntimeError('unsupported modem audio catalogue')
