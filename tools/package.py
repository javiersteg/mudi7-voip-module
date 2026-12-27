#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Create the standalone installation bundle from the community source tree."""

import argparse
import gzip
from pathlib import Path
import shutil
import sys
import tarfile
import tempfile

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'runtime'))
from build_native import check_artifact
from target import ARTIFACTS, native_artifact, sha256

INSTALL_ROOT = Path('usr/lib/mudi7-voip')
PYTHON_FILES = (
    'call_control.py', 'call_control_client.py', 'call_journal.py', 'cellular_observation.py',
    'configure.py', 'modem_at.py', 'owned_voice_media.py', 'owned_voice_routes.py', 'pcm_framing.py',
    'pcm_rates.py', 'pcm_report.py', 'pcm_rx_quality.py', 'pcm_service.py', 'supervise.py', 'target.py', 'trace_buffer.py',
    'voice_admin.py', 'voice_panel.py',
    'pcm/diag_client.py', 'pcm/native_voice_setup.py', 'pcm/owned_audio_kernel_dma.py',
    'pcm/owned_audio_shared_dma.py', 'pcm/owned_pcm_graph.py', 'pcm/owned_ttr_metadata.py',
    'pcm/owned_voice_graph.py', 'pcm/owned_voice_worker.py', 'pcm/pcm_tick_budget.py', 'pcm/voice_diagnostics.py',
)
ASTERISK_FILES = ('acl.conf', 'asterisk.conf', 'ccss.conf', 'cdr.conf', 'cel.conf', 'features.conf',
                  'http.conf', 'indications.conf', 'logger.conf', 'modules.conf', 'pjproject.conf',
                  'rtp.conf', 'sorcery.conf', 'udptl.conf')
WEB_FILES = ('index.html', 'app.css', 'app.js')
MANUALS = ('ARCHITECTURE.md', 'BUILD.md', 'INSTALL.md', 'INVENTORY.md', 'LICENSING.md',
           'TROUBLESHOOTING.md', 'VALIDATION.md', 'WEB-PANEL.md')
SCREENSHOTS = ('overview.png', 'sim-lines.png', 'softphone-account.png', 'diagnostics.png', 'mobile.png')
ROUTER_FILES = {
    'mudi7-voip': 'usr/sbin/mudi7-voip',
    'mudi7-voip.init': 'etc/init.d/mudi7-voip',
    'mudi7-voip-panel.init': 'etc/init.d/mudi7-voip-panel',
}
SOURCE_OFFER = 'https://github.com/javiersteg/mudi7-voip-module'


def stage_system(destination, native):
    """Place only owned public files at the intended system paths."""
    root = destination / INSTALL_ROOT
    for relative in PYTHON_FILES:
        copy(REPO / 'runtime' / relative, root / relative)
    for name in ASTERISK_FILES:
        copy(REPO / 'runtime/asterisk' / name, root / 'asterisk' / name)
    for name in WEB_FILES:
        copy(REPO / 'runtime/web' / name, root / 'web' / name)
    for relative in ARTIFACTS:
        path = native_artifact(relative, root=native)
        check_artifact(path)
        copy(path, root / relative)
    copy(native / 'native-build.json', root / 'native-build.json')
    copy(REPO / 'asterisk/Dockerfile', root / 'asterisk-image/Dockerfile')
    for source, relative in ROUTER_FILES.items():
        copy(REPO / 'router' / source, destination / relative, 0o755)
    for license_path in ('LICENSE', 'LICENSES/MIT.txt', 'LICENSES/GPL-2.0-only.txt'):
        copy(REPO / license_path, root / license_path)
    version = (REPO / 'VERSION').read_text().strip()
    (root / 'SOURCE.txt').write_text(f'Mudi 7 VoIP {version}\n{SOURCE_OFFER}/tree/v{version}\n')


def copy(source, destination, mode=0o644):
    if source.is_symlink() or not source.is_file():
        raise ValueError(f'not a regular input file: {source}')
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    destination.chmod(mode)


def archive(stage, output, prefix):
    try:
        with output.open('xb') as archive_file:
            with gzip.GzipFile(filename='', fileobj=archive_file, mode='wb', mtime=0) as compressed:
                with tarfile.open(fileobj=compressed, mode='w', format=tarfile.USTAR_FORMAT) as tar:
                    for path in sorted(stage.rglob('*')):
                        if not path.is_file() or path.is_symlink():
                            continue
                        name = f'{prefix}/{path.relative_to(stage).as_posix()}'
                        entry = tar.gettarinfo(str(path), arcname=name)
                        entry.uid = entry.gid = entry.mtime = 0
                        entry.uname = entry.gname = 'root'
                        with path.open('rb') as stream:
                            tar.addfile(entry, stream)
    except BaseException:
        # Never unlink an existing artifact if opening with 'xb' refused it.
        if 'archive_file' in locals():
            output.unlink(missing_ok=True)
        raise


def build_bundle(native, output):
    with tempfile.TemporaryDirectory(prefix='mudi7-voip-bundle-') as name:
        stage = Path(name)
        stage_system(stage / 'sysroot', native)
        copy(REPO / 'router/install.sh', stage / 'install.sh', 0o755)
        for name in MANUALS + tuple('screenshots/' + image for image in SCREENSHOTS):
            copy(REPO / 'docs' / name, stage / 'docs' / name)
        copy(REPO / 'LICENSE', stage / 'LICENSE')
        for name in ('MIT.txt', 'GPL-2.0-only.txt'):
            copy(REPO / 'LICENSES' / name, stage / 'LICENSES' / name)
        files = sorted(path for path in stage.rglob('*') if path.is_file())
        (stage / 'SHA256SUMS').write_text(''.join(f'{sha256(path)}  {path.relative_to(stage)}\n' for path in files))
        archive(stage, output, 'mudi7-voip')
    print(f'Installation bundle: {output}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--native', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    build_bundle(args.native, args.output)


if __name__ == '__main__':
    main()
