# SPDX-License-Identifier: MIT
"""Order TX before bounded RX work on the existing 20 ms media timeline."""
import time


def run_tick(transmit, receive, guard_seconds=.002):
    """TX returns (frame_index, next_tick); RX may use the remaining time only.

    Budget checks happen between complete operations, never in the middle of
    an owned DMA transaction. A blocking syscall can still overrun a deadline.
    """
    if not 0 <= guard_seconds < .02:
        raise ValueError('PCM tick guard must be between zero and 20 ms')
    frame, next_tick = transmit()
    receive(deadline=next_tick - guard_seconds)
    return frame, next_tick


def drain_pending(pending, eligible, consume, *, deadline=None, limit=4, clock=time.monotonic):
    """Leave deferred and unrelated completions in place with their ownership.

    consume owns validation and removal of each selected completion. Snapshotting
    the list preserves the existing single-threaded GPR event ownership model.
    """
    if type(limit) is not int or limit < 1:
        raise ValueError('RX service limit must be a positive integer')
    completed = 0
    for message in list(pending):
        if not eligible(message):
            continue
        if completed >= limit or (deadline is not None and clock() >= deadline):
            break
        consume(message)
        completed += 1
    deferred = sum(1 for message in pending if eligible(message))
    return completed, deferred


def service_idle_rx(next_tick, receive, wait_readable, *, guard_seconds=.002,
                    clock=time.monotonic, max_passes=8):
    """Service new RX completions during existing TX slack, with one GPR owner.

    No extra worker, DMA change or catch-up TX is introduced. Stop before the
    unchanged next TX deadline and bound continuous event traffic. The caller
    sleeps any remaining guard interval. An owned syscall may still overrun.
    """
    if not 0 <= guard_seconds < .02 or type(max_passes) is not int or not 1 <= max_passes <= 16:
        raise ValueError('invalid idle RX budget')
    deadline=next_tick-guard_seconds;passes=0
    while passes<max_passes:
        remaining=deadline-clock()
        if remaining<=0 or not wait_readable(remaining):break
        if clock()>=deadline:break
        receive(deadline=deadline);passes+=1
    return passes
