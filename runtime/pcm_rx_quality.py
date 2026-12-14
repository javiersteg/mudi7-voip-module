# SPDX-License-Identifier: MIT
"""Bounded RX elasticity and short loss concealment; no modem or TX operations."""
import ctypes
import threading
import math
from pcm_framing import PcmPlayoutBuffer

from target import native_artifact
_native = None

def native_library():
    global _native
    path=native_artifact('pcm/pcm_rx_native.so')

    if _native is None:
        _native=ctypes.CDLL(str(path))
        _native.mudi_rx_state_size.argtypes=();_native.mudi_rx_state_size.restype=ctypes.c_uint
        _native.mudi_rx_render.argtypes=(ctypes.c_void_p,ctypes.POINTER(ctypes.c_short),ctypes.c_uint,ctypes.c_uint,ctypes.POINTER(ctypes.c_short))
        _native.mudi_rx_render.restype=ctypes.c_int
        _native.mudi_rx_conceal.argtypes=(ctypes.c_void_p,ctypes.POINTER(ctypes.c_short));_native.mudi_rx_conceal.restype=ctypes.c_int
    return _native

class ElasticPcmPlayoutBuffer(PcmPlayoutBuffer):
    """Preserve 20 ms output, adapt ahead of starvation, and expose all repairs.

    A bounded 152..168 input samples make 160 output samples. A continuous
    fractional-delay filter absorbs source clock mismatch without frame splices.
    The old FIFO remains available as a test reference, not a silent fallback.
    """
    def __init__(self,*args,library=None,**kwargs):
        super().__init__(*args,**kwargs)
        self.lock=threading.RLock()
        self.library=library or native_library()
        size=self.library.mudi_rx_state_size()
        if not 640<=size<=4096:raise RuntimeError('RX library state ABI differs')
        self.state=ctypes.create_string_buffer(size)
        self.offset=0;self.level=None
        self.minimum_depth=None;self.maximum_depth=0
        self.repair_run=0;self.output_ticks=0
        self.underflow_context=[]

    def _samples(self):return len(self.frames)*160-self.offset

    def mark(self,phase,stamp):
        with self.lock:
            super().mark(phase,stamp)
            self.offset=0;self.level=None;self.repair_run=0;self.output_ticks=0
            ctypes.memset(self.state,0,len(self.state))

    def put(self,frame):
        with self.lock:
            previous=self.phases[self.phase]['last_arrival_at']
            gap=self.clock()-previous if previous is not None else 0.
            overflow=len(self.frames)==self.capacity
            partial=self.offset if overflow else 0
            super().put(frame)
            if overflow:self.offset=0;self._count('discarded_samples',160-partial)
            self._count('input_samples_received',160)
            # React to the measured gap while voice is still queued, rather
            # than requiring a hard underrun to learn every larger burst.
            if self.adaptive and self.phase=='active' and gap>.04:
                target=min(self.max_target_frames,max(self.target_frames,math.ceil(gap/.02)+3))
                if target>self.target_frames:
                    self.target_frames=target;self._count('target_increases')

    def _consume(self,count):
        data=bytearray();remaining=count
        while remaining:
            frame,stamp=self.frames[0];n=min(160-self.offset,remaining)
            data.extend(frame[self.offset*2:(self.offset+n)*2]);self.offset+=n;remaining-=n
            if self.offset==160:
                self.frames.popleft();self.offset=0;self._count('input_frames_consumed')
        self._count('real_samples_consumed',count)
        return data

    def _fill(self,kind):
        if not self.started:
            self._count(kind+'_silence_frames');self._count('silence_frames')
            return bytes(320),kind
        out=(ctypes.c_short*160)();audible=self.library.mudi_rx_conceal(self.state,out)
        if audible<0:raise RuntimeError('RX concealment rejected state')
        self.repair_run+=1
        if audible:
            self._count('concealed_frames');return bytes(out),'concealment'
        self._count(kind+'_silence_frames');self._count('silence_frames')
        return bytes(320),kind

    def take(self,*,drain=False):
        with self.lock:
            now=self.clock()
            if self.phase=='ended':
                self._count('ended_silence_frames');self._count('silence_frames');return bytes(320),'ended'
            while self.frames and now-self.frames[0][1]>self.max_frame_age:
                self._count('discarded_samples',160-self.offset)
                self.frames.popleft();self.offset=0;self._count('stale_frames_dropped')
            depth=self._samples()
            self.minimum_depth=depth if self.minimum_depth is None else min(self.minimum_depth,depth)
            self.maximum_depth=max(self.maximum_depth,depth)
            if not self.primed:
                if depth>=self.target_frames*160 or (drain and depth>=160):
                    self.primed=self.started=True;self.level=float(depth);self._count('playout_starts')
                    if self.first_playout is None:self.first_playout=now
                    if self.phases[self.phase]['first_playout_at'] is None:self.phases[self.phase]['first_playout_at']=now
                else:return self._fill('rebuffer' if self.started else 'priming')
            if depth<152:
                self.underflow_context.append(dict(phase=self.phase,queued_samples=depth,
                    filtered_samples=self.level,target_frames=self.target_frames,
                    since_last_arrival_ms=None if self.last_arrival is None else max(0.,now-self.last_arrival)*1000))
                self.underflow_context=self.underflow_context[-8:]
                self.primed=False;self.awaiting_growth=True;self._count('underflow_events')
                return self._fill('underflow')
            self.output_ticks+=1
            self.level=depth if self.level is None else .98*self.level+.02*depth
            error=self.level-self.target_frames*160
            adjustment=0
            if self.phase=='active' and self.output_ticks>25:
                if error< -80:adjustment=max(-8,int((error+80)/80))
                elif error>160:adjustment=min(8,int((error-160)/80))
            count=min(depth,160+adjustment)
            if count<152:raise RuntimeError('RX consumption outside bound')
            incoming=self._consume(count);source=(ctypes.c_short*count).from_buffer_copy(incoming);out=(ctypes.c_short*160)()
            if self.library.mudi_rx_render(self.state,source,count,count,out)!=count:raise RuntimeError('RX smoothing rejected frame')
            if count<160:self._count('expanded_samples',160-count)
            elif count>160:self._count('compressed_samples',count-160)
            if count!=160:self._count('elastic_frames')
            if self.repair_run:self._count('recovery_crossfades');self.repair_run=0
            self._count('frames_played');return bytes(out),'audio'

    def snapshot(self):
        with self.lock:
            result=super().snapshot()
            result.update(algorithm='elastic-pcm-v2',backend='native-polyphase-fir-plc',
                queued_samples=self._samples(),queue_delay_ms=self._samples()/8,
                target_delay_ms=self.target_frames*20,filtered_queue_samples=self.level,
                min_queue_samples=self.minimum_depth,max_queue_samples=self.maximum_depth,
                max_concealment_ms=80,max_elastic_adjustment_samples=8,
                filter_delay_ms=1,underflow_context=list(self.underflow_context))
            return result
