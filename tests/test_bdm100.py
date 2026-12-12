# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""BDM-100 frame layer against the simulated interface (no hardware)."""
import os
import pytest

from ovtsuite.flash import bdm100 as B


def _bdm(flash=None):
    sim = B.SimLink(flash=flash)
    return B.Bdm(sim), sim


def test_packet_words_match_the_wire():
    # bytes seen on the wire for mfspr r2,DPDR / a data word 0 / stw r3,0(r2)
    assert B.packet_bytes(B.CTL_INSN, B.OP_MFSPR_R2_DPDR) == bytes.fromhex("a4fb83a96559")
    assert B.packet_bytes(B.CTL_DATA, 0) == bytes.fromhex("a4faffffffff")
    assert B.packet_bytes(B.CTL_INSN, B.OP_STW_R3_0_R2) == bytes.fromhex("a4fb6f9dffff")
    assert B.packet_bytes(B.CTL_INSN, B.OP_NOP) == bytes.fromhex("a4fb9fffffff")


def test_programs_are_256_bytes():
    for p in (B.PROG_START_A, B.PROG_START_B, B.PROG_STOP, B.PROG_EEPROM):
        assert len(p) == 256


def test_start_and_stop_frames():
    bdm, sim = _bdm()
    bdm.start(settle=0)
    bdm.stop()
    outs = [d for k, d in sim.log if k == "OUT"]
    assert outs[0] == b"\x00" * 512 and outs[1] == b"\xa0" and outs[2] == b"\x1e"
    assert outs[3] == b"\xa2" + B.PROG_START_A and outs[4] == b"\xa7\xa5"
    assert outs[5] == b"\xa2" + B.PROG_START_B
    assert outs[-1] == b"\xa7\xa5" and outs[-2] == b"\xa2" + B.PROG_STOP


def test_start_handshake_unanswered_once_is_tried_again():
    class Deaf(B.SimLink):
        deaf = 1

        def write(self, data):
            if data == b"\x1e" and self.deaf:         # the interface lets the first one go by
                self.deaf -= 1
                self.log.append(("OUT", data))
                return
            super().write(data)

    sim = Deaf()
    seen = []
    bdm = B.Bdm(sim, trace=lambda kind, data: seen.append(kind))
    sim.read = (lambda n, timeout=2.0, _r=sim.read:
                _r(n) if sim.out else (_ for _ in ()).throw(B.BdmError("timeout")))
    bdm.start(settle=0)
    assert "RETRY" in seen
    outs = [d for k, d in sim.log if k == "OUT"]
    assert outs.count(b"\x1e") == 2 and outs.count(b"\xa0") == 2
    # a handshake that is never answered still ends in the error
    dead = Deaf()
    dead.deaf = 9
    dead.read = lambda n, timeout=2.0: (_ for _ in ()).throw(B.BdmError("timeout"))
    with pytest.raises(B.BdmError):
        B.Bdm(dead).start(settle=0)


def test_identify():
    bdm, _ = _bdm()
    assert bdm.identify() == (0x00020020, 0x36200000)


def test_read_write_word():
    mem = bytearray(0x1000)
    bdm, sim = _bdm({0x800000: mem})
    mem[0x10:0x14] = bytes.fromhex("12345678")
    assert bdm.read32(0x800010) == 0x12345678
    bdm.write32(0x800000, 0xFFFFFFFF)
    assert sim.regwrites[-1] == (0x800000, 0xFFFFFFFF, 4)


def test_read_block_addresses():
    image = bytearray(os.urandom(0x4000))
    bdm, _ = _bdm({0x800000: image})
    assert bdm.read_block(0x800000) == bytes(image[:0x1000])
    assert bdm.read_block(0x802000) == bytes(image[0x2000:0x3000])


def test_expect55_error():
    bdm, sim = _bdm()
    sim.out = b"\x00"
    with pytest.raises(B.BdmError):
        bdm._expect55("x")


def test_close_releases_target_once():
    bdm, sim = _bdm()
    with bdm:
        bdm.start(settle=0)
    outs = [d for k, d in sim.log if k == "OUT"]
    assert outs[-2] == b"\xa2" + B.PROG_STOP and outs[-1] == b"\xa7\xa5"
    n = len(sim.log)
    bdm.close()                                   # a second close sends nothing
    assert len(sim.log) == n


def test_close_after_failed_start_still_runs_stop():
    bdm, sim = _bdm()
    sim.write = lambda data: (_ for _ in ()).throw(B.BdmError("boom")) if data == b"\x1e" else B.SimLink.write(sim, data)
    with pytest.raises(B.BdmError):
        with bdm:
            bdm.start(settle=0)
    outs = [d for k, d in sim.log if k == "OUT"]
    assert outs[-1] == b"\xa7\xa5"


def test_short_stream_block_is_read_again():
    image = bytearray(os.urandom(0x2000))

    class Lossy(B.SimLink):
        first = True

        def _stream(self):
            super()._stream()
            if self.first:                       # lose 300 bytes of the first answer
                self.first = False
                self.out = self.out[:2000] + self.out[2300:]

    sim = Lossy(flash={0x800000: image})
    bdm = B.Bdm(sim)
    assert bdm.read_block(0x800000) == bytes(image[:0x1000])
    assert bdm.retries == 1


def test_internal_flash_and_config_block():
    image = bytearray(os.urandom(0x3000))
    shadow = os.urandom(0x1000)
    sim = B.SimLink(flash={0: image}, shadow=shadow)
    bdm = B.Bdm(sim)
    bdm.enable_internal_flash()
    assert sim.immr == 0x800
    assert bdm.read_internal_flash(0x3000) == bytes(image)
    assert bdm.read_config_block() == shadow
    # the control register is put back after the shadow row was read
    assert sim.regwrites[-2:] == [(0x2FC800, 0x49FF0000, 4), (0x2FC800, 0x41FF0000, 4)]
    assert not sim.shadow_on


def test_config_block_restores_register_on_error():
    class Broken(B.SimLink):
        def _stream(self):
            raise B.BdmError("boom")
    sim = Broken(shadow=b"\x00" * 4096)
    with pytest.raises(B.BdmError):
        B.Bdm(sim).read_config_block()
    assert sim.regwrites[-1] == (0x2FC800, 0x41FF0000, 4)


def test_eeprom_read():
    ee = os.urandom(4096)
    sim = B.SimLink(eeprom=ee)
    bdm = B.Bdm(sim)
    assert bdm.read_eeprom() == ee
    assert sim.programs[-1] == B.PROG_EEPROM
    # command: the EEPROM read opcode 03 then a 16-bit address of zero, clocked on port bits
    port = [v for a, v, s in sim.regwrites if a == 0x305014 and s == 2]
    assert port[:3] == [0x0E, 0x06, 0x00]
    assert port[-1] == 0x7D                          # deselected at the end
    bits = [(v >> 1) & 1 for v in port[3:-1] if v & 0x04]
    assert bits == [0, 0, 0, 0, 0, 0, 1, 1] + [0] * 16


def test_eeprom_lost_answer_starts_over():
    ee = bytes(range(256)) * 16

    class Lossy(B.SimLink):
        n = 0

        def write(self, data):
            super().write(data)
            if data == b"\xa7\xa5":
                Lossy.n += 1
                if Lossy.n == 100:                  # drop one byte of one answer
                    self.out = self.out[:-2] + b"\x55"
    bdm = B.Bdm(Lossy(eeprom=ee))
    assert bdm.read_eeprom() == ee
    assert bdm.retries == 1


def test_detect_u31_and_flash_id():
    mem = bytearray(0x1000)
    sim = B.SimLink(flash={0x800000: mem}, immr=0x36200000, flash_id=0x8835)
    bdm = B.Bdm(sim)
    t = bdm.detect()
    assert t.name == "EDC16U31" and t.ext_base == 0x800000 and t.internal_flash
    assert bdm.target_flash_id(t) == t.id_code
    assert [v for a, v, s in sim.regwrites if a == 0x800000][:3] == [0xFFFFFF50, 0xFFFFFF90, 0xFFFFFFFF]


def test_detect_u34_and_flash_id():
    mem = bytearray(0x1000)
    sim = B.SimLink(flash={0: mem}, immr=0x35300000, flash_id=0x41030028)
    bdm = B.Bdm(sim)
    t = bdm.detect()
    assert t.name == "EDC16U34" and t.ext_base == 0 and not t.internal_flash
    assert bdm.target_flash_id(t) == t.id_code == 0x41030028
    assert [v for a, v, s in sim.regwrites if a == 0][:2] == [0x3AFFFF77, 0xFFFFFFFF]   # no clear-status


def test_detect_refuses_an_unknown_part():
    sim = B.SimLink(immr=0x12345678)
    with pytest.raises(B.BdmError, match="12345678"):
        B.Bdm(sim).detect()


def test_a_complete_stream_from_the_wrong_address_is_read_again():
    image = bytearray(os.urandom(0x3000))

    class Wrong(B.SimLink):
        first = True

        def _stream(self):
            if self.first:                       # the address register is 4 KB + 4 further on
                self.first = False
                self.regs[2] = (self.regs[2] + 0x1000) & B.M32
            super()._stream()

    sim = Wrong(flash={0x800000: image})
    bdm = B.Bdm(sim)
    assert bdm.read_block(0x800000) == bytes(image[:0x1000])
    assert bdm.retries == 1


def test_the_last_block_of_the_internal_flash_leaves_the_register_one_word_short():
    image = bytearray(os.urandom(0x80000))

    class Top(B.SimLink):
        def _stream(self):
            start = (self.regs[2] + 4) & B.M32
            super()._stream()
            if start + 4096 == 0x80000:          # the last pre-increment finds nothing
                self.regs[2] = (self.regs[2] - 4) & B.M32

    sim = Top(flash={0: image})
    bdm = B.Bdm(sim)
    assert bdm.read_internal_flash() == bytes(image) and bdm.retries == 0
