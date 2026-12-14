#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""GPR transport and lifecycle for an application-owned cellular voice graph."""
import os
from pathlib import Path
import secrets
import select
import signal
import stat
import struct
import time

from trace_buffer import RecentList



DEVICE = Path('/sys/bus/rpmsg/devices/4080000.remoteproc-mss:glink-edge.modem_apps.-1.-1')
DOMAIN = 2
APM = 1
BASIC = 0x02001005
GET_STATE, STATE_REPLY = 0x01001021, 0x02001007
OPEN, PREPARE, START, STOP, CLOSE = range(0x01001000, 0x01001005)
SET_CFG = 0x01001006
MAP, MAP_REPLY, UNMAP = 0x0100100C, 0x02001001, 0x0100100D
WRITE, READ = 0x0400100A, 0x0400100B
WRITE_DONE, READ_DONE = 0x05001004, 0x05001005
REGISTER_EVENTS, MEDIA_FORMAT_EVENT = 0x0100100E, 0x06001000


class DspRejected(RuntimeError):
    def __init__(self, opcode, status):
        self.opcode, self.status = opcode, status
        super().__init__('DSP rejected %s: status %d' % (hex(opcode), status))


def words(*values):
    return struct.pack('<%dI' % len(values), *values)


def prop(pid, data):
    return words(pid, len(data)) + data


def param(miid, pid, data):
    result = words(miid, pid, len(data), 0) + data
    return result + bytes((-len(result)) % 8)


def apm_payload(data):
    return words(0, 0, 0, len(data)) + data


def parameter_results(data):
    """Read result fields only from our own serialized APM parameter list."""
    rows, offset = [], 0
    while offset < len(data):
        if offset + 16 > len(data):
            raise ValueError('truncated parameter header in owned buffer')
        miid, pid, size, error = struct.unpack_from('<4I', data, offset)
        end = offset + 16 + ((size + 7) & ~7)
        if end > len(data):
            raise ValueError('truncated parameter payload in owned buffer')
        rows.append(dict(module=hex(miid), parameter=hex(pid), size=size, error=error))
        offset = end
    return rows


def packet(port, destination, token, opcode, payload=b''):
    size = 24 + len(payload)
    if size > 512:
        raise ValueError('packet exceeds the verified small-message transport limit')
    return words((size << 8) | 0x60, DOMAIN | (3 << 8), port, destination, token, opcode) + payload


def parse_packet(data, port):
    if len(data) < 24:
        raise ValueError('short GPR packet')
    h = struct.unpack_from('<6I', data)
    if h[0] & 15 or (h[0] >> 4) & 15 != 6 or h[0] >> 8 != len(data):
        raise ValueError('invalid GPR length/version')
    if (h[1] >> 8) & 255 != DOMAIN or h[1] & 255 != 3 or h[3] != port:
        raise ValueError('packet does not belong to the private client')
    return h[2], h[4], h[5], data[24:]


class Gpr:
    def __init__(self, fd):
        self.fd = fd
        self.port = 0x7C600000 | (os.getpid() & 0xFFFF)
        self.tokens = set()
        self.pending = []
        self.log = RecentList(128)

    def record(self, entry):
        self.log.append(entry)

    def send(self, destination, opcode, payload=b''):
        token = secrets.randbits(32)
        while token == 0 or token in self.tokens:
            token = secrets.randbits(32)
        self.tokens.add(token)
        data = packet(self.port, destination, token, opcode, payload)
        self.record({'send': hex(opcode), 'destination': hex(destination), 'token': token, 'bytes': len(data)})
        if os.write(self.fd, data) != len(data):
            raise RuntimeError('short GPR write')
        return token

    def wait(self, source, token, opcode, timeout=2, *, response=None):
        expected = response or {GET_STATE: STATE_REPLY, MAP: MAP_REPLY,
                                WRITE: WRITE_DONE, READ: READ_DONE}.get(opcode, BASIC)
        deadline = time.monotonic() + timeout
        while True:
            for i, p in enumerate(self.pending):
                if p[0] == source and p[1] == token and p[2] in (BASIC, expected):
                    self.pending.pop(i)
                    self.tokens.discard(token)
                    self.record({'reply': hex(p[2]), 'source': hex(source), 'token': token, 'payload_bytes': len(p[3])})
                    if p[2] == BASIC:
                        if len(p[3]) != 8:
                            raise ValueError('invalid basic result')
                        original, status = struct.unpack('<2I', p[3])
                        if original != opcode:
                            raise ValueError('basic result does not match the command')
                        if status:
                            raise DspRejected(opcode, status)
                        return BASIC, p[3]
                    return p[2], p[3]
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([self.fd], [], [], left)[0]:
                raise TimeoutError('no matching DSP response %s for command %s' % (hex(expected), hex(opcode)))
            self.receive_packet()

    def receive_packet(self):
        data = os.read(self.fd, 65536)
        if not data:
            raise EOFError('RPMSG endpoint closed')
        p = parse_packet(data, self.port)
        if self.handle_event(p):
            return
        if p[1] not in self.tokens:
            raise ValueError('reply has a foreign token')
        self.pending.append(p)

    def pump(self, limit=64, *, deadline=None):
        """Receive available asynchronous completions without waiting for TX.

        The same packet/port/token/event validation applies as in wait().
        Bound the work per PCM tick even when the peer continuously writes.
        """
        if not 1 <= limit <= 256:
            raise ValueError('GPR pump limit must be 1..256')
        count=0
        while (count<limit and (deadline is None or time.monotonic()<deadline)
               and select.select([self.fd],[],[],0)[0]):
            self.receive_packet()
            count+=1
        return count

    def handle_event(self, packet):
        """Subclasses may validate asynchronous events from their own modules."""
        return False

    def command(self, opcode, payload=b'', destination=APM):
        token = self.send(destination, opcode, payload)
        return self.wait(destination, token, opcode)


def retain_buffer(buffer, report):
    # If CLOSE/UNMAP were not acknowledged, do not return DMA pages to the
    # heap while the DSP might still reference them. A private keeper retains
    # the FD until an operator completes the recorded cleanup contract.
    pid = os.fork()
    if pid == 0:
        keep = {buffer.fd, getattr(buffer, 'control', None)}
        for path in list(Path('/proc/self/fd').iterdir()):
            fd = int(path.name)
            if fd not in keep:
                try:
                    os.close(fd)
                except OSError:
                    pass
        while True:
            signal.pause()
    report['retained_dma_pid'] = pid
    report['retained_dma_fd'] = buffer.fd
    if getattr(buffer, 'control', None) is not None:
        report['retained_dma_control_fd'] = buffer.control
    report['cleanup_required'] = True


def run_owned_graph(open_graph, graph_list, buffer_type, gpr_type):
    base = 0x7D000000 | (secrets.randbits(20) << 4)
    sg, container, wr, rd = (base + i for i in range(1, 5))
    report = {'ids': {key: hex(value) for key, value in
                      dict(sg=sg, container=container, write=wr, read=rd).items()},
              'graph_opened': False, 'buffer_mapped': False, 'dma_unshared': False}
    fd = None
    bound = False
    gpr = None
    buffer = None
    mapped = 0
    map_attempted = open_attempted = False
    closed = unmapped = False
    open_body = None
    previous = (DEVICE / 'driver_override').read_text().strip()
    if (DEVICE / 'driver').exists() or previous not in ('', '(null)'):
        raise RuntimeError('RPMSG channel has an existing owner')
    try:
        (DEVICE / 'driver_override').write_text('rpmsg_chrdev\n')
        Path('/sys/bus/rpmsg/drivers/rpmsg_chrdev/bind').write_text(DEVICE.name+'\n')
        bound = True
        deadline = time.monotonic()+2
        while not Path('/dev/rpmsg0').exists() and time.monotonic() < deadline:
            time.sleep(.05)
        ep = Path('/sys/class/rpmsg/rpmsg0').resolve(strict=True)
        if DEVICE.resolve(strict=True) not in ep.parents:
            raise RuntimeError('RPMSG endpoint is not the owned modem_apps channel')
        device_stat = Path('/dev/rpmsg0').stat()
        if (not stat.S_ISCHR(device_stat.st_mode) or (ep/'dev').read_text().strip() !=
                '%d:%d' % (os.major(device_stat.st_rdev), os.minor(device_stat.st_rdev))):
            raise RuntimeError('RPMSG device identity mismatch')
        fd = os.open('/dev/rpmsg0', os.O_RDWR | os.O_NONBLOCK)
        gpr = gpr_type(fd)
        opcode, data = gpr.command(GET_STATE)
        if opcode != STATE_REPLY or data != words(1):
            raise RuntimeError('audio subsystem is not ready')
        open_body = open_graph(sg, container, wr, rd)[16:]
        # APM may retain this payload until CLOSE; keep it on a separate page.
        buffer = buffer_type(12288)
        buffer.write(8192, open_body)
        buffer.prepare()
        report['dma_prepared'] = True
        map_attempted = True
        try:
            opcode, data = gpr.command(MAP, struct.pack('<HHI3I', 3, 1, 0,
                                                      buffer.physical, 0, buffer.size))
        except DspRejected:
            map_attempted = False
            raise
        if opcode != MAP_REPLY or len(data) != 4 or not struct.unpack('<I', data)[0]:
            raise RuntimeError('invalid owned buffer map response')
        mapped = struct.unpack('<I', data)[0]
        report['buffer_mapped'] = True
        open_attempted = True
        try:
            opcode, data = gpr.command(OPEN, words(buffer.physical + 8192, 0, mapped, len(open_body)))
        except DspRejected:
            open_attempted = False
            raise
        if opcode != BASIC:
            raise RuntimeError('unexpected graph open reply')
        report['graph_opened'] = True
    except Exception as exc:
        report['error'] = {'type': type(exc).__name__, 'message': str(exc)}
    finally:
        if open_body is not None and buffer is not None and mapped:
            try:
                report['open_parameter_results'] = parameter_results(buffer.read(8192, len(open_body)))
            except Exception as exc:
                report['parameter_readback_error'] = str(exc)
        if gpr is not None and open_attempted:
            try:
                # CLOSE stops and releases this private graph even if START or
                # an earlier reply was lost. No existing SGID appears here.
                gpr.command(CLOSE, graph_list(sg))
                closed = True
            except Exception as exc:
                report['close_error'] = str(exc)
        if gpr is not None and mapped and (closed or not open_attempted):
            try:
                gpr.command(UNMAP, words(mapped))
                unmapped = True
            except Exception as exc:
                report['unmap_error'] = str(exc)
        if buffer is not None:
            report['dma_unshared'] = not buffer.shared
            preserve = map_attempted and not ((closed or not open_attempted) and unmapped)
            if buffer.shared and not preserve:
                try:
                    buffer.finish()
                    report['dma_unshared'] = True
                except Exception as exc:
                    report['dma_unshare_error'] = str(exc)
                    preserve = True
            if preserve:
                retain_buffer(buffer, report)
            buffer.close()
        else:
            report['dma_unshared'] = True
        if fd is not None:
            os.close(fd)
        if bound:
            try:
                Path('/sys/bus/rpmsg/drivers/rpmsg_chrdev/unbind').write_text(DEVICE.name+'\n')
            except OSError as exc:
                # A modem SSR can remove the RPMSG device. Preserve the
                # failed CLOSE/UNMAP and retained-buffer evidence regardless.
                report['endpoint_unbind_error'] = str(exc)
        deadline = time.monotonic()+2
        while not (DEVICE/'driver_override').exists() and time.monotonic() < deadline:
            time.sleep(.05)
        if (DEVICE/'driver_override').exists() and not (DEVICE/'driver').exists():
            if (DEVICE/'driver_override').read_text().strip() in ('', '(null)', 'rpmsg_chrdev'):
                (DEVICE/'driver_override').write_text('\n')
        # Unbind/recreation and driver_override clearing can become visible
        # asynchronously. The first immediate read is not a cleanup verdict.
        deadline = time.monotonic()+2
        while True:
            restored = ((DEVICE/'driver_override').exists() and
                not (DEVICE/'driver').exists() and
                (DEVICE/'driver_override').read_text().strip() in ('','(null)'))
            if restored or time.monotonic() >= deadline:
                break
            time.sleep(.05)
        report['endpoint_restored'] = restored
        report.update(graph_closed=closed or not open_attempted,
                      buffer_unmapped=unmapped or not map_attempted,
                      transactions=gpr.log if gpr is not None else [])
    return report
