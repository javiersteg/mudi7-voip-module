#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Loopback AudioSocket service for managed cellular media and a local echo test."""
import argparse
from collections import Counter
from pathlib import Path
import queue
import signal
import socket
import struct
import threading
import time
import uuid

from call_control_client import control
from owned_voice_media import serve

STOP = threading.Event()
CELLULAR_OWNER = threading.Lock()
ECHO_SESSION = uuid.UUID('00000000-0000-4000-8000-000000000601')


class EmptyGreeting(EOFError):
    """A TCP reachability probe closed without sending any AudioSocket data."""


class Connection:
    def __init__(self, sock):
        self.sock = sock
        sock.settimeout(0.2)
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.stop = threading.Event()
        self.audio = queue.Queue(128)
        self.counters = Counter()
        self.writer = threading.Lock()
        self.closed = False
        self.forward_microphone = False

    def exact(self, count, deadline=None, *, first_header=False):
        result = bytearray()
        while len(result) < count:
            if STOP.is_set() or self.stop.is_set():
                raise EOFError("connection stopped")
            if deadline and time.monotonic() > deadline:
                raise TimeoutError("AudioSocket greeting timeout")
            try:
                part = self.sock.recv(count - len(result))
            except socket.timeout:
                continue
            if not part:
                if first_header and not result:
                    raise EmptyGreeting()
                if deadline is not None:
                    raise EOFError("truncated AudioSocket greeting")
                raise EOFError("AudioSocket disconnected")
            result.extend(part)
        return bytes(result)

    def receive(self, *, greeting=False):
        deadline = time.monotonic() + 5 if greeting else None
        kind, length = struct.unpack("!BH", self.exact(3, deadline, first_header=greeting))
        if length > 8192:
            raise ValueError("AudioSocket frame too large")
        return kind, self.exact(length, deadline)

    def greet(self):
        kind, data = self.receive(greeting=True)
        if kind != 1 or len(data) != 16:
            raise ValueError("AudioSocket UUID required")
        identity = uuid.UUID(bytes=data)
        self.identity = identity
        self.extension = 601 if identity == ECHO_SESSION else None
        self.reader = threading.Thread(target=self.read_audio, daemon=True)
        self.reader.start()

    def read_audio(self):
        try:
            while not self.stop.is_set():
                kind, data = self.receive()
                if kind == 0:
                    self.counters['peer_hangup'] += 1
                    break
                if kind == 0x10:
                    if len(data) % 2:
                        raise ValueError("odd PCM byte count")
                    self.counters["sip_microphone_bytes"] += len(data)
                    self.counters['sip_pcm_messages'] += 1
                    self.counters['sip_pcm_length_'+str(len(data))] += 1
                    if self.extension == 601 or self.forward_microphone:
                        try:
                            self.audio.put_nowait(data)
                        except queue.Full:
                            self.counters["echo_queue_drops"] += 1
                elif kind == 3:
                    self.counters["dtmf_received"] += 1
                else:
                    raise ValueError(f"unsupported AudioSocket message: {kind}")
        except (EOFError, OSError):
            if self.alive():
                self.counters['peer_disconnected'] += 1
        except Exception as error:
            print(f"AudioSocket input error: {error}", flush=True)
        finally:
            self.stop.set()

    def send(self, pcm):
        with self.writer:
            self.sock.sendall(struct.pack("!BH", 0x10, len(pcm)) + pcm)
        self.counters["sip_speaker_bytes"] += len(pcm)

    def send_dtmf(self, digit):
        with self.writer:
            self.sock.sendall(struct.pack("!BH", 3, 1) + digit.encode("ascii"))

    def alive(self):
        return not STOP.is_set() and not self.stop.is_set()

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.stop.set()
        # Reserve 100 ms for syscall/scheduling overhead within a one-second close.
        deadline = time.monotonic() + 0.9
        if hasattr(self, "reader"):
            self.reader.join(timeout=min(0.25, max(0, deadline - time.monotonic())))
        try:
            remaining = max(0, deadline - time.monotonic())
            if self.writer.acquire(timeout=remaining):
                try:
                    remaining = deadline - time.monotonic()
                    if remaining > 0:
                        self.sock.settimeout(min(0.2, remaining))
                        # AudioSocket type 0 explicitly requests normal hangup.
                        self.sock.sendall(b"\x00\x00\x00")
                        self.counters["audiosocket_hangup_sent"] += 1
                except OSError:
                    pass
                finally:
                    self.writer.release()
            try:
                self.sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            # Closing a TCP socket with unread microphone data sends RST.
            # Let Asterisk consume hangup and close, draining its pending PCM.
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.sock.settimeout(min(0.05, remaining))
                try:
                    data = self.sock.recv(8192)
                except socket.timeout:
                    continue
                if not data:
                    break
                self.counters["audiosocket_drain_bytes"] += len(data)
        except OSError:
            pass
        finally:
            self.sock.close()


def serve_client(sock, args):
    connection = Connection(sock)
    claimed = False
    try:
        connection.greet()
        if connection.extension == 601:
            while connection.alive():
                try:
                    connection.send(connection.audio.get(timeout=0.2))
                except queue.Empty:
                    pass
        else:
            managed = control("claim", connection.identity, args.control_socket)
            claimed = True
            if managed.get('rx_only') is not False:
                raise RuntimeError('the controller did not authorize full cellular media')
            if not CELLULAR_OWNER.acquire(blocking=False):
                raise RuntimeError('another cellular media session owns the gateway')
            try:
                serve(connection, args, managed)
            finally:
                CELLULAR_OWNER.release()
    except EmptyGreeting:
        # Both readiness checks only connect and close. A partial UUID or
        # even a single byte of a truncated header still goes to the log.
        pass
    except (EOFError, OSError) as error:
        print(f"PCM connection ended: {error}", flush=True)
    except Exception as error:
        print(f"PCM session failed: {error}", flush=True)
    finally:
        connection.close()
        if claimed:
            try:
                control("release", connection.identity, args.control_socket)
            except Exception as error:
                print(f"Call controller release failed: {error}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path("/tmp/mudi7-voip/sessions"))
    parser.add_argument("--control-socket", default="/tmp/mudi7-voip/call.sock")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: STOP.set())
    signal.signal(signal.SIGINT, lambda *_: STOP.set())
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 9092))
        listener.listen(4)
        listener.settimeout(0.2)
        workers = []
        print("AudioSocket PCM ready on 127.0.0.1:9092", flush=True)
        while not STOP.is_set():
            try:
                sock, address = listener.accept()
            except socket.timeout:
                continue
            workers = [worker for worker in workers if worker.is_alive()]
            if len(workers) >= 4:
                sock.close()
                continue
            worker = threading.Thread(target=serve_client, args=(sock, args), daemon=True)
            workers.append(worker)
            worker.start()
        for worker in workers:
            # Cellular workers finish bounded AT cleanup before the process exits.
            worker.join()


if __name__ == "__main__":
    main()
