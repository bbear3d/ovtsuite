# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Erase and program the memories of an EDC16U31 through a BDM-100.

Three memories, each written the way the vendor tool does it:

* the external flash (M58BW016DB, 2 MB at 0x800000): 8 blocks of 8 KB then 31
  of 64 KB. Intel-style commands (erase 20/D0, program 40, status 70) written
  as plain words; the data goes out 128 bytes per interface load
  (:func:`bdm100.words_program`).
* the internal flash (512 KB, eight 64 KB blocks) through its control
  registers: one erase pulse per block, then every word of the non-blank 64-byte
  rows latched and given its own programming pulse.
* the serial EEPROM (4 KB, 32-byte pages) bit-banged on the QSPI port pins.

Every writer is two steps, so that what a write will do is known before it
starts: ``*_plan`` finds what differs (the CPU checksums each block, see
:mod:`bdm100_sum`; the EEPROM, which has no such way, is read) and ``*_apply``
erases and programs only those, checking each one by its checksum again. The
``*_write`` functions run both. ``events`` is a callback ``events(kind,
**info)`` for progress: ``test`` (one block checked), ``plan`` (what will be
written: ``work``), ``write`` / ``done`` (a block started / finished), ``retry``.
``stop`` is a callable that is asked between blocks; true raises
:class:`BdmStopped`.
"""
import time
from typing import Callable, Dict, List, Optional, Tuple

from . import bdm100 as B
from .bdm100 import (BdmError, BdmStopped, CTL_DATA, CTL_INSN, OP_LHZ_R1_0_R2, OP_MFSPR_R1_DPDR, OP_MFSPR_R2_DPDR,
                     OP_MFSPR_R3_DPDR, OP_MFSPR_R4_DPDR, OP_MFSPR_R5_DPDR, OP_MFSPR_R6_DPDR,
                     OP_MFSPR_R7_DPDR, OP_MTSPR_DPDR_R1, OP_NOP, OP_STB_R3_0_R2, OP_STH_R3_0_R2,
                     OP_STH_R4_0_R2, OP_STH_R5_0_R2, OP_STH_R6_0_R2, OP_STH_R7_0_R2)

from .bdm100 import sum_words
from .bdm100_sum import range_sum

Events = Optional[Callable[..., None]]
Stop = Optional[Callable[[], bool]]


def _emit(events: Events, kind: str, **info):
    if events:
        events(kind, **info)


def _check_stop(stop: Stop):
    if stop is not None and stop():
        raise BdmStopped("stopped")


_BLANK_SUMS: Dict[int, Tuple[int, int]] = {}


def blank_sum(size: int) -> Tuple[int, int]:
    """The checksum of ``size`` bytes of erased flash."""
    if size not in _BLANK_SUMS:
        _BLANK_SUMS[size] = sum_words(bytes([0xFF]) * size)
    return _BLANK_SUMS[size]


def _w32(addr: int, value: int):
    return [(CTL_INSN, OP_MFSPR_R2_DPDR), (CTL_DATA, addr),
            (CTL_INSN, OP_MFSPR_R3_DPDR), (CTL_DATA, value), (CTL_INSN, B.OP_STW_R3_0_R2)]


def write8(bdm, addr: int, value: int):
    bdm.packets([(CTL_INSN, OP_MFSPR_R2_DPDR), (CTL_DATA, addr),
                 (CTL_INSN, OP_MFSPR_R3_DPDR), (CTL_DATA, value), (CTL_INSN, OP_STB_R3_0_R2)])


# ============================================================ external flash

EXT_BASE = 0x00800000
EXT_SIZE = 0x00200000
FLASH_ARRAY = 0xFFFFFFFF                    # read-array command word


class FlashCmds:
    """The command words of the flash, as they must be written on the CPU's data
    bus. On the U31 the chip is wired straight; on the U34 the data lines go
    through a fixed permutation, so every command bit lands elsewhere (the data
    itself needs no change: what is written is what is read back)."""

    def __init__(self, erase, confirm, status, program, ready):
        self.erase, self.confirm, self.status, self.program, self.ready = erase, confirm, status, program, ready


NORMAL = FlashCmds(0x20, 0xD0, 0x70, 0x40, 0x80)
SCRAMBLED = FlashCmds(0x08, 0x004000A0, 0xA8, 0x80, 0x00400000)
FLASH_ERASE, FLASH_CONFIRM, FLASH_PROGRAM, FLASH_STATUS = NORMAL.erase, NORMAL.confirm, NORMAL.program, NORMAL.status


def cmds_for(target) -> FlashCmds:
    """The command words for a :class:`bdm100.Target`."""
    return SCRAMBLED if target.scrambled else NORMAL


def ext_blocks() -> List[Tuple[int, int]]:
    """(offset, size) of the 39 blocks: eight 8 KB parameter blocks, then 64 KB ones."""
    return [(i * 0x2000, 0x2000) for i in range(8)] + [(0x10000 * (1 + i), 0x10000) for i in range(31)]


def ext_erase(bdm, addr: int, tries: int = 20, wait: Callable[[float], None] = time.sleep,
              cmds: FlashCmds = NORMAL):
    """Erase the block at ``addr``: setup, confirm, then poll the status (the ready
    bit), one second apart, at most ``tries`` times."""
    bdm.write32(addr, cmds.erase)
    bdm.write32(addr, cmds.confirm)
    for _ in range(tries):
        wait(1.0)
        bdm.write32(addr, cmds.status)
        status = bdm.read32(addr)
        if status & cmds.ready:
            return
    raise BdmError("erase of the block at %08x did not finish" % addr)


def ext_program(bdm, addr: int, data: bytes, cmds: FlashCmds = NORMAL):
    """Program ``data`` (a multiple of 128 bytes) from ``addr``. Every word is
    written as the program command then the word. The first 128 bytes go out
    as plain writes, the rest 32 words per interface load; the command always
    goes to an address inside the block."""
    if len(data) % 128 or not data:
        raise ValueError("data must be a multiple of 128 bytes")
    pk = []
    for k in range(0, 128, 4):
        pk += _w32(addr + k, cmds.program)
        pk += _w32(addr + k, int.from_bytes(data[k:k + 4], "big"))
    bdm.packets(pk)
    if len(data) > 128:
        bdm.packets([(CTL_INSN, OP_MFSPR_R2_DPDR), (CTL_DATA, addr + 124),
                     (CTL_INSN, OP_MFSPR_R1_DPDR), (CTL_DATA, cmds.program)])
        for off in range(128, len(data), 128):
            bdm.load(B.words_program(data[off:off + 128]))
            bdm.run()


def ext_sum(bdm, base: int, off: int, size: int, events: Events = None) -> Tuple[int, int]:
    """The checksum of the external flash's bytes ``off`` .. ``off + size``."""
    bdm.write32(base, FLASH_ARRAY)
    return range_sum(bdm, base + off, size, lambda: bdm.read_flash(base + off, size, base), events)


def ext_plan(bdm, image: bytes, base: int = EXT_BASE, events: Events = None, protect_below: int = 0,
             force: bool = False, span=None, stop: Stop = None) -> Dict[str, object]:
    """Which blocks of the external flash differ from ``image`` (2 MB). ``span`` =
    (start, end) offsets, or a list of them, limits the check to the blocks inside. Blocks below
    ``protect_below`` that differ are listed in ``skipped`` and left alone. With
    ``force`` every block is to be rewritten and nothing is checked."""
    if len(image) != EXT_SIZE:
        raise ValueError("the external flash image is %d bytes" % EXT_SIZE)
    if span is not None and span and isinstance(span[0], int):
        span = [tuple(span)]                    # one (start, end) pair
    blocks = [(n, off, size) for n, (off, size) in enumerate(ext_blocks())
              if span is None or any(a <= off and off + size <= b for a, b in span)]
    todo, skipped, sums = [], [], {}
    for k, (n, off, size) in enumerate(blocks):
        _check_stop(stop)
        _emit(events, "test", part="ext", index=k, count=len(blocks), offset=off, size=size)
        if not force:
            sums[off] = ext_sum(bdm, base, off, size, events)
            if sums[off] == sum_words(image[off:off + size]):
                continue
        if off < protect_below:
            skipped.append(off)
        else:
            todo.append((n, off, size))
    _emit(events, "plan", part="ext", work=[(off, size) for _n, off, size in todo])
    return {"blocks": todo, "skipped": skipped, "sums": sums}


def ext_apply(bdm, image: bytes, plan: Dict[str, object], base: int = EXT_BASE, events: Events = None,
              tries: int = 3, erase_wait: Callable[[float], None] = time.sleep, cmds: FlashCmds = NORMAL,
              force: bool = False, stop: Stop = None) -> Dict[str, List[int]]:
    """Erase and program the blocks of ``plan`` (:func:`ext_plan`), each checked by
    its checksum afterwards. Raises when a block still differs after ``tries``."""
    changed = []
    done_to = 0                                 # blocks below this were covered by a larger erase
    todo = plan["blocks"]
    for k, (n, off, size) in enumerate(todo):
        if off < done_to:
            continue
        _check_stop(stop)
        want = image[off:off + size]
        want_sum = sum_words(want)
        cur = plan["sums"].get(off)             # None: not looked at (a forced write)
        _emit(events, "write", part="ext", index=k, count=len(todo), offset=off, size=size)
        for attempt in range(tries):
            try:
                if force or cur is None or cur != blank_sum(size):
                    before = None
                    if size == 0x2000 and n < 7:        # an 8 KB parameter block: is its neighbour really separate?
                        before = ext_sum(bdm, base, off + size, size, events)
                    ext_erase(bdm, base + off, wait=erase_wait, cmds=cmds)
                    if before is not None and before != blank_sum(size):
                        after = ext_sum(bdm, base, off + size, size, events)
                        if after != before:
                            # The erase took more than 8 KB: the boot area is one 64 KB
                            # block here. Everything in it is blank now, so program all of
                            # it from the image and carry on after it.
                            _emit(events, "geometry", part="ext", offset=off)
                            ext_program(bdm, base, image[:0x10000], cmds)
                            if ext_sum(bdm, base, 0, 0x10000, events) != sum_words(image[:0x10000]):
                                raise BdmError("the boot area did not verify after a whole-block rewrite")
                            done_to = 0x10000
                            cur = want_sum
                            break
                if want != bytes([0xFF]) * size:
                    ext_program(bdm, base + off, want, cmds)
                cur = ext_sum(bdm, base, off, size, events)
            except BdmError as ex:
                if isinstance(ex, BdmStopped):
                    raise
                bdm.recover()                       # a reply was lost: start the block over
                cur = None
            if cur == want_sum:
                break
            _emit(events, "retry", part="ext", index=k, offset=off)
        else:
            raise BdmError("external flash block at %06x still differs after %d tries" % (off, tries))
        changed.append(off)
        _emit(events, "done", part="ext", offset=off, size=size)
    return {"changed": changed, "skipped": list(plan["skipped"])}


def ext_write(bdm, image: bytes, base: int = EXT_BASE, events: Events = None, tries: int = 3,
              erase_wait: Callable[[float], None] = time.sleep,
              cmds: FlashCmds = NORMAL, protect_below: int = 0,
              force: bool = False, span=None,
              stop: Stop = None) -> Dict[str, List[int]]:
    """Make the external flash equal ``image`` (2 MB). Returns the offsets of the
    blocks it rewrote (``changed``) and of those below ``protect_below`` that differ
    but were left alone (``skipped``). Raises when a block still differs after
    ``tries``. With ``force`` every block is erased and programmed, whether or not
    it differs."""
    plan = ext_plan(bdm, image, base, events, protect_below, force, span, stop)
    return ext_apply(bdm, image, plan, base, events, tries, erase_wait, cmds, force, stop)


# ============================================================ internal flash

UC3F_MCR, UC3F_CTL = 0x002FC800, 0x002FC808
UC3F_MCR_OPEN = 0x41FF0000                  # array read mode, write protect cleared on every block
UC3F_MCR_SHADOW = 0x49FF0000                # the same with the shadow-row select bit (0x08000000) on
#: The configuration (shadow) row: 512 bytes that sit in block 0 -- the array
#: reads and programs as that row while the select bit is on, and a block 0 erase
#: erases it with the block. An image keeps it right behind the 512 KB of flash
#: (``.dim`` chunk 1, ``.mpc``): 0x200 bytes of it, the rest of the 4 KB a read
#: returns is padding.
CONFIG_SIZE = 0x200
UC3F_BLOCKS, UC3F_BLOCK_SIZE, UC3F_ROW = 8, 0x10000, 64
UC3F_HVS = 0x80000000                       # high voltage still applied
UC3F_HV_TIMEOUT = 30.0                      # an erase pulse is long; the chip ends it itself


def uc3f_ctl(mask: int, eras: int = 0, sel: int = 0, ehv: int = 0) -> int:
    """Value for the control register: the block select mask in bits 8-15, then the
    erase (4), program/erase select (2) and high-voltage enable (1) bits."""
    return (mask << 8) | (4 if eras else 0) | (2 if sel else 0) | (1 if ehv else 0)


def _ctl_read(bdm, tries: int = 5) -> int:
    """The control register. The first read after the store that selects the block
    is not answered, so it is asked for again."""
    for n in range(tries):
        try:
            return bdm.read32(UC3F_CTL)
        except BdmError:
            if n == tries - 1:
                raise
    raise BdmError("unreachable")


def _uc3f_wait_hv(bdm, timeout: float = UC3F_HV_TIMEOUT):
    end = time.time() + timeout
    while _ctl_read(bdm) & UC3F_HVS:
        if time.time() > end:
            raise BdmError("internal flash: high voltage did not drop")


def uc3f_erase(bdm, blk: int):
    """Erase internal block ``blk`` (0-7) with one high-voltage pulse: unprotect,
    select the block for erase, an interlock byte write into it, high voltage on
    until the chip drops it."""
    if not 0 <= blk < UC3F_BLOCKS:
        raise ValueError("internal flash block 0-7")
    mask = 1 << (7 - blk)
    bdm.write32(UC3F_CTL, 0)
    bdm.write32(UC3F_MCR, UC3F_MCR_OPEN)
    try:
        bdm.write32(UC3F_CTL, uc3f_ctl(mask, 1, 1, 0))
        write8(bdm, blk * UC3F_BLOCK_SIZE, 0)             # the write that selects the array block
        bdm.write32(UC3F_CTL, uc3f_ctl(mask, 1, 1, 1))     # high voltage on
        _uc3f_wait_hv(bdm)
    finally:
        bdm.write32(UC3F_CTL, uc3f_ctl(mask, 1, 1, 0))
        bdm.write32(UC3F_CTL, uc3f_ctl(mask, 1, 0, 0))
        bdm.write32(UC3F_CTL, 0)


def _program_rows(bdm, mask: int, base: int, data: bytes, mcr: int, skip_blank: bool):
    """Program ``data`` (a whole number of 64-byte rows) from address ``base`` of
    the block selected by ``mask``: each row is one interface load that, per
    word, selects programming, latches the word and gives it a high-voltage
    pulse. A blank row has nothing to program."""
    bdm.write32(UC3F_CTL, 0)
    bdm.write32(UC3F_MCR, mcr)
    try:
        bdm.packets([(CTL_INSN, OP_MFSPR_R5_DPDR), (CTL_DATA, UC3F_CTL),
                     (CTL_INSN, OP_MFSPR_R1_DPDR), (CTL_DATA, uc3f_ctl(mask, 0, 1, 0)),
                     (CTL_INSN, OP_MFSPR_R4_DPDR), (CTL_DATA, uc3f_ctl(mask, 0, 1, 1))])
        blank = bytes([0xFF]) * UC3F_ROW
        for row in range(len(data) // UC3F_ROW):
            chunk = data[row * UC3F_ROW:(row + 1) * UC3F_ROW]
            if skip_blank and chunk == blank:
                continue
            bdm.packets([(CTL_INSN, OP_MFSPR_R2_DPDR), (CTL_DATA, (base + row * UC3F_ROW - 4) & B.M32)])
            bdm.load(B.row_program(chunk))
            bdm.run()
    finally:
        bdm.write32(UC3F_CTL, uc3f_ctl(mask, 0, 1, 0))
        bdm.write32(UC3F_CTL, 0)
        if mcr != UC3F_MCR_OPEN:
            bdm.write32(UC3F_MCR, UC3F_MCR_OPEN)           # always leave the shadow row deselected


def uc3f_program(bdm, blk: int, data: bytes):
    """Program internal block ``blk`` with ``data`` (64 KB); blank rows are skipped."""
    if not 0 <= blk < UC3F_BLOCKS:
        raise ValueError("internal flash block 0-7")
    if len(data) != UC3F_BLOCK_SIZE:
        raise ValueError("an internal flash block is 64 KB")
    _program_rows(bdm, 1 << (7 - blk), blk * UC3F_BLOCK_SIZE, data, UC3F_MCR_OPEN, True)


def config_program(bdm, config: bytes):
    """Program the configuration row (512 bytes): the shadow select on, block 0, the
    row's own addresses from 0, every 64-byte row sent whether blank or not (a
    blank row only costs a pulse that changes nothing). Bits can only go from 1
    to 0 -- see :func:`config_write` for what a change that needs 0 to 1 takes."""
    if len(config) != CONFIG_SIZE:
        raise ValueError("the configuration row is %d bytes" % CONFIG_SIZE)
    _program_rows(bdm, 1 << 7, 0, config, UC3F_MCR_SHADOW, False)


def config_image(config: bytes) -> bytes:
    """The 512 bytes that matter of ``config`` -- 512 bytes, or the 4 KB (or
    anything longer) of an image's tail, of which only the first 512 are the row;
    a shorter one is padded with blanks."""
    c = bytes(config[:CONFIG_SIZE])
    return c + bytes([0xFF]) * (CONFIG_SIZE - len(c))


def read_config(bdm) -> bytes:
    """The configuration row as the chip holds it (512 bytes)."""
    bdm.enable_internal_flash()
    return bdm.read_config_block()[:CONFIG_SIZE]


def config_needs_erase(current: bytes, wanted: bytes) -> bool:
    """True when ``wanted`` has a 1 where ``current`` has a 0: programming only
    clears bits, so that takes an erase -- of block 0, which takes the row with it."""
    return any(w & ~c & 0xFF for c, w in zip(config_image(current), config_image(wanted)))


def config_write(bdm, config: bytes, events: Events = None, tries: int = 3,
                 force: bool = False) -> Dict[str, object]:
    """Make the configuration row equal ``config`` by programming alone (bits that
    go from 1 to 0). A row that would need a bit back at 1 cannot be written
    here: the erase that does it is block 0's, so that goes through
    :func:`internal_write` with ``config=``. ``force`` runs the programming
    sequence even when the row already matches."""
    want = config_image(config)
    bdm.enable_internal_flash()
    saved = bdm.read32(UC3F_MCR)
    try:
        cur = read_config(bdm)
        if cur == want and not force:
            return {"changed": False}
        if config_needs_erase(cur, want):
            raise BdmError("the configuration row has bits at 0 that must become 1: only an erase of "
                           "block 0 (which also rewrites block 0) can do that")
        _emit(events, "write", part="cfg", count=1)
        for attempt in range(tries):
            try:
                config_program(bdm, want)
                bdm.write32(UC3F_MCR, UC3F_MCR_OPEN)
                got = read_config(bdm)
            except BdmError:
                bdm.recover()
                got = None
            if got == want:
                return {"changed": True}
            _emit(events, "retry", part="cfg")
        raise BdmError("the configuration row still differs after %d tries" % tries)
    finally:
        bdm.write32(UC3F_MCR, saved)


def _read_internal(bdm, off: int, size: int) -> bytes:
    return b"".join(bdm.read_block(off + o, top=off + o + 4096 >= UC3F_BLOCKS * UC3F_BLOCK_SIZE)
                     for o in range(0, size, 4096))


def _int_sum(bdm, blk: int, saved: int, events: Events = None) -> Tuple[int, int]:
    """The checksum of internal block ``blk`` as the array reads (the control register
    put back to its ``saved`` value first)."""
    bdm.write32(UC3F_MCR, saved)
    off = blk * UC3F_BLOCK_SIZE
    return range_sum(bdm, off, UC3F_BLOCK_SIZE, lambda: _read_internal(bdm, off, UC3F_BLOCK_SIZE), events)


def internal_plan(bdm, image: bytes, events: Events = None, force: bool = False,
                  config: Optional[bytes] = None, stop: Stop = None) -> Dict[str, object]:
    """Which blocks of the internal flash (512 KB) differ from ``image``, and what the
    configuration row is and is to be (see :func:`internal_write`). With ``force``
    every block is to be rewritten and nothing is checked."""
    if len(image) != UC3F_BLOCKS * UC3F_BLOCK_SIZE:
        raise ValueError("the internal flash image is 512 KB")
    bdm.enable_internal_flash()
    saved = bdm.read32(UC3F_MCR)
    cfg_cur = read_config(bdm)
    cfg_want = cfg_cur if config is None else config_image(config)
    redo0 = config_needs_erase(cfg_cur, cfg_want)
    todo = []
    for blk in range(UC3F_BLOCKS):
        _check_stop(stop)
        off = blk * UC3F_BLOCK_SIZE
        _emit(events, "test", part="int", index=blk, count=UC3F_BLOCKS, offset=off, size=UC3F_BLOCK_SIZE)
        if (force or (blk == 0 and redo0)
                or _int_sum(bdm, blk, saved, events) != sum_words(image[off:off + UC3F_BLOCK_SIZE])):
            todo.append(blk)
    _emit(events, "plan", part="int", work=[(blk * UC3F_BLOCK_SIZE, UC3F_BLOCK_SIZE) for blk in todo])
    return {"blocks": todo, "saved": saved, "cfg_want": cfg_want, "config_given": config is not None}


def internal_apply(bdm, image: bytes, plan: Dict[str, object], events: Events = None, tries: int = 3,
                   force: bool = False, stop: Stop = None) -> Dict[str, object]:
    """Erase and program the blocks of ``plan`` (:func:`internal_plan`), each checked
    by its checksum afterwards (block 0 also by the row). The control register is put
    back to its previous value afterwards."""
    saved, cfg_want = plan["saved"], plan["cfg_want"]
    blank = bytes([0xFF]) * CONFIG_SIZE
    changed, cfg_done = [], False
    todo = plan["blocks"]
    try:
        for k, blk in enumerate(todo):
            _check_stop(stop)
            off = blk * UC3F_BLOCK_SIZE
            want = image[off:off + UC3F_BLOCK_SIZE]
            want_sum = sum_words(want)
            _emit(events, "write", part="int", index=k, count=len(todo), offset=off, size=UC3F_BLOCK_SIZE)
            for attempt in range(tries):
                try:
                    uc3f_erase(bdm, blk)
                    if blk == 0 and (cfg_want != blank or force):
                        config_program(bdm, cfg_want)    # the erase took the row with it
                    uc3f_program(bdm, blk, want)
                    cur = _int_sum(bdm, blk, saved, events)
                    if blk == 0 and cur == want_sum and read_config(bdm) != cfg_want:
                        cur = None                      # the row did not take: start block 0 over
                except BdmError as ex:
                    if isinstance(ex, BdmStopped):
                        raise
                    bdm.recover()                       # a reply was lost: start the block over
                    cur = None
                if cur == want_sum:
                    break
                _emit(events, "retry", part="int", index=k, offset=off)
            else:
                raise BdmError("internal flash block %d still differs after %d tries" % (blk, tries))
            changed.append(off)
            cfg_done = cfg_done or blk == 0
            _emit(events, "done", part="int", offset=off, size=UC3F_BLOCK_SIZE)
        if not cfg_done and plan["config_given"] and read_config(bdm) != cfg_want:
            config_write(bdm, cfg_want, events, tries)   # only bits to clear: no erase needed
            cfg_done = True
    finally:
        bdm.write32(UC3F_MCR, saved)
    return {"changed": changed, "config": cfg_done}


def internal_write(bdm, image: bytes, events: Events = None, tries: int = 3,
                   force: bool = False, config: Optional[bytes] = None,
                   stop: Stop = None) -> Dict[str, object]:
    """Make the internal flash (512 KB) equal ``image``. The control register is
    put back to its previous value afterwards. With ``force`` every block is
    erased and programmed, whether or not it differs.

    The configuration row (see :data:`CONFIG_SIZE`) goes with block 0: an erase of
    that block erases the row, and the chip's own row is not the image's to lose.
    ``config`` is the row to end up with; ``None`` keeps what the ECU has, which
    is read before block 0 is erased and programmed back after. A ``config`` that
    needs a bit back at 1 makes block 0 be rewritten whether or not its data
    differs. The row is checked after it is written."""
    plan = internal_plan(bdm, image, events, force, config, stop)
    return internal_apply(bdm, image, plan, events, tries, force, stop)


def config_differs(bdm, config: bytes) -> bool:
    """True when the configuration row is not ``config`` (512 bytes, or an image's tail)."""
    return read_config(bdm) != config_image(config)


# ============================================================ serial EEPROM

EE_PORT, EE_DIR = 0x00305014, 0x00305016
EE_SIZE, EE_PAGE = 4096, 32
EE_WREN, EE_WRITE, EE_RDSR = 0x06, 0x02, 0x05


class Eeprom:
    """The 25xx-style EEPROM on the QSPI port pins: MISO on bit 0, MOSI bit 1, clock
    bit 2, chip select bit 3 (low selects). r4..r7 hold the port values that
    are used over and over so every clock edge costs one packet."""

    def __init__(self, bdm):
        self.bdm = bdm

    def setup(self):
        pk = [(CTL_INSN, OP_MFSPR_R2_DPDR), (CTL_DATA, EE_DIR),          # 16-bit register: outputs on
              (CTL_INSN, OP_MFSPR_R3_DPDR), (CTL_DATA, 0x0E), (CTL_INSN, OP_STH_R3_0_R2)]
        pk += [(CTL_INSN, OP_MFSPR_R2_DPDR), (CTL_DATA, EE_PORT)]
        for op, v in ((OP_MFSPR_R4_DPDR, 0x04), (OP_MFSPR_R5_DPDR, 0x02), (OP_MFSPR_R6_DPDR, 0x06),
                      (OP_MFSPR_R7_DPDR, 0x0E)):
            pk += [(CTL_INSN, op), (CTL_DATA, v)]
        self.bdm.packets(pk)

    def _transaction(self, tx: bytes, rx_bits: int = 0) -> int:
        """Clock ``tx`` out, then ``rx_bits`` bits in (MSB first); -> the bits read."""
        pk = []
        for v in (0x0E, 0x06, 0x00):                          # idle, select, clock low
            pk += [(CTL_INSN, OP_MFSPR_R3_DPDR), (CTL_DATA, v), (CTL_INSN, OP_STH_R3_0_R2)]
        for byte in tx:
            for bit in range(7, -1, -1):
                one = (byte >> bit) & 1
                pk += [(CTL_INSN, OP_STH_R5_0_R2 if one else OP_STH_R3_0_R2),
                       (CTL_INSN, OP_STH_R6_0_R2 if one else OP_STH_R4_0_R2)]
        reads = []
        if rx_bits:
            pk.append((CTL_INSN, OP_STH_R3_0_R2))             # clock low
            for _ in range(rx_bits):
                pk += [(CTL_INSN, OP_LHZ_R1_0_R2), (CTL_INSN, OP_MTSPR_DPDR_R1)]
                reads.append(len(pk))                         # the next packet's reply carries the value
                pk += [(CTL_INSN, OP_STH_R4_0_R2), (CTL_INSN, OP_STH_R3_0_R2)]
        pk.append((CTL_INSN, OP_STH_R7_0_R2))                 # deselect
        r = self.bdm.packets(pk)
        value = 0
        for i in reads:
            st, v = r[i]
            if st != 0:
                raise BdmError("EEPROM: no data on a status read")
            value = (value << 1) | (v & 1)
        return value

    def status(self) -> int:
        return self._transaction(bytes([EE_RDSR]), 8)

    def write_page(self, addr: int, data: bytes, wait: Callable[[float], None] = time.sleep):
        if len(data) != EE_PAGE or addr % EE_PAGE:
            raise ValueError("a page is 32 bytes at a 32-byte boundary")
        self._transaction(bytes([EE_WREN]))
        self._transaction(bytes([EE_WRITE, addr >> 8, addr & 0xFF]) + data)
        for _ in range(100):
            if not self.status() & 1:                         # write in progress clears
                return
            wait(0.005)
        raise BdmError("EEPROM page at %04x: write did not finish" % addr)


def eeprom_plan(bdm, image: bytes, force: bool = False, events: Events = None,
                stop: Stop = None) -> Dict[str, object]:
    """Which 32-byte pages of the EEPROM (4 KB) differ from ``image`` -- it is read
    (the EEPROM has no way to be checksummed on the CPU) -- or all of them with ``force``."""
    if len(image) != EE_SIZE:
        raise ValueError("the EEPROM image is %d bytes" % EE_SIZE)
    _check_stop(stop)
    _emit(events, "test", part="eeprom", index=0, count=1)
    cur = None if force else bdm.read_eeprom(EE_SIZE)       # a forced write rewrites every page
    pages = [a for a in range(0, EE_SIZE, EE_PAGE) if force or cur[a:a + EE_PAGE] != image[a:a + EE_PAGE]]
    _emit(events, "plan", part="eeprom", work=[(a, EE_PAGE) for a in pages])
    return {"pages": pages}


def eeprom_apply(bdm, image: bytes, plan: Dict[str, object], events: Events = None, tries: int = 3,
                 wait: Callable[[float], None] = time.sleep, stop: Stop = None) -> Dict[str, List[int]]:
    """Write the pages of ``plan`` (:func:`eeprom_plan`), then read the EEPROM back and
    write again any page that still differs, up to ``tries`` rounds."""
    ee = Eeprom(bdm)
    changed = []
    pages = list(plan["pages"])
    for attempt in range(tries):
        if not pages:
            return {"changed": changed}
        _emit(events, "write", part="eeprom", count=len(pages))
        ee.setup()
        for n, a in enumerate(pages):
            _check_stop(stop)
            last = None
            for page_try in range(tries):
                try:
                    ee.write_page(a, image[a:a + EE_PAGE], wait=wait)
                    break
                except BdmError as e:
                    if isinstance(e, BdmStopped):
                        raise
                    last = e
                    bdm.recover()                       # a reply was lost: write the page again
                    ee.setup()
                    _emit(events, "retry", part="eeprom", offset=a, error=str(e))
            else:
                raise BdmError("EEPROM page at %04x could not be written (%s)" % (a, last))
            _emit(events, "page", part="eeprom", index=n, count=len(pages), offset=a)
            _emit(events, "done", part="eeprom", offset=a, size=EE_PAGE)
            if a not in changed:
                changed.append(a)
        cur = bdm.read_eeprom(EE_SIZE)
        pages = [a for a in range(0, EE_SIZE, EE_PAGE) if cur[a:a + EE_PAGE] != image[a:a + EE_PAGE]]
        if pages:
            _emit(events, "retry", part="eeprom")
    if pages:
        raise BdmError("EEPROM still differs after %d tries" % tries)
    return {"changed": changed}


def eeprom_write(bdm, image: bytes, events: Events = None, tries: int = 3,
                 wait: Callable[[float], None] = time.sleep, force: bool = False,
                 stop: Stop = None) -> Dict[str, List[int]]:
    """Make the EEPROM equal ``image`` (4 KB), writing only the pages that differ
    (every page the first time round with ``force``)."""
    plan = eeprom_plan(bdm, image, force, events, stop)
    return eeprom_apply(bdm, image, plan, events, tries, wait, stop)
