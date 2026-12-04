# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""A short thread switch interval while a USB reader thread is running.

The TP 2.0 receive loop busy-waits (``tp20_transport._precise_wait``), which holds
Python's global interpreter lock; a thread that has just finished a USB read then
waits up to the switch interval (5 ms by default) for it, once per 64-byte packet.
On the bench that made an SM2 poll that takes 9 ms on an idle process take 300 ms
with a spinning main thread, and the late ACKs that followed had the ECU drop the
channel. A 0.5 ms interval brings it to 17 ms.

:func:`acquire` / :func:`release` are reference counted, so the interval is put back
when the last reader thread stops.
"""
import sys
import threading

INTERVAL_S = 0.0005

_lock = threading.Lock()
_users = 0
_saved = None


def acquire():
    global _users, _saved
    with _lock:
        if _users == 0:
            _saved = sys.getswitchinterval()
            if _saved > INTERVAL_S:
                sys.setswitchinterval(INTERVAL_S)
        _users += 1


def release():
    global _users, _saved
    with _lock:
        if _users <= 0:
            return
        _users -= 1
        if _users == 0 and _saved is not None:
            sys.setswitchinterval(_saved)
            _saved = None
