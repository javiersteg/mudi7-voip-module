#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Build the GL-E5800 audio kernel module and three ARM64 PCM libraries."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'runtime'))
from target import ARTIFACTS, FIRMWARE_SHA256, KERNEL_NOTES, KERNEL_RELEASE, sha256

STOCK_VERMAGIC = '5.15.170-perf SMP preempt mod_unload aarch64'
STOCK_IMPORTS = frozenset('''__arch_copy_from_user __arch_copy_to_user __mutex_init __stack_chk_fail
_printk arm64_const_caps_ready cpu_hwcap_keys cpu_hwcaps dma_buf_attach dma_buf_detach
 dma_buf_get dma_buf_map_attachment dma_buf_put dma_buf_unmap_attachment dma_set_coherent_mask
 dma_set_mask gic_nonsecure_priorities hyp_assign_phys kfree kmalloc_caches kmem_cache_alloc_trace
 memset misc_deregister misc_register module_put mutex_lock mutex_unlock no_llseek of_device_is_compatible
 of_find_node_opts_by_path of_find_property of_get_property platform_device_register_full
 platform_device_unregister strcmp try_module_get'''.split())


def run(*command):
    subprocess.run(command, check=True)


def capture(*command):
    return subprocess.check_output(command, text=True).strip()


def check_artifact(path, *, readelf='aarch64-linux-gnu-readelf'):
    sections = capture(readelf, '-h', str(path))
    if 'AArch64' not in sections or 'little endian' not in sections:
        raise ValueError(f'{path.name}: expected a little-endian ARM64 ELF')
    if path.suffix == '.ko':
        if 'REL (Relocatable file)' not in sections:
            raise ValueError('kernel driver is not a relocatable module')
        info = capture('modinfo', '-F', 'vermagic', str(path))
        if info != STOCK_VERMAGIC:
            raise ValueError('driver vermagic differs from stock: ' + info)
        modules = capture(readelf, '-Ws', str(path))
        imports = {row.split()[-1] for row in modules.splitlines() if ' UND ' in row and len(row.split()) == 8}
        if imports != STOCK_IMPORTS:
            raise ValueError('driver imports differ from the qualified GL-E5800 module: ' +
                             ', '.join(sorted(imports ^ STOCK_IMPORTS)))
    else:
        if 'DYN (Shared object file)' not in sections or '(NEEDED)' in capture(readelf, '-d', str(path)):
            raise ValueError(f'{path.name}: expected a self-contained shared library')


def build(kernel_build, stock_firmware, output, *, llvm, cc, reconstructed=False):
    if sha256(stock_firmware) != FIRMWARE_SHA256:
        raise ValueError('use the verified stock 4.10.4 release1 ZIP')
    if (kernel_build / 'include/config/kernel.release').read_text().strip() != KERNEL_RELEASE:
        raise ValueError('prepared kernel build has the wrong release')
    config = (kernel_build / '.config').read_text()
    if 'CONFIG_MODVERSIONS=y' in config or 'CONFIG_MODULE_SIG_FORCE=y' in config:
        raise ValueError('prepared kernel features differ from the stock build')
    if not (kernel_build / 'Module.symvers').is_file() and not reconstructed:
        raise ValueError('Module.symvers is missing; use the qualified header preparation or vendor kernel build')
    if output.exists():
        raise ValueError('choose a new output directory')
    with tempfile.TemporaryDirectory(prefix='mudi7-voip-native-') as name:
        stage = Path(name)
        module = stage / 'pcm/kernel'
        module.mkdir(parents=True)
        for file in ('Makefile', 'mudi_audio_dma.c', 'mudi_audio_shared.c'):
            shutil.copyfile(REPO / 'runtime/pcm/kernel' / file, module / file)
        command = ['make', '-C', str(kernel_build), 'ARCH=arm64', f'LLVM={llvm}', f'M={module}']
        if reconstructed:
            command.append('KBUILD_MODPOST_WARN=1')
        run(*command, 'modules')
        run('aarch64-linux-gnu-strip', '--strip-debug', str(stage / ARTIFACTS[0]))
        for relative in ARTIFACTS[1:]:
            target = stage / relative
            source = (REPO / 'runtime' / relative).with_suffix('.c')
            run(cc, '-O2', '-ffreestanding', '-fno-builtin', '-nostdlib', '-shared', '-fPIC',
                '-Wl,--build-id=none', '-Wl,--no-undefined', '-o', str(target), str(source))
        manifest = {}
        for relative in ARTIFACTS:
            path = stage / relative
            check_artifact(path)
            manifest[relative] = sha256(path)
        output.mkdir(parents=True, mode=0o700)
        for relative in ARTIFACTS:
            dest = output / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(stage / relative, dest)
        (output / 'native-build.json').write_text(json.dumps({
            'firmware_sha256': FIRMWARE_SHA256, 'kernel_notes_sha256': KERNEL_NOTES,
            'files': manifest,
        }, indent=2) + '\n')
    print(f'Four validated native artifacts in {output}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kernel-build', type=Path, required=True)
    parser.add_argument('--stock-firmware', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--llvm', default='1', help='Kbuild LLVM selector, e.g. -18 or /opt/llvm/bin/')
    parser.add_argument('--cc', default='aarch64-linux-gnu-gcc', help='ARM64 userspace compiler')
    parser.add_argument('--reconstructed-headers', action='store_true',
                        help='permit the qualified Android-common header build without Module.symvers')
    args = parser.parse_args()
    build(args.kernel_build.resolve(), args.stock_firmware, args.output, llvm=args.llvm, cc=args.cc,
          reconstructed=args.reconstructed_headers)


if __name__ == '__main__':
    main()
