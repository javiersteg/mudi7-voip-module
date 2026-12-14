# SPDX-License-Identifier: MIT
"""Bounded 8kHz PCM framing for a local full-duplex worker socket."""
from collections import Counter, deque
import queue
import socket
import threading
import time
import math
import struct


class PcmSignalStats:
    """Signal levels without retaining a recording of the conversation."""
    def __init__(self):
        self.samples=self.squares=self.peak=self.nonzero=self.frames=0

    def add(self,data):
        values=struct.unpack('<%dh'%(len(data)//2),data)
        self.frames+=1
        self.samples+=len(values)
        self.squares+=sum(v*v for v in values)
        self.peak=max(self.peak,max(map(abs,values),default=0))
        self.nonzero+=sum(v!=0 for v in values)

    def snapshot(self):
        return dict(frames=self.frames,samples=self.samples,peak=self.peak,
                    nonzero_samples=self.nonzero,
                    rms=math.sqrt(self.squares/self.samples) if self.samples else None)


def ringback_frame(index):
    """Local call-progress tone, 425 Hz for 1 s followed by 4 s silence."""
    if index%250>=50:return bytes(320)
    return struct.pack('<160h',*(round(6000*math.sin(2*math.pi*425*(index*160+n)/8000))
                               for n in range(160)))


RX_HEADER = struct.Struct('!2sBBH')
RX_MAGIC, RX_VERSION = b'MR', 1
RX_AUDIO, RX_ACTIVE, RX_END = 0x10, 0xA1, 0xA2


def rx_record(kind, data):
    expected = 320 if kind == RX_AUDIO else 8 if kind in (RX_ACTIVE, RX_END) else None
    if expected is None or len(data) != expected:
        raise ValueError('invalid internal RX record kind or length')
    return RX_HEADER.pack(RX_MAGIC, RX_VERSION, kind, len(data)) + data


class RxStreamDecoder:
    """Versioned worker→parent stream; reverse microphone PCM stays raw."""
    def __init__(self):
        self.pending = bytearray()
        self.phase = 'startup'
        self.active_at = None

    def feed(self, data):
        if len(data) > 8192:
            raise ValueError('internal RX read exceeds bounded chunk size')
        self.pending.extend(data)
        result = []
        while len(self.pending) >= RX_HEADER.size:
            magic, version, kind, length = RX_HEADER.unpack_from(self.pending)
            expected = 320 if kind == RX_AUDIO else 8 if kind in (RX_ACTIVE, RX_END) else None
            if magic != RX_MAGIC or version != RX_VERSION or expected is None or length != expected:
                raise ValueError('invalid internal RX version, marker or length')
            end = RX_HEADER.size + length
            if len(self.pending) < end:
                break
            payload = bytes(self.pending[RX_HEADER.size:end])
            del self.pending[:end]
            if kind == RX_AUDIO:
                if self.phase == 'ended':
                    raise ValueError('internal RX audio after end marker')
                result.append(('audio', payload))
                continue
            stamp = struct.unpack('!d', payload)[0]
            if not math.isfinite(stamp) or stamp < 0:
                raise ValueError('invalid internal RX phase timestamp')
            if kind == RX_ACTIVE:
                if self.phase != 'startup':
                    raise ValueError('duplicate or out-of-order RX active marker')
                self.phase, self.active_at = 'active', stamp
            else:
                if self.phase != 'active' or stamp < self.active_at:
                    raise ValueError('out-of-order RX end marker')
                self.phase = 'ended'
            result.append((self.phase, stamp))
        return result

    def finish(self):
        if self.pending:
            raise ValueError('truncated internal RX record at EOF')


RX_PLAYOUT_PROFILES = {
    'low_latency': dict(capacity=8, target_frames=2, max_target_frames=5, max_frame_age=.2),
    'balanced': dict(capacity=10, target_frames=4, max_target_frames=8, max_frame_age=.24),
    # Field reports contained 320..350 ms RX bursts. Keep enough room for the
    # returned batch as well as the adaptive reserve, rather than dropping it
    # immediately at the old 240 ms capacity. No extra TX/DMA buffering.
    'robust': dict(capacity=24, target_frames=10, max_target_frames=18, max_frame_age=.6),
}


class PcmPlayoutBuffer:
    """Bounded PCM queue with an explicit two-frame playout reserve.

    Capacity is a latency ceiling, not the reserve. After an actual underrun
    collect the reserve again instead of alternating real audio and silence.
    Counters are additive; queue depth and timing gauges live in snapshot().
    """
    def __init__(self, capacity, target_frames=2, *, counters=None, clock=time.monotonic,
                 adaptive=False, max_target_frames=7, max_frame_age=.2):
        if not 1 <= target_frames <= capacity:
            raise ValueError('PCM reserve must fit the existing queue capacity')
        self.capacity, self.target_frames = capacity, target_frames
        self.initial_target = target_frames
        self.adaptive = adaptive
        self.max_target_frames = min(capacity, max_target_frames)
        self.max_frame_age = max_frame_age
        if self.max_target_frames < target_frames or max_frame_age <= 0:
            raise ValueError('invalid RX adaptation or age bound')
        self.frames = deque()
        self.lock = threading.Lock()
        self.counters = counters if counters is not None else Counter()
        self.clock = clock
        self.primed = self.started = False
        self.first_arrival = self.last_arrival = self.first_playout = None
        self.arrival_gap_max_ms = 0.
        self.high_water = 0
        self.phase = 'startup'
        self.phases = {name: dict(counters=Counter(), first_arrival_at=None,
                       last_arrival_at=None, first_playout_at=None, arrival_gap_max_ms=0.,
                       queue_high_water_frames=0) for name in ('startup', 'active', 'ended')}
        self.awaiting_growth = False

    def _count(self, key, count=1):
        self.counters[key] += count
        self.phases[self.phase]['counters'][key] += count

    def mark(self, phase, stamp):
        with self.lock:
            if (phase == 'active' and self.phase != 'startup') or (phase == 'ended' and self.phase != 'active'):
                raise ValueError('invalid RX playout phase transition')
            if phase not in ('active', 'ended'):
                raise ValueError('unknown RX playout phase')
            previous = self.phases[self.phase]
            previous['ended_at'] = stamp
            previous['queued_frames_at_end'] = len(self.frames)
            previous['target_frames_at_end'] = self.target_frames
            if self.frames:
                self._count('transition_frames_discarded' if phase == 'active' else 'tail_frames_discarded', len(self.frames))
                self.frames.clear()
            self.phase = phase
            self.phases[phase]['started_at'] = stamp
            self.primed = self.started = self.awaiting_growth = False
            if phase == 'active':
                self.target_frames = self.initial_target

    def put(self, frame):
        if len(frame) != 320:
            raise ValueError('playout requires a complete 20 ms PCM16/8kHz frame')
        now = self.clock()
        with self.lock:
            if self.phase == 'ended':
                raise ValueError('PCM received after RX ended')
            phase = self.phases[self.phase]
            if phase['last_arrival_at'] is not None:
                gap = max(0., now-phase['last_arrival_at'])
                phase['arrival_gap_max_ms'] = max(phase['arrival_gap_max_ms'], gap*1000)
                if self.adaptive and self.phase == 'active' and self.awaiting_growth:
                    target = min(self.max_target_frames, max(self.target_frames+1, math.ceil(gap/.02)))
                    if target > self.target_frames:
                        self.target_frames = target
                        self._count('target_increases')
                    self.awaiting_growth = False
            else:
                phase['first_arrival_at'] = now
            phase['last_arrival_at'] = now
            if self.last_arrival is not None:
                self.arrival_gap_max_ms = max(self.arrival_gap_max_ms, (now-self.last_arrival)*1000)
            else:
                self.first_arrival = now
            self.last_arrival = now
            if len(self.frames) == self.capacity:
                self.frames.popleft()
                self._count('old_frames_dropped')
            self.frames.append((frame, now))
            self._count('frames_received')
            self.high_water = max(self.high_water, len(self.frames))
            phase['queue_high_water_frames'] = max(phase['queue_high_water_frames'], len(self.frames))

    def take(self, *, drain=False):
        with self.lock:
            now = self.clock()
            if self.phase == 'ended':
                self._count('ended_silence_frames')
                self._count('silence_frames')
                return bytes(320), 'ended'
            while self.frames and now-self.frames[0][1] > self.max_frame_age:
                self.frames.popleft()
                self._count('stale_frames_dropped')
            if not self.primed:
                if len(self.frames) >= self.target_frames or (drain and self.frames):
                    self.primed = self.started = True
                    self._count('playout_starts')
                    if self.first_playout is None:
                        self.first_playout = now
                    if self.phases[self.phase]['first_playout_at'] is None:
                        self.phases[self.phase]['first_playout_at'] = now
                else:
                    kind = 'rebuffer' if self.started else 'priming'
                    self._count(kind+'_silence_frames')
                    self._count('silence_frames')
                    return bytes(320), kind
            if not self.frames:
                self.primed = False
                self.awaiting_growth = True
                self._count('underflow_events')
                self._count('underflow_silence_frames')
                self._count('silence_frames')
                return bytes(320), 'underflow'
            self._count('frames_played')
            return self.frames.popleft()[0], 'audio'

    def qsize(self):
        with self.lock:
            return len(self.frames)

    def snapshot(self):
        with self.lock:
            return dict(capacity_frames=self.capacity, target_frames=self.target_frames,
                        queued_frames=len(self.frames), queue_high_water_frames=self.high_water,
                        primed=self.primed, counters=dict(self.counters),
                        arrival_gap_max_ms=self.arrival_gap_max_ms,
                        first_arrival_at=self.first_arrival, last_arrival_at=self.last_arrival,
                        first_playout_at=self.first_playout, phase=self.phase,
                        adaptive=self.adaptive, max_target_frames=self.max_target_frames,
                        max_frame_age_ms=self.max_frame_age*1000,
                        phases={name: {**values, 'counters': dict(values['counters'])}
                                for name,values in self.phases.items()})


class PcmPlayoutClock:
    """Pace AudioSocket output without sending missed periods in a burst."""
    def __init__(self, now, period=.02):
        self.period = period
        self.due = now + 2*period
        self.late_max_ms = 0.
        self.reanchors = self.missed_periods = 0
        self.phases = {name: dict(late_max_ms=0., reanchors=0, missed_periods=0)
                       for name in ('startup', 'active', 'ended')}

    def delay(self, now):
        return max(0., self.due-now)

    def sent(self, now, phase='startup'):
        late = max(0., now-self.due)
        self.late_max_ms = max(self.late_max_ms, late*1000)
        current = self.phases[phase]
        current['late_max_ms'] = max(current['late_max_ms'], late*1000)
        if late > .22:
            raise RuntimeError('SIP speaker scheduling stalled')
        if late >= self.period:
            self.reanchors += 1
            self.missed_periods += int(late/self.period)
            current['reanchors'] += 1
            current['missed_periods'] += int(late/self.period)
            self.due = now+self.period
        else:
            self.due += self.period

    def snapshot(self):
        return dict(late_max_ms=self.late_max_ms, reanchors=self.reanchors,
                    missed_periods=self.missed_periods,
                    phases={name: dict(values) for name,values in self.phases.items()})


class MicrophoneBuffer:
    def __init__(self, sock):
        self.sock = sock
        self.audio = queue.Queue(5)
        self.closed = threading.Event()
        self.counters = Counter()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        pending = bytearray()
        try:
            while not self.closed.is_set():
                try:
                    data = self.sock.recv(8192)
                except socket.timeout:
                    continue
                if not data:
                    break
                self.counters['bytes_received'] += len(data)
                pending.extend(data)
                while len(pending) >= 320:
                    frame = bytes(pending[:320])
                    del pending[:320]
                    try:
                        self.audio.put_nowait(frame)
                    except queue.Full:
                        try:
                            self.audio.get_nowait()
                        except queue.Empty:
                            pass
                        self.audio.put_nowait(frame)
                        self.counters['old_frames_dropped'] += 1
        except OSError:
            pass
        finally:
            self.counters['trailing_bytes'] = len(pending)
            self.closed.set()

    def pop(self):
        try:
            frame = self.audio.get_nowait()
            self.counters['frames_played'] += 1
            return frame
        except queue.Empty:
            self.counters['silence_frames'] += 1
            return bytes(320)
