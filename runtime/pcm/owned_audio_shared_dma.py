#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Prepare only a fresh owned audio DMA-BUF via the audited Qualcomm API."""
import fcntl

from owned_audio_kernel_dma import KernelAudioBuffer

SHARE, UNSHARE = 0x4D03, 0x4D04


class SharedAudioBuffer(KernelAudioBuffer):
    def __init__(self, size):
        self.shared = False
        super().__init__(size, control_path='/dev/mudi_audio_shared')

    def prepare(self):
        fcntl.ioctl(self.control, SHARE)
        self.shared = True
        # API success is a preparation result, not a PCM consumption proof.

    def finish(self):
        if self.shared:
            fcntl.ioctl(self.control, UNSHARE)
            self.shared = False
