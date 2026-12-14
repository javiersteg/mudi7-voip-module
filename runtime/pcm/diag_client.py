"""Router-side Qualcomm libdiag callback client; no firmware/NV writes."""

import ctypes
import fcntl
import queue
import struct


CALLBACK = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(ctypes.c_ubyte),
                           ctypes.c_int, ctypes.c_void_p)


class DiagClient:
    def __init__(self, capacity=4096):
        self.queue = queue.Queue(capacity)
        self.dropped = 0
        self.callbacks = 0
        self.bytes_received = 0
        from target import DIAG_LIBRARY
        self.library = ctypes.CDLL(str(DIAG_LIBRARY))
        self.library.Diag_LSM_Init.argtypes = [ctypes.c_void_p]
        self.library.Diag_LSM_Init.restype = ctypes.c_int
        self.library.Diag_LSM_DeInit.argtypes = []
        self.library.Diag_LSM_DeInit.restype = ctypes.c_int
        self.library.diag_register_callback.argtypes = [CALLBACK, ctypes.c_void_p]
        self.library.diag_register_callback.restype = None
        self.library.diag_switch_logging.argtypes = [ctypes.c_int, ctypes.c_void_p]
        self.library.diag_switch_logging.restype = ctypes.c_int
        self.library.diag_callback_send_data.argtypes = [ctypes.c_int, ctypes.c_void_p,
                                                       ctypes.c_int]
        self.library.diag_callback_send_data.restype = ctypes.c_int
        self._callback = CALLBACK(self._receive)
        self.initialized = False
        self.configured = False
        self.lock = None

    def _receive(self, pointer, length, context):
        if length <= 0 or length > (1 << 20):
            return 0
        data = ctypes.string_at(pointer, length)
        self.callbacks += 1
        self.bytes_received += length
        try:
            self.queue.put_nowait(data)
        except queue.Full:
            self.dropped += 1
        return 0

    def open(self):
        if self.initialized or self.lock is not None:
            raise RuntimeError("DIAG client is already open")
        self.lock = open("/tmp/mudi7-voip/diag.lock", "a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lock.close()
            self.lock = None
            raise RuntimeError("another gateway process owns DIAG")
        try:
            try:
                ctypes.c_int.in_dll(self.library, "diag_disable_console").value = 1
            except ValueError:
                pass
            if not self.library.Diag_LSM_Init(None):
                raise RuntimeError("Diag_LSM_Init failed")
            self.initialized = True
            self.library.diag_register_callback(self._callback, None)
            result = self.library.diag_switch_logging(6, None)  # CALLBACK_MODE
            mode = ctypes.c_int.in_dll(self.library, "logging_mode").value
            if mode != 6:
                raise RuntimeError(f"callback mode failed: return={result}, mode={mode}")
        except BaseException as error:
            # A failed __enter__ does not invoke __exit__. Undo initialized state
            # here, including errors caused by an incompatible libdiag ABI.
            try:
                self.close()
            except BaseException as cleanup_error:
                if hasattr(error, "add_note"):
                    error.add_note(f"DIAG cleanup also failed: {cleanup_error}")
            raise
        return self

    def send(self, packet):
        data = ctypes.create_string_buffer(packet)
        result = self.library.diag_callback_send_data(0, data, len(packet))
        if result < 0:
            raise RuntimeError(f"DIAG send failed: {result}")
        return result

    def configure_voice(self):
        # Extended message SET_ALL_RT_MASK=5, mask=0. Avoid the F3/QSR flood.
        self.send(struct.pack("<BBHI", 0x7D, 5, 0, 0))
        self.send(b"\x60\x00")  # Disable unrelated static event reports.
        self.configured = True

    def close(self):
        try:
            if self.initialized:
                try:
                    if self.configured:
                        self.send(struct.pack("<II", 0x73, 0))
                        self.send(struct.pack("<BBHI", 0x7D, 5, 0, 0))
                finally:
                    try:
                        self.library.diag_switch_logging(1, None)  # USB_MODE, normal default.
                    finally:
                        self.library.Diag_LSM_DeInit()
        finally:
            self.initialized = False
            self.configured = False
            lock, self.lock = self.lock, None
            if lock:
                lock.close()

    def stats(self):
        return {"callbacks": self.callbacks, "bytes_received": self.bytes_received,
                "dropped_callback_chunks": self.dropped}

    def __enter__(self):
        return self.open()

    def __exit__(self, *ignored):
        self.close()
