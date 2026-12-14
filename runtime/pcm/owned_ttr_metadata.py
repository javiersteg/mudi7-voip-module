#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Scalar-only WR metadata for bounded, owned voice timing experiments.

The wire header follows AudioReach metadata_api.h. MD_ID_TTR and its 16-byte
payload are confirmed by original mailbox code dc1a9c6c. Submission alone
does not establish packet delivery or audible cellular TX.
"""
import struct

TTR_ID = 0x0A00103C
TRACKING_EVENT = 0x0300100C
HEADER_FLAGS = 0x14  # buffer associated; track drop or consume; HLOS client
SIZE = 40


def metadata(ttr_us, token):
    if not 0 < ttr_us < 2**64 or not 0 < token < 2**32:
        raise ValueError('nonzero scalar TTR and owned tracking token required')
    # 24-byte external header + 16-byte md_ttr_t. 20ms/P1, no resync.
    return struct.pack('<6IQII', TTR_ID, HEADER_FLAGS, 0, token, 0, 16,
                       ttr_us, 0, 0)


def first_delivery(now_us, native_reference_low, lead_us=60000):
    if lead_us != 60000:
        raise ValueError('only the bounded 60ms delivery lead is audited')
    delta = ((native_reference_low - (now_us & 0xffffffff) + 2**31) % 2**32) - 2**31
    reference = now_us + delta
    age = now_us - reference
    if not 0 <= age <= 60000000:
        raise ValueError('native VFR reference does not agree with the counter epoch')
    delivery = reference + ((now_us + lead_us - reference + 19999)//20000)*20000
    return delivery, reference, age


def next_delivery(first_us, frame, now_us):
    """Keep unsent frames in the future, on the original 20 ms VFR phase.

    Normal scheduling preserves the original timeline. If Linux has used
    almost all its delivery lead, discard unsent timeline positions and
    restore the same audited 60..80 ms lead. Submitted DMA remains owned
    by the DSP until its matching WRITE_DONE, regardless of skipped times.
    """
    if first_us <= 0 or frame < 0 or now_us <= 0:
        raise ValueError('positive timer epoch and nonnegative frame required')
    delivery = first_us + frame*20000
    skipped = 0
    if delivery-now_us < 20000:
        replacement = max(frame, (now_us+60000-first_us+19999)//20000)
        skipped = replacement-frame
        frame = replacement
        delivery = first_us + frame*20000
    return frame, delivery, skipped


def tracking_event(payload, wr, owned_base, submitted, client_port=None):
    if len(payload) != 28:
        raise ValueError('metadata tracking event must be 28 bytes')
    mid, source, consumer, flags, token, high, status = struct.unpack('<7I', payload)
    # On cancellation the installed firmware attributes an undelivered drop
    # to the exact HLOS endpoint. fe33e8c2 captured source=owned WR, own token,
    # flags=1, status=DROP and consumer=this process's 0x7c60... port. Admit
    # that endpoint only for DROP; never accept an arbitrary 0x7c60... range.
    client_drop = status == 1 and client_port is not None and consumer == client_port
    if (mid != TTR_ID or source != wr or flags != 1 or high or
            status not in (0, 1) or token not in submitted or
            (consumer and not owned_base <= consumer <= owned_base+24 and not client_drop)):
        raise ValueError('tracking event differs from this owned metadata experiment')
    return dict(metadata_id=hex(mid), source=hex(source), consumer=hex(consumer),
                token=token, status=status, last_instance=True,
                client_cancel_drop=client_drop)
