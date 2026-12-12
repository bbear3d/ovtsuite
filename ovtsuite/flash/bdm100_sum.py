# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Checksums of the ECU's memory, computed by the ECU's own CPU.

Reading a memory through the debug port moves every byte over the interface (a
2 MB flash takes minutes). The CPU can read it at full speed instead: a ten
instruction routine is loaded into the CPU's internal RAM, the debug-enable
register is set so that an exception returns to debug mode, and ``rfi`` leaves
debug mode into the routine. It sums the words and rotate-xors them, ends in a
``trap``, and the CPU is back under the debug port's control with the two results
in r5 and r6. Verified on both ECUs against a normal read: 2 MB takes about a
second and a half.

:func:`range_sum` is what the writers use. When the routine cannot be run (the
CPU does not come back, the RAM does not hold the code) it restarts the session,
turns the feature off for it, and reads and sums the range the normal way, so a
write still goes ahead, only slower.
"""
import time
from typing import Callable, Optional, Tuple

from . import bdm100 as B
from .bdm100 import (BdmError, CTL_DATA, CTL_INSN, OP_NOP, OP_RFI, SUM_DER, SUM_RAM, SUM_ROUTINE,
                     sum_words)

SPR_SRR0, SPR_SRR1, SPR_ECR, SPR_DER, SPR_DPDR = 26, 27, 148, 149, 630
OP_MFMSR_R1 = 0x7C2000A6
#: seconds a run may take before the CPU is given up on, plus 10 ms per KB
TIMEOUT_BASE = 5.0


def _mfspr(rd: int, spr: int) -> int:
    return 0x7C0002A6 | rd << 21 | (spr & 31) << 16 | (spr >> 5) << 11


def _mtspr(spr: int, rs: int) -> int:
    return 0x7C0003A6 | rs << 21 | (spr & 31) << 16 | (spr >> 5) << 11


def _set_gpr(bdm, n: int, value: int):
    bdm.packets([(CTL_INSN, _mfspr(n, SPR_DPDR)), (CTL_DATA, value)])


def _set_spr(bdm, spr: int, value: int):
    bdm.packets([(CTL_INSN, _mfspr(1, SPR_DPDR)), (CTL_DATA, value), (CTL_INSN, _mtspr(spr, 1))])


def _get_spr(bdm, spr: int) -> int:
    st, v = bdm.packets([(CTL_INSN, _mfspr(1, spr)), (CTL_INSN, B.OP_MTSPR_DPDR_R1), (CTL_INSN, OP_NOP)])[-1]
    if st:
        raise BdmError("special register %d: no data (status %02x)" % (spr, st))
    return v


def _get_gpr(bdm, n: int) -> Tuple[int, int]:
    """(status, value) of register ``n`` through the debug-port data register."""
    return bdm.packets([(CTL_INSN, _mtspr(SPR_DPDR, n)), (CTL_INSN, OP_NOP)])[-1]


class _State:
    def __init__(self):
        self.saved = []                                 # the RAM words the routine replaced
        self.ip = 0                                     # the MSR's exception-prefix bit, kept as it is


def _setup(bdm) -> _State:
    """Load the routine, check it is there, and set the debug-enable register."""
    st = _State()
    st.saved = [bdm.read32(SUM_RAM + 4 * i) for i in range(len(SUM_ROUTINE))]
    for i, w in enumerate(SUM_ROUTINE):
        bdm.write32(SUM_RAM + 4 * i, w)
    if [bdm.read32(SUM_RAM + 4 * i) for i in range(len(SUM_ROUTINE))] != list(SUM_ROUTINE):
        raise BdmError("the internal RAM did not take the checksum routine")
    msr = bdm.packets([(CTL_INSN, OP_MFMSR_R1), (CTL_INSN, B.OP_MTSPR_DPDR_R1), (CTL_INSN, OP_NOP)])[-1][1]
    st.ip = msr & 0x40
    _set_spr(bdm, SPR_DER, SUM_DER)
    if _get_spr(bdm, SPR_DER) != SUM_DER:
        raise BdmError("the debug-enable register did not take its value")

    def restore():
        for i, w in enumerate(st.saved):
            bdm.write32(SUM_RAM + 4 * i, w)
    bdm.cleanups.append(restore)
    return st


def cpu_sum(bdm, addr: int, size: int, timeout: Optional[float] = None) -> Tuple[int, int]:
    """(sum, rotate-xor) of ``size`` bytes (a multiple of 4) at ``addr``, computed
    by the CPU. The memory must be readable the way the CPU sees it (a flash in
    array mode, the internal flash mapped)."""
    if size % 4 or size <= 0:
        raise ValueError("a checksummed range is a whole number of words")
    if bdm.sum_state is None:
        bdm.sum_state = _setup(bdm)
    st = bdm.sum_state
    words = size // 4
    _set_spr(bdm, SPR_SRR1, 0x3002 | st.ip)
    _set_spr(bdm, SPR_SRR0, SUM_RAM)
    _get_spr(bdm, SPR_ECR)                              # reading it clears the old cause
    _set_gpr(bdm, 3, addr)
    _set_gpr(bdm, 4, words)
    t0 = time.time()
    bdm.packets([(CTL_INSN, OP_RFI)])
    end = t0 + (timeout if timeout is not None else TIMEOUT_BASE + size / 100000.0)
    while True:
        # r5 only comes back (status 0) once the CPU is in debug mode again
        status, total = _get_gpr(bdm, 5)
        if status == 0:
            break
        if time.time() > end:
            raise BdmError("the CPU did not come back from the checksum routine")
        time.sleep(0.002)
    status, rot = _get_gpr(bdm, 6)
    if status != 0:
        raise BdmError("the checksum routine's second result was not returned")
    if not _get_spr(bdm, SPR_ECR) & 0x00800000:
        raise BdmError("the checksum routine did not end in its trap")
    return total, rot


def range_sum(bdm, addr: int, size: int, fallback: Callable[[], bytes],
              events: Optional[Callable[..., None]] = None) -> Tuple[int, int]:
    """The checksum of ``size`` bytes at ``addr`` as :func:`bdm100.sum_words` gives
    it over the data. The CPU computes it; ``fallback()`` returns the same bytes
    by a normal read, for when it cannot (and, once that has happened, always:
    the session is restarted and the CPU is not asked again)."""
    if bdm.cpu_sum:
        try:
            return cpu_sum(bdm, addr, size)
        except BdmError as ex:
            bdm.cpu_sum = False
            if events:
                events("sum_unavailable", error=str(ex))
            bdm.restart()
    return sum_words(fallback())
