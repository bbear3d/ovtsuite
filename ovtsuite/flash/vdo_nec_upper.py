# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Reads the upper 64 KB (0x10000-0x1FFFF) of a 128 KB VDO Mk4 FIS display
controller's (NEC) mask ROM.

The NEC's own memory commands (0xA6 read / 0xA7 write, see
:mod:`ovtsuite.flash.vdo_cluster`) take a 16-bit address, so the upper bank
needs a different approach:

1. a small stub is written into the NEC's executable RAM (PRAM,
   0xEE00-0xFCFF);
2. the display frame task's own saved return address is overwritten so the
   stub runs the next time that task unwinds;
3. the stub copies one chunk of the upper bank into a RAM buffer, which is
   then read back with the ordinary 0xA6 command.

This uses only the NEC's documented memory service, so no special hardware
or firmware patch is needed -- but it is inherently invasive (it redirects
one return address while a chunk is read, and restores it afterwards) and is
for a **bench cluster only**.

The working addresses, the stub's own instruction bytes and the saved-return
signature below are kw1281test's own (``NecUpperBankDumper.cs``; MIT,
Copyright (c) 2021 Greg Menounos and the kw1281test contributors), carried
over here unchanged. Only the one firmware build that signature matches is
recognised -- on the bench this project has access to, a VWK503MH did *not*
carry it, so this is firmware-specific rather than guaranteed across a whole
cluster lineage. Any firmware whose stack does not carry the signature is
reported cleanly, and nothing is written.

Completion of each chunk is confirmed by a counter the stub increments, not
by a fixed delay, and every chunk is read back twice (the two passes must
agree) before it is accepted -- kw1281test found one byte wrong on a single
pass. The saved return address is restored on the way out, successful or
not, so a finished or aborted run never leaves the display task redirected;
if the restore itself cannot be confirmed, the cluster may need a power
cycle to recover (the log says so).
"""
from __future__ import annotations

import time
from typing import Callable, Optional

from .transport import KLineError, KLineTimeout, LinkStopped
from .vdo_cluster import ClusterError, VdoCluster

#: where the frame task's saved return address is searched for
STACK_START = 0xEE00
STACK_LENGTH = 0xB8
#: the stub's working RAM (all inside PRAM, so the stub itself can run there)
PARAM_ADDRESS = 0xF700     # 16-bit upper-bank offset, written before each run
COUNTER_ADDRESS = 0xF70B   # stub run counter -- changes once the copy is done
STUB_ADDRESS = 0xF710      # the stub itself (up to 45 bytes)
BUFFER_ADDRESS = 0xF740    # the copied chunk
CHUNK_LENGTH = 0xC0
SETTLE_S = 0.15            # the NEC's own settle time after a write
POLL_S = 0.04              # stub-counter poll interval
TIMEOUT_S = 1.5            # one frame-task period plus slack
MAX_READ_COUNT = 0x10      # NEC_CHUNK, kept local so this module reads clearly
MAX_WRITE_COUNT = 2        # the NEC only protects a write this short with DI
READ_ATTEMPTS = 5

#: The display-task call chain leaves the task's own saved return address
#: (0x3B00 on VWK501-lineage FIS firmware) directly below its caller's own
#: return (0x417C) on the NEC's stack. A CALL instruction pushes PC7-0,
#: PC15-8, then a byte whose low nibble is PC19-16 -- these are the six
#: bytes that leaves there.
FRAME_SIGNATURE = bytes([0x00, 0x3B, 0x00, 0x7C, 0x41, 0x00])


def _build_stub(resume: int, length: int) -> bytes:
    """The NEC 78K opcodes that copy ``length`` bytes from the upper-bank
    offset at :data:`PARAM_ADDRESS` into :data:`BUFFER_ADDRESS`, bump the
    counter at :data:`COUNTER_ADDRESS`, then jump back to ``resume`` (the
    saved return address this run is standing in for). kw1281test's
    ``BuildStub``, unchanged."""
    return bytes([
        0x09, 0x8F,                                             # PUSH WHL
        0x09, 0x8D,                                             # PUSH TDE
        0x3E, 0xE8, PARAM_ADDRESS & 0xFF, PARAM_ADDRESS >> 8,    # MOVW HL,!PARAM_ADDRESS
        0x65, BUFFER_ADDRESS & 0xFF, BUFFER_ADDRESS >> 8,        # MOVW DE,#buffer
        0x07, 0x67, 0x01,                                        # MOV W,#1
        0x07, 0x65, 0x00,                                        # MOV T,#0
        0x3A, 0xF2, length & 0xFF,                               # MOV 0xFDF2,#length
        0x4A,                                                    # DI
        0x5D,                                                    # loop: MOV A,[WHL]
        0x54,                                                    #       MOV [TDE],A
        0x47,                                                    #       INCW HL
        0x46,                                                    #       INCW DE
        0x3B, 0xF2, 0xF9,                                        #       DBNZ 0xFDF2,loop
        0x4B,                                                    # EI
        0x09, 0x9D,                                              # POP TDE
        0x09, 0x9F,                                              # POP WHL
        0x3E, 0x10, COUNTER_ADDRESS & 0xFF, COUNTER_ADDRESS >> 8,  # MOV A,!COUNTER_ADDRESS
        0xC1,                                                    # INC A
        0x3E, 0x11, COUNTER_ADDRESS & 0xFF, COUNTER_ADDRESS >> 8,  # MOV !COUNTER_ADDRESS,A
        0x2C, resume & 0xFF, resume >> 8,                        # BR !resume
    ])


class NecUpperBankDumper:
    """One upper-bank read session. Drive from one worker thread, like
    :class:`ovtsuite.flash.vdo_cluster.VdoCluster` itself -- construct it on
    an already-connected, already-unlocked cluster."""

    def __init__(self, cluster: VdoCluster):
        self._c = cluster
        self._slot: Optional[int] = None
        self._resume: Optional[int] = None

    def log(self, msg: str) -> None:
        self._c.log(msg)

    def dump(self, start_offset: int = 0, length: int = 0x10000,
             on_percent: Optional[Callable[[int], None]] = None) -> bytes:
        """Read ``length`` bytes of the upper bank from ``start_offset``
        (an offset into the upper 64 KB -- the actual NEC-ROM address is
        this plus 0x10000). Raises :class:`ClusterError`, with nothing
        written, if the saved-return signature is not found on this
        firmware's stack."""
        if not (0 <= start_offset and 0 <= length and
               start_offset + length <= 0x10000):
            raise ValueError("start_offset/length must stay within 0x0000-0xFFFF")
        if not self._find_frame_slot():
            raise ClusterError(
                "Could not find the display task's saved return address on "
                "the NEC's stack. This only recognises the VWK501-lineage "
                "FIS firmware (as kw1281test does); nothing was written.")
        self.log("Frame-task return slot 0x%04X, resume address 0x%04X."
                 % (self._slot, self._resume))
        self._prime()
        if not self._write_verified(COUNTER_ADDRESS, bytes([0x00])):
            raise ClusterError("Could not initialise the stub run counter.")
        try:
            return self._dump_chunks(start_offset, length, on_percent)
        finally:
            self._restore_slot()

    # ------------------------------------------------------------ discovery
    def _find_frame_slot(self) -> bool:
        stack = self._read_memory(STACK_START, STACK_LENGTH)
        n = len(FRAME_SIGNATURE)
        for i in range(len(stack) - n + 1):
            if stack[i:i + n] != FRAME_SIGNATURE:
                continue
            self._slot = STACK_START + i
            self._resume = (stack[i] | (stack[i + 1] << 8)
                           | ((stack[i + 2] & 0x0F) << 16))
            return True
        return False

    # ------------------------------------------------------------ chunk run
    def _dump_chunks(self, start_offset: int, length: int, on_percent) -> bytes:
        out = bytearray()
        counter = 0
        built_length = -1
        for offset in range(start_offset, start_offset + length, CHUNK_LENGTH):
            self._c._check_stop()
            count = min(CHUNK_LENGTH, start_offset + length - offset)
            if count != built_length:
                stub = _build_stub(self._resume, count)
                if not self._write_verified(STUB_ADDRESS, stub):
                    raise ClusterError("Aborting: the stub did not verify.")
                built_length = count
            if not self._write_parameter(offset):
                raise ClusterError(
                    "Aborting at 0x1%04X: the parameter did not verify. "
                    "%d byte(s) read so far." % (offset, len(out)))
            expected = (counter + 1) & 0xFF
            if not self._run_stub(expected):
                raise ClusterError(
                    "Aborting at 0x1%04X: the stub did not run. %d byte(s) "
                    "read so far." % (offset, len(out)))
            counter = expected
            data = self._read_buffer_verified(count)
            if len(data) != count:
                raise ClusterError(
                    "Aborting at 0x1%04X: read back %d of %d bytes. %d "
                    "byte(s) read so far." % (offset, len(data), count, len(out)))
            out += data
            if on_percent:
                on_percent((offset + count - start_offset) * 100 // length)
        return bytes(out)

    def _run_stub(self, expected_counter: int) -> bool:
        for attempt in range(2):
            self._prime()
            self._write_slot()
            ok, last = self._wait_for_counter(expected_counter)
            if ok:
                return True
            self.log("Stub run not confirmed (counter 0x%02X, expected "
                     "0x%02X); re-finding the slot (attempt %d/2)..."
                     % (last, expected_counter, attempt + 1))
            if not self._find_frame_slot():
                return False
        return False

    def _wait_for_counter(self, expected_counter: int):
        """The 0xA7 acknowledgement is sent before the frame task unwinds,
        so the counter the stub increments is the real completion signal;
        this is polled instead of waiting a fixed time."""
        last = 0xFF
        deadline = time.monotonic() + TIMEOUT_S
        while time.monotonic() < deadline:
            self._c._check_stop()
            time.sleep(POLL_S)
            counter = self._read_memory(COUNTER_ADDRESS, 1)
            if len(counter) != 1:
                continue
            last = counter[0]
            if last == expected_counter:
                return True, last
        return False, last

    def _write_slot(self) -> None:
        self._c.write_nec_memory(
            self._slot, bytes([STUB_ADDRESS & 0xFF, STUB_ADDRESS >> 8]))
        time.sleep(SETTLE_S)

    def _restore_slot(self) -> None:
        """Undoes a pending hijack. The slot belongs to the frame task only
        while its own call chain is still on the stack, so the full six-byte
        context must still read [stub][0x00][caller 0x417C]; if the task has
        already re-pushed 0x3B00 (or another frame owns the slot), the bytes
        are left alone."""
        hijacked = (bytes([STUB_ADDRESS & 0xFF, STUB_ADDRESS >> 8])
                   + FRAME_SIGNATURE[2:])
        resume_bytes = bytes([self._resume & 0xFF, self._resume >> 8])
        try:
            current = self._read_memory(self._slot, len(hijacked))
            if current != hijacked:
                return
            self._prime()
            self._c.write_nec_memory(self._slot, resume_bytes)
            time.sleep(SETTLE_S)
            readback = self._read_memory(self._slot, len(resume_bytes))
            if readback == resume_bytes:
                self.log("Return address at 0x%04X restored to 0x%04X."
                         % (self._slot, self._resume))
            else:
                self.log("Warning: return address at 0x%04X reads %s "
                         "after the restore attempt."
                         % (self._slot, readback.hex(" ")))
        except (KLineError, KLineTimeout, ClusterError) as ex:
            self.log("Warning: could not restore the return address at "
                     "0x%04X (%s). Power-cycle the cluster if the display "
                     "does not recover." % (self._slot, ex))

    # ------------------------------------------------------------ writes
    def _prime(self) -> None:
        """A store to the NEC's internal ROM is ignored, but leaves the
        register the following write uses for its interrupt-protected
        block-copy path set up correctly."""
        self._c.write_nec_memory(0x0002, bytes([0x55]))
        time.sleep(SETTLE_S)

    def _write_verified(self, address: int, data: bytes) -> bool:
        """Writes ``data`` :data:`MAX_WRITE_COUNT` bytes at a time (the
        NEC's write is only DI-protected for a write that short) and reads
        it back; the whole write is tried once more on a mismatch."""
        for attempt in range(2):
            for off in range(0, len(data), MAX_WRITE_COUNT):
                count = min(MAX_WRITE_COUNT, len(data) - off)
                self._c.write_nec_memory(address + off, data[off:off + count])
                time.sleep(SETTLE_S)
            readback = self._read_memory(address, len(data))
            if readback == data:
                return True
            self.log("Verify failed at 0x%04X (attempt %d/2)." % (address, attempt + 1))
        return False

    def _write_parameter(self, offset: int) -> bool:
        """The upper-bank chunk offset: written whole (2 bytes, inside the
        custom write's own 13-byte limit) and read back; tried up to 3 times."""
        data = bytes([offset & 0xFF, offset >> 8])
        for attempt in range(3):
            self._c.write_nec_memory(PARAM_ADDRESS, data)
            time.sleep(SETTLE_S)
            readback = self._read_memory(PARAM_ADDRESS, 2)
            if readback == data:
                return True
            self.log("Parameter 0x%04X did not verify (attempt %d/3)."
                     % (offset, attempt + 1))
        return False

    # ------------------------------------------------------------ reads
    def _read_buffer_verified(self, length: int) -> bytes:
        """Reads the copied chunk twice and returns it only if both passes
        agree -- one bad byte in a single pass is what first showed this
        technique needs the check."""
        for attempt in range(3):
            first = self._read_memory(BUFFER_ADDRESS, length)
            second = self._read_memory(BUFFER_ADDRESS, length)
            if first == second:
                return first
            self.log("Buffer read at 0x%04X differed between two passes "
                     "(attempt %d/3); re-reading." % (BUFFER_ADDRESS, attempt + 1))
        return b""

    def _read_memory(self, start: int, length: int) -> bytes:
        out = bytearray()
        for off in range(0, length, MAX_READ_COUNT):
            count = min(MAX_READ_COUNT, length - off)
            out += self._read_chunk_with_retry(start + off, count)
        return bytes(out)

    def _read_chunk_with_retry(self, address: int, count: int) -> bytes:
        for attempt in range(1, READ_ATTEMPTS + 1):
            try:
                return self._c.read_nec_memory(address, count)
            except LinkStopped:
                raise
            except (KLineError, KLineTimeout, ClusterError) as ex:
                if attempt >= READ_ATTEMPTS:
                    self.log(
                        "All read attempts at 0x%04X failed. If this "
                        "persists, power-cycle the cluster: a redirected "
                        "NEC write may have left the display firmware "
                        "hung." % address)
                    raise
                self.log("Read at 0x%04X failed (%s); retrying (%d/%d)..."
                         % (address, ex, attempt, READ_ATTEMPTS - 1))
                time.sleep(0.4)
        raise ClusterError("unreachable")        # pragma: no cover
