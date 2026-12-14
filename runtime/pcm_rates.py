# SPDX-License-Identifier: MIT
"""Small stateful mono PCM16 8/16 kHz converter for the cellular PCM boundary."""
from collections import deque
import math
import struct
import ctypes

from target import native_artifact
_native=None


def native_library():
    global _native
    path=native_artifact('pcm/pcm_rates_native.so', required=False)
    if path is None:return None
    if _native is None:
        _native=ctypes.CDLL(str(path))
        _native.mudi_pcm_convert.argtypes=(ctypes.c_void_p,ctypes.c_uint,
            ctypes.POINTER(ctypes.c_short),ctypes.c_uint,ctypes.POINTER(ctypes.c_short),ctypes.c_uint)
        _native.mudi_pcm_convert.restype=ctypes.c_int
    return _native

# 15-tap windowed-sinc half-band filter at the 16 kHz rate. Persist history
# across frames so neither direction resets its filter at 20 ms boundaries.
_raw=[(.5 if n==0 else math.sin(math.pi*.5*n)/(math.pi*n)) *
      (.54+.46*math.cos(math.pi*n/7)) for n in range(-7,8)]
_sum=sum(_raw)
COEFFICIENTS=tuple(v/_sum for v in _raw)

class PcmRateConverter:
    def __init__(self,source,destination,*,use_native=True):
        if source not in (8000,16000) or destination not in (8000,16000):
            raise ValueError('only mono PCM 8/16 kHz is supported')
        self.source,self.destination=source,destination
        self.library=native_library() if use_native and source!=destination else None
        self.native_state=ctypes.create_string_buffer(128)
        self.backend='native-fir' if self.library else 'python-fir'
        self.history=deque([0.]*15,maxlen=15)
        self.input_history=deque([0.]*8,maxlen=8)
        self.phase=0

    def _filter(self,value,gain=1):
        self.history.appendleft(value)
        v=round(gain*sum(x*c for x,c in zip(self.history,COEFFICIENTS)))
        return max(-32768,min(32767,v))

    def convert(self,data):
        if len(data)%2:raise ValueError('PCM16 has an odd byte length')
        if self.source==self.destination:return data
        if self.library:
            count=len(data)//2
            source=(ctypes.c_short*count).from_buffer_copy(data)
            target=(ctypes.c_short*(count*2))()
            written=self.library.mudi_pcm_convert(self.native_state,self.source,source,count,target,count*2)
            if written<0:raise ValueError('native PCM converter rejected arguments')
            return bytes(target)[:written*2]
        samples=struct.unpack('<%dh'%(len(data)//2),data)
        output=[]
        for sample in samples:
            if self.source==8000:
                # Half-band polyphase: the odd phase has only the centre
                # tap. Do not multiply zero-stuffed samples or zero taps.
                self.input_history.appendleft(sample)
                h=self.input_history
                even=round(2*sum(h[i]*COEFFICIENTS[2*i] for i in range(8)))
                odd=round(2*h[3]*COEFFICIENTS[7])
                output.extend((max(-32768,min(32767,even)),
                               max(-32768,min(32767,odd))))
            else:
                self.history.appendleft(sample)
                self.phase^=1
                if self.phase==0:
                    h=self.history
                    value=round(sum(h[i]*COEFFICIENTS[i] for i in range(0,15,2))+
                                h[7]*COEFFICIENTS[7])
                    output.append(max(-32768,min(32767,value)))
        return struct.pack('<%dh'%len(output),*output)
