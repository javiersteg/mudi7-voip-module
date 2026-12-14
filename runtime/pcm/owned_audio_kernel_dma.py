#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Use mudi_audio_dma for owned DMA-BUF transport, without remote DSP access."""
import fcntl
import mmap
import os
import struct

ALLOC = 0xC0184800
SYNC = 0x40086200
IMPORT = 0xC0204D01
RELEASE = 0x4D02
REQUEST = '<IiQQII'


class KernelAudioBuffer:
    def __init__(self, size, *, control_path='/dev/mudi_audio_dma'):
        self.fd = self.control = self.mapping = None
        self.size = size
        if size < 4096 or size > 65536 or size % 4096:
            raise ValueError('allocation must be page aligned, 4..64 KiB')
        if os.uname().release != '5.15.170-perf' or os.sysconf('SC_PAGE_SIZE') != 4096:
            raise RuntimeError('unverified kernel geometry')
        try:
            self.control = os.open(control_path, os.O_RDWR | os.O_CLOEXEC)
            with open('/dev/dma_heap/qcom,audio', 'rb', buffering=0) as heap:
                r = bytearray(struct.pack('<QIIQ', size, 0, os.O_RDWR | os.O_CLOEXEC, 0))
                fcntl.ioctl(heap, ALLOC, r, True)
                self.fd = struct.unpack('<QIIQ', r)[1]
            r = bytearray(struct.pack(REQUEST, 1, self.fd, 0, 0, 0, 0))
            fcntl.ioctl(self.control, IMPORT, r, True)
            version, fd, address, length, flags, reserved = struct.unpack(REQUEST, r)
            if (version != 1 or fd != self.fd or length != size or flags != 1 or
                    reserved or address % 4096 or not 0x88B00000 <= address or
                    address + size > 0x88F00000):
                raise RuntimeError('unexpected kernel DMA import result')
            self.physical = address
            self.dsp_access_verified = False
            self.mapping = mmap.mmap(self.fd, size, flags=mmap.MAP_SHARED,
                                     prot=mmap.PROT_READ | mmap.PROT_WRITE)
        except BaseException:
            self.close()
            raise

    def write(self, offset, data):
        if self.mapping is None or offset < 0 or offset + len(data) > self.size:
            raise ValueError('write outside owned buffer')
        fcntl.ioctl(self.fd, SYNC, struct.pack('<Q', 2))
        try:
            self.mapping[offset:offset+len(data)] = data
        finally:
            fcntl.ioctl(self.fd, SYNC, struct.pack('<Q', 6))

    def read(self, offset, size):
        if self.mapping is None or offset < 0 or size < 0 or offset + size > self.size:
            raise ValueError('read outside owned buffer')
        fcntl.ioctl(self.fd, SYNC, struct.pack('<Q', 1))
        try:
            return self.mapping[offset:offset+size]
        finally:
            fcntl.ioctl(self.fd, SYNC, struct.pack('<Q', 5))

    def close(self):
        if self.mapping is not None:
            self.mapping.close()
            self.mapping = None
        # Closing this file unmaps/detaches and drops the kernel's buffer ref.
        if self.control is not None:
            os.close(self.control)
            self.control = None
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
