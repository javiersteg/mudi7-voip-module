# SPDX-License-Identifier: AGPL-3.0-only
"""Observe audio format and timing using the stock diagnostic callback API."""

from collections import Counter
import ctypes
import queue
from pathlib import Path
import socket
import struct
import threading
import time

from diag_client import DiagClient
from target import DIAG_DAEMON_SHA, sha256

GRAPH_SSID = 8500
VOICE_SSID = 17
VOICE_MASK = 6
LOG_COUNT = 0x88b


class DrainRejected(RuntimeError):
    """The modem declined this request to flush buffered diagnostic records."""


def crc16_x25(data):
    value = 0xffff
    for byte in data:
        value ^= byte
        for _ in range(8):
            value = (value >> 1) ^ (0x8408 if value & 1 else 0)
    return value ^ 0xffff


def records(pending, chunk, counters):
    pending.extend(chunk)
    parts = pending.split(b'\x7e')
    pending[:] = parts.pop()
    if len(pending) > (1 << 20):
        raise ValueError('unterminated modem callback record')
    for frame in parts:
        if not frame:
            continue
        data = bytearray()
        index = 0
        while index < len(frame):
            byte = frame[index]
            index += 1
            if byte == 0x7d:
                if index == len(frame):
                    break
                byte = frame[index] ^ 0x20
                index += 1
            data.append(byte)
        else:
            if len(data) >= 3 and crc16_x25(data[:-2]) == int.from_bytes(data[-2:], 'little'):
                yield bytes(data[:-2])
                continue
        counters['callback_frame_errors'] += 1


def set_mask(ssid, mask):
    if (ssid, mask) not in ((GRAPH_SSID, 0), (VOICE_SSID, 0), (VOICE_SSID, VOICE_MASK)):
        raise ValueError('unsupported voice metadata mask')
    return struct.pack('<BBHHBBI', 0x7d, 4, ssid, ssid, 0, 0, mask)


def get_mask(ssid):
    if ssid not in (GRAPH_SSID, VOICE_SSID):
        raise ValueError('unsupported voice metadata group')
    return struct.pack('<BBHHHB', 0x4b, 0x12, 0x806, ssid, ssid, 1)


def mask_reply(packet, request, mask, *, readback):
    prefix = request if readback else request[:6]
    if not packet.startswith(prefix):
        return None
    rest = packet[len(prefix):]
    shape = (b'\x01\x00\x00' if readback else b'\x01\x00') + struct.pack('<I', mask)
    return rest == shape


class VoiceDiagnostics(DiagClient):
    def __init__(self):
        super().__init__(capacity=128)
        self.pending = bytearray()
        self.counters = Counter()
        self.condition = threading.Lock()
        self.done = threading.Event()
        self.parser = None
        self.reply = None
        self.error = None
        self.peer_verified = False

    def _receive(self, pointer, length, context):
        if not 0 < length <= (1 << 20):
            return 0
        chunk = ctypes.string_at(pointer, length)
        self.callbacks += 1
        self.bytes_received += length
        with self.condition:
            try:
                for packet in records(self.pending, chunk, self.counters):
                    if self.parser is not None:
                        reply = self.parser(packet)
                        if reply is not None:
                            self.reply = reply
                            self.parser = None
                            self.done.set()
                    if len(packet) >= 18 and packet[0] == 0x99:
                        try:
                            self.queue.put_nowait(packet)
                        except queue.Full:
                            self.dropped += 1
            except (ValueError, struct.error) as error:
                self.error = str(error)
                self.done.set()
        return 0

    def query(self, request, parser):
        with self.condition:
            self.done.clear()
            self.reply = None
            self.parser = parser
        self.send(request)
        if not self.done.wait(5):
            raise RuntimeError('modem diagnostic mask acknowledgement timed out')
        if self.error:
            raise RuntimeError('modem callback failed: ' + self.error)
        return self.reply

    def verify_peer(self):
        descriptor = ctypes.c_int.in_dll(self.library, 'diag_fd').value
        with socket.fromfd(descriptor, socket.AF_UNIX, socket.SOCK_SEQPACKET) as peer:
            pid, uid, gid = struct.unpack('<3i', peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if (uid, gid) != (1000, 1000) or sha256(Path('/proc') / str(pid) / 'exe') != DIAG_DAEMON_SHA:
            raise RuntimeError('unexpected modem diagnostic socket peer')
        self.peer_verified = True

    def mask(self, ssid, value):
        request = set_mask(ssid, value)
        if not self.query(request, lambda p: mask_reply(p, request, value, readback=False)):
            raise RuntimeError('modem rejected the voice metadata mask')

    def verify_mask(self, ssid, value):
        request = get_mask(ssid)
        for _ in range(3):
            if self.query(request, lambda p: mask_reply(p, request, value, readback=True)):
                return
            time.sleep(.35)
        raise RuntimeError('active modem voice metadata mask differs')

    def configure_voice(self):
        self.verify_peer()
        super().configure_voice()
        self.mask(GRAPH_SSID, 0)
        bitmap = bytes((LOG_COUNT + 7) // 8)
        request = struct.pack('<IIII', 0x73, 3, 1, LOG_COUNT) + bitmap
        prefix = struct.pack('<5I', 0x73, 3, 0, 1, LOG_COUNT)
        if not self.query(request, lambda p: p[len(prefix):] == bitmap if p.startswith(prefix) else None):
            raise RuntimeError('modem audio log mask is not empty')
        self.verify_mask(GRAPH_SSID, 0)
        self.mask(VOICE_SSID, VOICE_MASK)
        self.verify_mask(VOICE_SSID, VOICE_MASK)

    def quiet(self):
        if self.peer_verified and self.configured:
            self.mask(VOICE_SSID, 0)
            self.mask(GRAPH_SSID, 0)
            self.verify_mask(VOICE_SSID, 0)
            self.verify_mask(GRAPH_SSID, 0)

    def drain_modem_diagnostics(self):
        function = self.library.diag_peripheral_buffering_drain_immediate
        function.argtypes = (ctypes.c_ubyte,)
        function.restype = ctypes.c_int
        if function(0) != 1:
            raise DrainRejected('modem diagnostic drain was not accepted')
