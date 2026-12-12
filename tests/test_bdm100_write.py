# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Erase / program for the BDM-100 against a simulated U31: external flash,
internal flash control registers and the SPI EEPROM."""
import os

import pytest

from ovtsuite.flash import bdm100 as B
from ovtsuite.flash import bdm100_write as W


class ChipSim(B.SimLink):
    """SimLink plus models of the three memories and their write protocols."""

    def __init__(self, ext=None, internal=None, eeprom=None, u34=False, big_boot=False, config=None):
        mem = {}
        self.big_boot = big_boot                            # the first 64 KB is one erase block
        self.u34 = u34
        self.ext_base = 0 if u34 else W.EXT_BASE            # the U34's flash is at 0, no internal flash
        self.cmds = W.SCRAMBLED if u34 else W.NORMAL
        self.ext = bytearray(ext) if ext is not None else bytearray(bytes([0xFF]) * W.EXT_SIZE)
        self.int = bytearray(internal) if internal is not None else bytearray(bytes([0xFF]) * 0x80000)
        mem[self.ext_base] = self.ext
        if not u34:
            mem[0] = self.int
        super().__init__(flash=mem, immr=0x35300000 if u34 else 0x36200000,
                         flash_id=0x41030028 if u34 else 0x8835)
        self.eeprom = bytearray(eeprom if eeprom is not None else b"\xff" * 4096)
        self.shadow = bytearray(config if config is not None else bytes([0xFF]) * W.CONFIG_SIZE)   # the 512-byte row
        self.sie = False
        self.shadow_dead = False                            # programming the row does nothing
        self.erase_wipes_shadow = True                      # a block 0 erase erases the row too
        self.shadow_programmed = []                         # (offset, word) pulses into the row
        self.stores = []
        # external flash
        self.ext_state = "array"
        self.ext_erased = []                    # block offsets erased
        self.ext_cmds = []                      # (addr, word) command-cycle stores
        self.ext_never_ready = False
        # internal flash
        self.mcr, self.ctl = 0x41FF00FF, 0x58000000
        self.interlock = False
        self.latch = {}
        self.int_erased, self.pulses_erase, self.pulses_prog = [], 0, 0
        self.fail_first_program = False
        self.fail_erase_once = False
        self.ctl_log = []
        # eeprom
        self.pins = 0x0E
        self.ee_bits, self.ee_rising = [], 0
        self.ee_wel, self.ee_busy = False, 0
        self.ee_writes = []

    # -- stores
    def _store(self, addr, val, size):
        super()._store(addr, val, size)
        self.stores.append((addr, val, size))
        if 0x305000 <= addr < 0x305100:          # the queued serial module: halfword registers
            assert size == 2, "store of %d bytes to %08x" % (size, addr)
            if addr == W.EE_DIR:
                self.ee_dir = val
        if self.ext_base <= addr < self.ext_base + W.EXT_SIZE and size == 4:
            self._ext_store(addr - self.ext_base, val)
        elif addr == W.UC3F_MCR:
            self.mcr = val & 0xFFFF0000 if val & 0x80000000 else val
            self.sie = bool(self.mcr & 0x08000000)
        elif addr == W.UC3F_CTL:
            self._ctl_store(val)
        elif 0 <= addr < 0x80000:
            self._int_store(addr, val, size)
        elif addr == W.EE_PORT and size == 2:
            self._ee_pins(val)

    def _ext_store(self, off, val):
        if self.ext_state == "prog":
            cur = int.from_bytes(self.ext[off:off + 4], "big")
            self.ext[off:off + 4] = (cur & val).to_bytes(4, "big")
            self.ext_state = "status"
            return
        self.ext_cmds.append((off, val))
        c = self.cmds
        if self.ext_state == "erase" and val == c.confirm:
            blocks = [(0, 0x10000)] + W.ext_blocks()[8:] if self.big_boot else W.ext_blocks()
            for boff, size in blocks:
                if boff <= off < boff + size:
                    self.ext[boff:boff + size] = b"\xff" * size
                    self.ext_erased.append(boff)
            self.ext_state = "status"
        elif val == c.erase:
            self.ext_state = "erase"
        elif val == c.program:
            self.ext_state = "prog"
        elif val == c.status:
            self.ext_state = "status"
        elif val & 0xFF == 0xFF:
            self.ext_state = "array"

    def _ctl_store(self, val):
        """The chip: the select bits only take with the write protect cleared on the
        block, the pulse starts when the high-voltage bit goes on."""
        self.ctl_log.append(val)
        mask = (val >> 8) & 0xFF
        open_ = self.mcr in (0x41FF0000, 0x49FF0000)
        flags = val & 7 if open_ else 0
        if flags & 1 and flags & 2 and self.latch is not None:
            blocks = [7 - b for b in range(8) if mask & (1 << b)]
            if flags & 4:                              # erase
                self.pulses_erase += 1
                if self.interlock:
                    skip = self.fail_erase_once
                    self.fail_erase_once = False
                    for blk in blocks:
                        if blk not in self.int_erased:
                            self.int_erased.append(blk)
                        if not skip:
                            self.int[blk * 0x10000:(blk + 1) * 0x10000] = bytes([0xFF]) * 0x10000
                            if blk == 0 and self.erase_wipes_shadow:
                                self.shadow[:] = bytes([0xFF]) * W.CONFIG_SIZE
            else:                                      # program the latched word
                self.pulses_prog += 1
                for a, v in self.latch.items():
                    if self.fail_first_program and self.pulses_prog <= 64:
                        continue                # the first words never take (retry test)
                    if self.sie:                # the array is the configuration row
                        if a < W.CONFIG_SIZE and 0 in blocks and not self.shadow_dead:
                            cur = int.from_bytes(self.shadow[a:a + 4], "big")
                            self.shadow[a:a + 4] = (cur & v).to_bytes(4, "big")
                            self.shadow_programmed.append((a, v))
                        continue
                    cur = int.from_bytes(self.int[a:a + 4], "big")
                    self.int[a:a + 4] = (cur & v).to_bytes(4, "big")
                self.latch = {}
        if not flags & 1:
            self.ctl_selected = flags
        if val & 7 == 0:
            self.interlock = False
        self.ctl = (0x58000000 | (mask << 8) | flags)

    def _int_store(self, addr, val, size):
        sel = self.ctl & 7
        if size == 1 and sel & 6 == 6:
            self.interlock = True                      # the interlock write of an erase
        elif size == 4 and sel & 7 == 2:
            self.latch[addr] = val                     # a word to program

    def _ee_pins(self, v):
        if getattr(self, "ee_dir", 0) & 0x0E != 0x0E:
            self.pins = v                        # the pins are still inputs: nothing reaches the chip
            return
        cs, sck = (v >> 3) & 1, (v >> 2) & 1
        old_cs, old_sck = (self.pins >> 3) & 1, (self.pins >> 2) & 1
        if old_cs and not cs:
            self.ee_bits, self.ee_rising = [], 0
        if not cs and sck and not old_sck:
            self.ee_rising += 1
            self.ee_bits.append((v >> 1) & 1)
        if cs and not old_cs:
            self._ee_done()
        self.pins = v

    def _ee_done(self):
        bits = self.ee_bits
        by = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits) - len(bits) % 8, 8)]
        if not by:
            return
        if by[0] == W.EE_WREN and len(by) == 1:
            self.ee_wel = True
        elif by[0] == W.EE_WRITE and len(by) >= 4 and self.ee_wel:
            addr, data = (by[1] << 8) | by[2], bytes(by[3:])
            page = addr - addr % W.EE_PAGE
            for k, b in enumerate(data):
                self.eeprom[page + (addr + k) % W.EE_PAGE] = b
            self.ee_writes.append((addr, len(data)))
            self.ee_wel = False
            self.ee_busy = 3
        elif by[0] == W.EE_RDSR:
            if self.ee_busy:
                self.ee_busy -= 1

    # -- loads
    def _load(self, addr, size):
        if self.ext_base <= addr < self.ext_base + W.EXT_SIZE and self.ext_state == "status":
            return 0 if self.ext_never_ready else self.cmds.ready
        if addr == W.UC3F_CTL:
            return self.ctl & ~W.UC3F_HVS
        if addr == W.UC3F_MCR:
            return self.mcr
        if addr == W.EE_PORT:
            miso = 1
            if self.ee_bits[:8] == [0, 0, 0, 0, 0, 1, 0, 1] and self.ee_rising >= 8:
                st = (1 if self.ee_busy else 0) | (2 if self.ee_wel else 0)
                miso = (st >> (7 - (self.ee_rising - 8))) & 1 if self.ee_rising < 16 else 0
            return 0x70 | miso
        return super()._load(addr, size)


def _noop(_s):
    pass


def _image(size, seed=1):
    import random
    r = random.Random(seed)
    return bytes(r.randrange(256) for _ in range(size))


# ----------------------------------------------------------- external flash

def test_ext_blocks_cover_2mb():
    b = W.ext_blocks()
    assert len(b) == 39 and b[0] == (0, 0x2000) and b[8] == (0x10000, 0x10000)
    assert sum(s for _, s in b) == W.EXT_SIZE
    assert b[-1][0] + b[-1][1] == W.EXT_SIZE


def test_ext_write_touches_only_the_blocks_that_differ():
    want = bytearray(_image(W.EXT_SIZE))
    cur = bytearray(want)
    cur[0x6000:0x6010] = b"\x00" * 16                    # one 8 KB block
    cur[0x30000 + 5] ^= 0xFF                             # one 64 KB block
    sim = ChipSim(ext=cur)
    bdm = B.Bdm(sim)
    res = W.ext_write(bdm, bytes(want), erase_wait=_noop)
    assert bytes(sim.ext) == bytes(want)
    assert res["changed"] == [0x6000, 0x30000]
    assert sim.ext_erased == [0x6000, 0x30000]
    # command cycles only ever go to addresses inside the block being written
    for off, _word in sim.ext_cmds:
        assert any(b <= off < b + s for b, s in W.ext_blocks())
    assert min(a for a, v, s in sim.stores if s == 4 and a >= 0x700000) >= W.EXT_BASE


def test_ext_data_goes_through_the_loader_program():
    want = _image(W.EXT_SIZE, 2)
    cur = bytearray(want)
    cur[0x20000 + 300] ^= 0x55
    sim = ChipSim(ext=cur)
    W.ext_write(B.Bdm(sim), want, erase_wait=_noop)
    loads = [p for p in sim.programs if p[:128] == B.WORDS_CODE]
    assert len(loads) == 0x10000 // 128 - 1              # first 128 bytes are plain writes
    assert bytes(sim.ext) == want


def test_ext_blank_target_is_programmed_without_erase():
    want = bytearray(b"\xff" * W.EXT_SIZE)
    want[0x10000:0x10100] = _image(256, 3)
    sim = ChipSim()                                      # all 0xFF
    W.ext_write(B.Bdm(sim), bytes(want), erase_wait=_noop)
    assert sim.ext_erased == [] and bytes(sim.ext) == bytes(want)


def test_ext_erase_that_never_finishes_is_an_error():
    sim = ChipSim()
    sim.ext_never_ready = True
    with pytest.raises(B.BdmError):
        W.ext_erase(B.Bdm(sim), W.EXT_BASE + 0x10000, tries=3, wait=_noop)


def test_ext_wrong_size_refused():
    with pytest.raises(ValueError):
        W.ext_write(B.Bdm(ChipSim()), b"\x00" * 100)


# ----------------------------------------------------------- internal flash

def test_uc3f_control_words():
    assert W.uc3f_ctl(0x80, 1, 1, 0) == 0x8006
    assert W.uc3f_ctl(0x80, 1, 1, 1) == 0x8007
    assert W.uc3f_ctl(0x01, 0, 1, 1) == 0x0103
    assert W.uc3f_ctl(0) == 0


def test_the_simulated_chip_ignores_a_pulse_while_protected():
    sim = ChipSim(internal=_image(0x80000, 3))
    bdm = B.Bdm(sim)                                     # MCR at reset: 0x41FF00FF, every block protected
    bdm.write32(W.UC3F_CTL, W.uc3f_ctl(0x80, 1, 1, 0))
    W.write8(bdm, 0x70000, 0)
    bdm.write32(W.UC3F_CTL, W.uc3f_ctl(0x80, 1, 1, 1))
    assert sim.pulses_erase == 0 and sim.int[0x70000:0x70010] == _image(0x80000, 3)[0x70000:0x70010]


def test_internal_write_rewrites_only_changed_blocks():
    want = bytearray(_image(0x80000, 4))
    cur = bytearray(want)
    cur[0x20000 + 77] ^= 0x01                            # block 2
    sim = ChipSim(internal=cur)
    bdm = B.Bdm(sim)
    res = W.internal_write(bdm, bytes(want))
    assert bytes(sim.int) == bytes(want)
    assert res["changed"] == [0x20000]
    assert sim.int_erased == [2]
    assert sim.pulses_erase == 1
    assert sim.pulses_prog == 0x10000 // 4                # one pulse for each word
    assert sim.mcr == 0x41FF00FF                          # put back
    assert sim.immr == 0x800                              # internal flash mapped
    assert sim.ctl & 7 == 0                               # left deselected


def test_internal_blank_rows_are_not_programmed():
    want = bytearray(bytes([0xFF]) * 0x80000)
    want[0x70040:0x70050] = _image(16, 9)                 # one row of block 7 has data
    cur = bytearray(_image(0x80000, 9))                  # everything else differs
    cur[:0x70000] = want[:0x70000]
    sim = ChipSim(internal=cur)
    res = W.internal_write(B.Bdm(sim), bytes(want))
    assert bytes(sim.int) == bytes(want) and res["changed"] == [0x70000]
    assert sim.pulses_prog == 16                           # the one row, sixteen words


def test_internal_write_retries_a_block_that_did_not_take():
    want = bytearray(_image(0x80000, 5))
    cur = bytearray(want)
    cur[0x70000] ^= 0x80
    sim = ChipSim(internal=cur)
    sim.fail_first_program = True
    res = W.internal_write(B.Bdm(sim), bytes(want))
    assert bytes(sim.int) == bytes(want) and res["changed"] == [0x70000]
    assert sim.pulses_erase == 2                         # erased again for the second try


def test_internal_erase_that_does_not_take_is_tried_again():
    want = bytearray(bytes([0xFF]) * 0x80000)
    cur = bytearray(_image(0x80000, 6))
    cur[:0x10000] = want[:0x10000]
    cur[0x20000:] = want[0x20000:]                       # only block 1 holds anything
    sim = ChipSim(internal=cur)
    sim.fail_erase_once = True
    res = W.internal_write(B.Bdm(sim), bytes(want))
    assert bytes(sim.int) == bytes(want) and res["changed"] == [0x10000]
    assert sim.pulses_erase == 2


def test_internal_wrong_size_refused():
    with pytest.raises(ValueError):
        W.internal_write(B.Bdm(ChipSim()), b"\x00" * 10)


# ----------------------------------------------------------- serial EEPROM

def test_eeprom_write_only_differing_pages():
    want = bytearray(_image(4096, 6))
    cur = bytearray(want)
    cur[0x40] ^= 0xFF                                    # page 0x40
    cur[0x3E0:0x400] = b"\x00" * 32                      # page 0x3E0
    sim = ChipSim(eeprom=cur)
    res = W.eeprom_write(B.Bdm(sim), bytes(want), wait=_noop)
    assert bytes(sim.eeprom) == bytes(want)
    assert res["changed"] == [0x40, 0x3E0]
    assert sim.ee_writes == [(0x40, 32), (0x3E0, 32)]


def test_eeprom_status_wip_is_polled_until_clear():
    sim = ChipSim(eeprom=b"\xff" * 4096)
    bdm = B.Bdm(sim)
    ee = W.Eeprom(bdm)
    ee.setup()
    waits = []
    ee.write_page(0x20, bytes(range(32)), wait=waits.append)
    assert sim.eeprom[0x20:0x40] == bytes(range(32))
    assert len(waits) == 3                               # busy for three status reads


def test_eeprom_page_must_be_aligned():
    ee = W.Eeprom(B.Bdm(ChipSim()))
    with pytest.raises(ValueError):
        ee.write_page(0x10, bytes(32))
    with pytest.raises(ValueError):
        ee.write_page(0x20, bytes(31))


# ----------------------------------------------------------- lost replies

class LossyChip(ChipSim):
    """Loses the tail of the replies to one large frame (the way the real link does)."""

    def __init__(self, *a, drop_at=1, **k):
        super().__init__(*a, **k)
        self.big, self.drop_at = 0, drop_at

    def write(self, data):
        super().write(data)
        if data[:1] == b"\xa4" and len(data) >= 6 * 200:
            self.big += 1
            if self.big == self.drop_at:
                self.out = self.out[:-20]


def test_eeprom_page_is_written_again_after_a_lost_reply(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    want = bytearray(_image(4096, 7))
    cur = bytearray(want)
    cur[0x100:0x120] = b"\x00" * 32
    cur[0x200:0x220] = b"\x00" * 32
    sim = LossyChip(eeprom=cur, drop_at=2)
    res = W.eeprom_write(B.Bdm(sim), bytes(want), wait=_noop)
    assert bytes(sim.eeprom) == bytes(want)
    assert res["changed"] == [0x100, 0x200]


def test_ext_block_is_started_over_after_a_lost_reply(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    want = bytearray(_image(W.EXT_SIZE, 8))
    cur = bytearray(want)
    cur[0x40000 + 9] ^= 0x10
    sim = LossyChip(ext=cur, drop_at=1)                   # the first big frame is the block's first 128 bytes
    res = W.ext_write(B.Bdm(sim), bytes(want), erase_wait=_noop)
    assert bytes(sim.ext) == bytes(want) and res["changed"] == [0x40000]
    assert sim.ext_erased.count(0x40000) == 2             # erased and written a second time


# ----------------------------------------------------------- U34 (permuted command bits)

def test_u34_commands_are_the_permuted_words():
    c = W.SCRAMBLED
    assert (c.erase, c.confirm, c.status, c.program, c.ready) == (0x08, 0x004000A0, 0xA8, 0x80, 0x00400000)
    # the permutation: chip bit 4 -> 5, 5 -> 3, 6 -> 7, 7 -> 22 reproduces every word
    perm = {4: 5, 5: 3, 6: 7, 7: 22}
    p = lambda v: sum(1 << perm[b] for b in perm if v >> b & 1)
    assert [p(0x20), p(0xD0), p(0x70), p(0x40), p(0x80)] == [c.erase, c.confirm, c.status, c.program, c.ready]
    assert W.cmds_for(B.TARGETS[0x35300000]) is W.SCRAMBLED and W.cmds_for(B.TARGETS[0x36200000]) is W.NORMAL


def test_u34_ext_write_rewrites_only_the_differing_block():
    want = bytearray(_image(W.EXT_SIZE, 11))
    cur = bytearray(want)
    cur[0x30000 + 0x10:0x30000 + 0x20] = bytes(16)
    sim = ChipSim(ext=cur, u34=True)
    res = W.ext_write(B.Bdm(sim), bytes(want), base=0, erase_wait=_noop, cmds=W.SCRAMBLED)
    assert bytes(sim.ext) == bytes(want) and res["changed"] == [0x30000]
    assert sim.ext_erased == [0x30000]
    assert [v for a, v in sim.ext_cmds if a == 0x30000][:2] == [0x08, 0x004000A0]


def test_u34_flash_ignores_the_unscrambled_commands():
    want = bytearray(_image(W.EXT_SIZE, 12))
    cur = bytearray(want)
    cur[0x50000] ^= 1
    sim = ChipSim(ext=cur, u34=True)
    with pytest.raises(B.BdmError):
        W.ext_write(B.Bdm(sim), bytes(want), base=0, erase_wait=_noop, tries=1, cmds=W.NORMAL)
    assert sim.ext_erased == []


def test_u34_eeprom_write_is_the_same_protocol():
    want = bytearray(_image(4096, 13))
    cur = bytearray(want)
    cur[0x80:0xA0] = bytes(32)
    sim = ChipSim(eeprom=cur, u34=True)
    res = W.eeprom_write(B.Bdm(sim), bytes(want), wait=_noop)
    assert bytes(sim.eeprom) == bytes(want) and res["changed"] == [0x80]


# ----------------------------------------------------------- forced full write

def test_force_erases_and_programs_every_block():
    img = _image(W.EXT_SIZE, 31)
    sim = ChipSim(ext=img, u34=True)                     # already identical
    res = W.ext_write(B.Bdm(sim), img, base=0, erase_wait=_noop, cmds=W.SCRAMBLED, force=True)
    assert sorted(sim.ext_erased) == [off for off, _ in W.ext_blocks()]
    assert res["changed"] == [off for off, _ in W.ext_blocks()]
    assert bytes(sim.ext) == img


def test_force_skips_programming_a_blank_block():
    img = bytearray(_image(W.EXT_SIZE, 32))
    img[0x100000:0x110000] = bytes([0xFF]) * 0x10000
    sim = ChipSim(ext=img, u34=True)
    W.ext_write(B.Bdm(sim), bytes(img), base=0, erase_wait=_noop, cmds=W.SCRAMBLED, force=True)
    assert 0x100000 in sim.ext_erased and bytes(sim.ext) == bytes(img)


def test_a_64k_boot_block_is_noticed_and_rewritten_whole():
    img = _image(W.EXT_SIZE, 33)
    sim = ChipSim(ext=img, u34=True, big_boot=True)
    events = []
    res = W.ext_write(B.Bdm(sim), img, base=0, erase_wait=_noop, cmds=W.SCRAMBLED, force=True,
                      events=lambda kind, **i: events.append(kind))
    assert bytes(sim.ext) == img                         # nothing lost
    assert "geometry" in events
    assert sim.ext_erased.count(0) == 1                  # the 64 KB block erased once, not eight times
    assert res["changed"][0] == 0 and 0x2000 not in res["changed"]


def test_force_writes_every_eeprom_page():
    img = _image(4096, 34)
    sim = ChipSim(eeprom=img, u34=True)
    res = W.eeprom_write(B.Bdm(sim), img, wait=_noop, force=True)
    assert res["changed"] == list(range(0, 4096, 32)) and len(sim.ee_writes) == 128
    assert bytes(sim.eeprom) == img


def test_force_erases_and_programs_every_internal_block():
    img = _image(0x80000, 41)
    sim = ChipSim(internal=img)
    res = W.internal_write(B.Bdm(sim), img, force=True)
    assert res["changed"] == [b * 0x10000 for b in range(8)] and sim.int_erased == list(range(8))
    assert bytes(sim.int) == img


def test_internal_write_reads_the_top_block_whose_register_stops_one_word_short():
    img = _image(0x80000, 51)
    cur = bytearray(img)
    cur[0x7F010] ^= 0xFF

    class Top(ChipSim):
        def _stream(self):
            start = (self.regs[2] + 4) & B.M32
            super()._stream()
            if start + 4096 == 0x80000:
                self.regs[2] = (self.regs[2] - 4) & B.M32

    sim = Top(internal=cur)
    res = W.internal_write(B.Bdm(sim), img, force=True)
    assert bytes(sim.int) == img and res["changed"][-1] == 0x70000


# ----------------------------------------------------------- configuration (shadow) row

def _cfg(seed, clear_only_from=None):
    """512 bytes of row data; with ``clear_only_from`` a row that is that one with
    bits cleared (so reachable from it by programming alone)."""
    import random
    r = random.Random(seed)
    if clear_only_from is None:
        return bytes(r.randrange(256) for _ in range(W.CONFIG_SIZE))
    return bytes(b & r.randrange(256) for b in clear_only_from)


def test_config_helpers():
    assert W.config_image(bytes(0x1000)) == bytes(W.CONFIG_SIZE)             # the 4 KB tail: first 512
    assert W.config_image(b"4") == b"4" + bytes([0xFF]) * (W.CONFIG_SIZE - 2)
    blank = bytes([0xFF]) * W.CONFIG_SIZE
    assert not W.config_needs_erase(blank, _cfg(1))                          # clearing bits is programming
    assert W.config_needs_erase(_cfg(1), blank)                              # setting bits needs an erase
    assert not W.config_needs_erase(_cfg(1), _cfg(1))


def test_config_row_reads_as_512_bytes():
    cfg = _cfg(2)
    sim = ChipSim(config=cfg)
    assert W.read_config(B.Bdm(sim)) == cfg
    assert sim.mcr == 0x41FF0000                       # the row is deselected again


def test_config_write_programs_by_clearing_bits_and_leaves_the_array_alone():
    want = _cfg(3)
    internal = _image(0x80000, 4)
    sim = ChipSim(internal=internal)
    res = W.config_write(B.Bdm(sim), want)
    assert res["changed"] and bytes(sim.shadow) == want
    assert bytes(sim.int) == internal and sim.int_erased == []              # nothing else touched
    assert sorted({a for a, _ in sim.shadow_programmed}) == list(range(0, W.CONFIG_SIZE, 4))
    assert sim.mcr == 0x41FF00FF or sim.mcr == 0x41FF0000                    # selected only while programming
    assert any(v == 0x49FF0000 for a, v, sz in sim.stores if a == W.UC3F_MCR)
    assert not sim.sie
    # every block select the chip saw while the row was programmed is block 0's
    assert {(v >> 8) & 0xFF for v in sim.ctl_log if v & 0xFF} == {0x80}


def test_config_write_does_nothing_when_it_already_matches_but_force_runs_the_sequence():
    cfg = _cfg(5)
    sim = ChipSim(config=cfg)
    assert W.config_write(B.Bdm(sim), cfg) == {"changed": False} and sim.shadow_programmed == []
    res = W.config_write(B.Bdm(sim), cfg, force=True)
    assert res["changed"] and sim.shadow_programmed and bytes(sim.shadow) == cfg


def test_config_write_refuses_a_bit_that_would_have_to_go_back_to_one():
    cur = _cfg(6)
    want = bytes(b | 0x01 for b in cur)                 # sets a bit that is 0 in at least one byte
    assert W.config_needs_erase(cur, want)
    sim = ChipSim(config=cur)
    with pytest.raises(B.BdmError, match="block 0"):
        W.config_write(B.Bdm(sim), want)
    assert bytes(sim.shadow) == cur and sim.shadow_programmed == [] and sim.int_erased == []


def test_config_write_fails_loudly_when_the_row_does_not_take():
    sim = ChipSim()
    sim.shadow_dead = True
    with pytest.raises(B.BdmError, match="still differs"):
        W.config_write(B.Bdm(sim), _cfg(7), tries=2)
    assert not sim.sie


def test_internal_write_keeps_the_ecus_own_config_across_a_block_0_erase():
    cfg = _cfg(8)
    img = bytearray(_image(0x80000, 9))
    cur = bytearray(img)
    cur[0x100] ^= 0xFF                                   # block 0 differs: it is erased
    sim = ChipSim(internal=cur, config=cfg)
    res = W.internal_write(B.Bdm(sim), bytes(img))
    assert bytes(sim.int) == bytes(img) and sim.int_erased == [0]
    assert bytes(sim.shadow) == cfg and res["config"]    # erased with the block, then put back


def test_internal_write_without_block_0_leaves_the_row_alone():
    cfg = _cfg(10)
    img = bytearray(_image(0x80000, 11))
    cur = bytearray(img)
    cur[0x30000 + 7] ^= 0xFF
    sim = ChipSim(internal=cur, config=cfg)
    res = W.internal_write(B.Bdm(sim), bytes(img))
    assert sim.int_erased == [3] and bytes(sim.shadow) == cfg and sim.shadow_programmed == []
    assert not res["config"]


def test_internal_write_writes_the_config_it_is_given():
    old, img = _cfg(12), _image(0x80000, 13)
    new = bytes(b | 0xF0 for b in old)                   # needs bits at 1: an erase of block 0
    sim = ChipSim(internal=img, config=old)
    res = W.internal_write(B.Bdm(sim), img, config=new)
    assert sim.int_erased == [0]                          # block 0 data is the same, still rewritten
    assert bytes(sim.shadow) == new and bytes(sim.int) == img and res["config"]


def test_internal_write_clears_config_bits_without_an_erase():
    img = _image(0x80000, 14)
    want = _cfg(15)
    sim = ChipSim(internal=img)
    res = W.internal_write(B.Bdm(sim), img, config=want)
    assert sim.int_erased == [] and bytes(sim.shadow) == want and res["config"] and res["changed"] == []


def test_forced_internal_write_programs_every_row_of_the_config_even_when_blank():
    img = _image(0x80000, 16)
    sim = ChipSim(internal=img)
    W.internal_write(B.Bdm(sim), img, force=True)
    assert sorted({a for a, _ in sim.shadow_programmed}) == list(range(0, W.CONFIG_SIZE, 4))
    assert bytes(sim.shadow) == bytes([0xFF]) * W.CONFIG_SIZE and bytes(sim.int) == img


def test_internal_write_fails_when_the_config_row_does_not_take():
    img = _image(0x80000, 17)
    sim = ChipSim(internal=img, config=_cfg(18))
    sim.shadow_dead = True
    with pytest.raises(B.BdmError):
        W.internal_write(B.Bdm(sim), img, force=True, tries=2)
    assert not sim.sie


def test_internal_write_cut_short_by_an_error_leaves_the_row_deselected():
    img = _image(0x80000, 19)
    cur = bytearray(img)
    cur[5] ^= 1
    sim = ChipSim(internal=cur, config=_cfg(20))
    sim.shadow_dead = True
    with pytest.raises(B.BdmError):
        W.internal_write(B.Bdm(sim), img, tries=1)
    assert not sim.sie and sim.mcr in (0x41FF0000, 0x41FF00FF)
