# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""One USB enumeration at a time.

The device pickers scan on worker threads, and a dialog can have several
scans running at once. Neither library behind them stands that. Measured on
the bench PC, 2026-11-30: of two overlapping D2XX enumerations one came back
as an **empty list** (and one longer run crashed the process), so a
HEX-USB+CAN was missing from a picker until Refresh, which runs one scan; and
overlapping pyusb enumerations raised access violations inside
``libusb_unref_device``.

Every function that enumerates goes through the one lock here -- D2XX and
libusb together, since one picker's scan uses both. It is re-entrant: some of
them call each other. It covers only enumeration, not the slow J2534 registry
and 32-bit bridge probes, and not an open cable's reads and writes.
"""
import functools
import threading

SCAN_LOCK = threading.RLock()


def one_at_a_time(fn):
    """``fn`` enumerates USB devices: run it holding :data:`SCAN_LOCK`. The
    library objects it makes are released as it returns, still under it."""
    @functools.wraps(fn)
    def locked(*args, **kwargs):
        with SCAN_LOCK:
            return fn(*args, **kwargs)
    return locked
