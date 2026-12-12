# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""edc16_read.read_blocks pads with 0xFF only what the ECU explicitly refuses
(7F 35 / 7F 36). An ECU that stops answering, or an upload that ends early,
fails the read -- a full read must never hand back 0xFF for data it did not
get (the image may be saved, compared or written back)."""
import dataclasses
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from ovtsuite.flash import edc16 as E  # noqa: E402
from ovtsuite.flash import edc16_blocks as B  # noqa: E402
from ovtsuite.flash import edc16_read as R  # noqa: E402
from ovtsuite.flash import tp20_transport as TT  # noqa: E402
from ovtsuite.flash.transport import KLineError, KLineTimeout  # noqa: E402
from mock_tp20 import MockTp20Ecu  # noqa: E402

BASE = 0x040000
SIZE = 0x10000                       # two 32 KB uploads (four 16 KB halves)


def _byte(addr):
    return (addr * 7 + 3) & 0xFF


class Ecu(MockTp20Ecu):
    """Read-session EDC16. ``dead_after`` packets: then it answers nothing at
    all (no ACK, no reply). ``refuse``: an address whose 16 KB is refused with
    7F 35 33. ``short_at``: an upload start that ends after one packet."""

    def __init__(self, dead_after=None, refuse=None, short_at=None):
        super().__init__(self._handle)
        self.dead_after = dead_after
        self.refuse = refuse
        self.short_at = short_at
        self.short_times = -1               # how many uploads end short (-1: all)
        self.packets = 0
        self.dead = False
        self.pos = self.end = 0
        self.start = None
        self.cur_short = False

    def write_can(self, can_id, payload, extended=False, timeout_ms=100):
        if self.dead:
            return                                   # the channel is gone
        super().write_can(can_id, payload, extended, timeout_ms)

    def _handle(self, req):
        s = req[0]
        if s == 0x27 and req[1] == 0x03:
            return bytes([0x67, 0x03, 0x11, 0x22, 0x33, 0x44])
        if s == 0x27 and req[1] == 0x04:
            return bytes([0x67, 0x04, 0x34])
        if s == 0x10:
            return bytes([0x50, req[1]])
        if s == 0x35:
            addr = int.from_bytes(req[1:4], "big")
            self.cur_short = addr == self.short_at and self.short_times != 0
            if self.cur_short and self.short_times > 0:
                self.short_times -= 1
            size = int.from_bytes(req[5:8], "big")
            if self.refuse is not None and addr <= self.refuse < addr + size:
                return bytes([0x7F, 0x35, 0x33])
            self.start, self.pos, self.end = addr, addr, addr + size
            return b"\x75\xff"
        if s == 0x36:
            self.packets += 1
            if self.dead_after is not None and self.packets > self.dead_after:
                self.dead = True
                return None
            n = 254
            if self.cur_short:
                self.end = min(self.end, self.pos + 254 + 10)    # last packet short
            chunk = bytes(_byte(a) for a in range(self.pos, min(self.pos + n, self.end)))
            self.pos += len(chunk)
            return b"\x76" + chunk
        if s == 0x37:
            return b"\x77"
        if s == 0x82:
            return b"\xc2"
        return b"\x7f" + bytes([s, 0x11])


#: the program block cut down to two 32 KB uploads
SMALL = dataclasses.replace(B.PROGRAM, read=(BASE, BASE + SIZE))


def _read(monkeypatch, ecu, blocks=(SMALL,), chunk=0x8000):
    monkeypatch.setattr(E, "EDC16_CAN_READ_REOPEN", False)
    link = TT.CanKLine(ecu, dest=0x01)
    stages = []
    fl = E.Edc16Flash(link, log=stages.append)
    fl._fast = True
    out = R.read_blocks(fl, blocks, upload_chunk=chunk, allow_fast=False,
                        on_stage=stages.append)
    return out, stages


def _program(out):
    return out["external"][BASE:BASE + SIZE]


def test_full_read_returns_the_data(monkeypatch):
    out, _stages = _read(monkeypatch, Ecu())
    assert _program(out) == bytes(_byte(a) for a in range(BASE, BASE + SIZE))
    assert len(out["external"]) == B.FULL_SIZE
    assert "internal" not in out                       # MPC not ticked


def test_refused_range_is_padded_and_logged(monkeypatch):
    refused = BASE + 0xC000
    out, stages = _read(monkeypatch, Ecu(refuse=refused))
    want = bytearray(_byte(a) for a in range(BASE, BASE + SIZE))
    want[0xC000:0x10000] = b"\xFF" * 0x4000
    assert _program(out) == bytes(want)
    assert any("0x04C000-0x04FFFF padded with 0xFF -- the ECU refused it" in m
               and "7F 35 33" in m for m in stages)


@pytest.mark.slow
def test_ecu_that_stops_answering_fails_the_read(monkeypatch):
    """Dead mid-read: an error naming the range, not a 0xFF-padded image."""
    ecu = Ecu(dead_after=100)                        # ~25 KB into the first upload
    with pytest.raises(KLineTimeout) as ei:
        _read(monkeypatch, ecu)
    assert "no answer from the ECU" in str(ei.value)
    assert "incomplete" in str(ei.value)


def test_upload_that_ends_early_fails_the_read(monkeypatch):
    """The ECU ends an upload short every time: retried smaller, then the read
    fails -- the missing bytes are never padded."""
    ecu = Ecu(short_at=BASE + 0x8000)
    # every upload starting there ends short, including the 16 KB retry
    with pytest.raises(KLineError) as ei:
        _read(monkeypatch, ecu)
    assert "0x048000-0x04BFFF could not be read" in str(ei.value)
    assert "ended after" in str(ei.value)


class FlakyEcu(Ecu):
    """``write_can`` raises a plain ``KLineError`` -- the shape a
    HEX-USB+CAN pure-silence stall or a bare "TP2.0: ECU disconnected"
    takes, never ``PacketCorrupt``/``RangeRefused`` -- for one window of
    calls, then works normally again. Proves ``read_flash`` reconnects
    and resumes instead of failing the whole read over a transient
    transport loss (``ovtsuite/flash/edc16.py``, ``Edc16Flash._upload``'s
    reconnect-and-resume handling, added 2026-11-29)."""

    def __init__(self, dead_from, dead_to, **kw):
        super().__init__(**kw)
        self.calls = 0
        self.dead_from = dead_from
        self.dead_to = dead_to

    def write_can(self, can_id, payload, extended=False, timeout_ms=100):
        self.calls += 1
        if self.dead_from <= self.calls < self.dead_to:
            raise KLineError("simulated transport stall")
        super().write_can(can_id, payload, extended, timeout_ms)


@pytest.mark.slow
def test_read_reconnects_and_resumes_after_a_transient_transport_failure(monkeypatch):
    # The window (calls 2000-2011) is deep inside the first upload's packet
    # stream -- early enough fails get silently absorbed by Tp20Channel's
    # own ack-retry (_tx_ack, up to 10 attempts) before ever reaching this
    # module's reconnect-and-resume at all, which is a real pass too (this
    # module's resilience is meant for what that one can't already cover),
    # just not the one this test is for.
    ecu = FlakyEcu(dead_from=2000, dead_to=2012)
    out, stages = _read(monkeypatch, ecu)
    assert _program(out) == bytes(_byte(a) for a in range(BASE, BASE + SIZE))
    assert any("reconnect" in m.lower() for m in stages)


@pytest.mark.slow
def test_read_fails_if_the_transport_never_comes_back(monkeypatch):
    ecu = FlakyEcu(dead_from=15, dead_to=10**9)       # never recovers
    with pytest.raises(KLineError) as ei:
        _read(monkeypatch, ecu)
    assert "could not reconnect" in str(ei.value)


class Recorder(Ecu):
    """Records every requestUpload start address."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.uploads = []

    def _handle(self, req):
        if req[0] == 0x35:
            self.uploads.append(int.from_bytes(req[1:4], "big"))
        return super()._handle(req)


def test_boot_is_never_requested(monkeypatch):
    """Boot is refused over OBD: ticking it asks the ECU for nothing in
    0x0-0x3FFFF (the boot DB fills it, when there is one)."""
    ecu = Recorder()
    out, stages = _read(monkeypatch, ecu, blocks=("boot", SMALL))
    assert ecu.uploads and all(a >= B.PROGRAM_START for a in ecu.uploads)
    assert not any("refused" in m or "padded" in m for m in stages)
    assert _program(out) == bytes(_byte(a) for a in range(BASE, BASE + SIZE))


def test_boot_alone_uploads_nothing(monkeypatch):
    ecu = Recorder()
    out, _stages = _read(monkeypatch, ecu, blocks=("boot",))
    assert ecu.uploads == [] and ecu.packets == 0
    assert len(out["external"]) == B.FULL_SIZE


def test_only_the_ticked_blocks_are_read(monkeypatch):
    """Calibration only: every upload lies inside the calibration."""
    ecu = Recorder()
    small_cal = dataclasses.replace(B.CAL, read=(B.CAL_START, B.CAL_START + 0x8000))
    out, _stages = _read(monkeypatch, ecu, blocks=(small_cal,))
    assert ecu.uploads == [B.CAL_START]
    assert "internal" not in out
    assert out["external"][:B.CAL_START] == b"\xFF" * B.CAL_START


def test_the_mpc_lands_at_its_vma_offset(monkeypatch):
    small_mpc = dataclasses.replace(B.MPC, read=(B.MPC_ADDR, B.MPC_ADDR + 0x8000))
    out, _stages = _read(monkeypatch, Recorder(), blocks=(small_mpc,))
    assert "external" not in out
    img = out["internal"]
    assert len(img) == B.MPC_IMAGE_SIZE
    off = B.MPC_ADDR - B.MPC_VMA
    assert img[:off] == b"\xFF" * off
    assert img[off:off + 0x8000] == bytes(_byte(a) for a in range(B.MPC_ADDR, B.MPC_ADDR + 0x8000))


def test_default_read_ranges_skip_boot():
    for b in B.ALL:
        if b.readable:
            assert b.read[0] >= B.PROGRAM_START or b.chip == B.INTERNAL, b.key
    assert not B.BOOT.readable


class _Addressed:
    """A K-line link that answers requestUpload in the addressed format."""

    def __init__(self, reply):
        self.buf = bytearray(reply)

    def clear_rx(self):
        pass

    def read_byte(self):
        return self.buf.pop(0)

    def read(self, n):
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out


def test_an_addressed_refusal_is_a_refusal():
    """83 F1 10 7F 35 33: padded by the read like any refusal, not taken for
    a damaged packet (which failed the whole read)."""
    fl = E.Edc16Flash(_Addressed(bytes([0x83, 0xF1, 0x10, 0x7F, 0x35, 0x33, 0x00])))
    fl._fast = True
    fl._send = lambda payload: None
    with pytest.raises(E.RangeRefused, match="7F 35 33"):
        fl._request_upload(0x010000, 0x10000)


# ---------------------------------------------- Edc16Flash.read_flash (calibration)
def _read_cal(monkeypatch, ecu):
    monkeypatch.setattr(E, "EDC16_CAN_READ_REOPEN", False)
    link = TT.CanKLine(ecu, dest=0x01)
    logs = []
    fl = E.Edc16Flash(link, log=logs.append)
    fl._fast = True
    img = fl.read_flash(speed="Medium", allow_fast=False, upload_chunk=0x10000,
                        on_stage=logs.append)
    return img, logs


@pytest.mark.slow
def test_cal_read_rereads_a_short_upload(monkeypatch):
    """One upload ends early: the missing tail is read again, not 0xFF."""
    ecu = Ecu(short_at=E.CAL_START + 0x20000)
    ecu.short_times = 1
    img, logs = _read_cal(monkeypatch, ecu)
    assert img[E.CAL_START:] == bytes(_byte(a) for a in range(E.CAL_START, E.FULL_SIZE))
    assert any("ended 0x" in m and "short" in m for m in logs)
    assert any("Re-reading 0x1A0000-0x1AFFFF" in m for m in logs)


@pytest.mark.slow
def test_cal_read_fails_when_an_upload_stays_short(monkeypatch):
    ecu = Ecu(short_at=E.CAL_START + 0x20000)          # short every time
    with pytest.raises(KLineError) as ei:
        _read_cal(monkeypatch, ecu)
    assert "0x1A0000-0x1AFFFF stayed corrupt or missing" in str(ei.value)


class _NoMpcEcu(Ecu):
    """An ECU that refuses every upload in the internal flash (EDC16U34)."""

    def _handle(self, req):
        if req[0] == 0x35 and int.from_bytes(req[1:4], "big") >= B.MPC_VMA:
            return bytes([0x7F, 0x35, 0x33])
        return super()._handle(req)


def test_an_mpc_the_ecu_refuses_in_full_is_not_returned(monkeypatch):
    """A blank (all 0xFF) internal flash must not come back as if it were read:
    it would be stored in the project and could be written over the real one."""
    small_mpc = dataclasses.replace(B.MPC, read=(B.MPC_ADDR, B.MPC_ADDR + 0x8000))
    out, stages = _read(monkeypatch, _NoMpcEcu(), blocks=(SMALL, small_mpc))
    assert "internal" not in out
    assert out["unreadable"] == ["mpc"]
    assert _program(out) == bytes(_byte(a) for a in range(BASE, BASE + SIZE))
    assert any("no internal flash" in m for m in stages)
    assert not any("refused" in m or "padded" in m for m in stages)


def test_a_partly_read_mpc_is_kept(monkeypatch):
    small_mpc = dataclasses.replace(B.MPC, read=(B.MPC_ADDR, B.MPC_ADDR + 0x8000))
    out, _stages = _read(monkeypatch, Ecu(refuse=B.MPC_ADDR + 0x4000),
                         blocks=(small_mpc,))
    assert "internal" in out and out["unreadable"] == []


def test_flash_data_that_contains_7f_23_is_not_a_refusal(monkeypatch):
    """readMemoryByAddress returning the bytes 7F 23 inside its data is a
    positive reply, not an NRC."""
    class Ecu7F23(Ecu):
        def _handle(self, req):
            if req[0] == 0x23:
                return b"\x63" + b"\x11\x22\x7F\x23\xF9" + b"\x00" * (req[4] - 5)
            return super()._handle(req)
    monkeypatch.setattr(E, "EDC16_CAN_READ_REOPEN", False)
    fl = E.Edc16Flash(TT.CanKLine(Ecu7F23(), dest=0x01), log=lambda _m: None)
    fl._fast = True
    fl.open_read_session("Low", False, None, reopen=False)
    assert fl._read_memory_by_address(0x404000, 0x10)[2:5] == b"\x7F\x23\xF9"


class _RmaEcu(Ecu):
    """Answers readMemoryByAddress (0x23) with its own memory: ``shift`` moves
    the address it reads from (0: the internal flash itself)."""
    shift = 0

    def _handle(self, req):
        if req[0] == 0x23:
            addr = int.from_bytes(req[1:4], "big") + self.shift
            return b"\x63" + bytes(_byte(a) for a in range(addr, addr + req[4]))
        return super()._handle(req)


def _mpc_read(monkeypatch, ecu):
    small = dataclasses.replace(B.MPC, read=(B.MPC_ADDR, B.MPC_ADDR + 0x8000))
    return _read(monkeypatch, ecu, blocks=(small,))


def test_the_mpc_head_is_read_by_address_when_it_agrees_with_the_upload(monkeypatch):
    out, stages = _mpc_read(monkeypatch, _RmaEcu())
    img = out["internal"]
    assert img[:0x4000] == bytes(_byte(a) for a in range(B.MPC_VMA, B.MPC_ADDR))
    assert any("head of the internal flash" in m and "is read" in m for m in stages)


def test_the_mpc_head_is_left_blank_when_by_address_reads_other_memory(monkeypatch):
    """EDC16U34: readMemoryByAddress at 0x4xxxxx is the external flash."""
    ecu = _RmaEcu()
    ecu.shift = 0x1001
    out, stages = _mpc_read(monkeypatch, ecu)
    assert out["internal"][:0x4000] == b"\xFF" * 0x4000
    assert any("does not agree" in m for m in stages)


class _AliasEcu(Ecu):
    """An EDC16U34: no internal flash, and readMemoryByAddress shows the
    external flash again at 0x200000 + address (boot included)."""

    def _handle(self, req):
        if req[0] == 0x35 and int.from_bytes(req[1:4], "big") >= B.MPC_VMA:
            return bytes([0x7F, 0x35, 0x33])
        if req[0] == 0x23:
            addr = int.from_bytes(req[1:4], "big")
            if addr < 0x40000 or addr >= 0x400000:     # boot at its own address
                return bytes([0x7F, 0x23, 0x33])
            addr &= 0x1FFFFF
            return b"c" + bytes(_byte(a) for a in range(addr, addr + req[4]))
        return super()._handle(req)


def test_a_u34_reads_boot_through_the_alias_and_skips_the_mpc(monkeypatch):
    small_mpc = dataclasses.replace(B.MPC, read=(B.MPC_ADDR, B.MPC_ADDR + 0x8000))
    out, stages = _read(monkeypatch, _AliasEcu(), blocks=("boot", SMALL, small_mpc))
    assert out["external"][:0x40000] == bytes(_byte(a) for a in range(0x40000))
    assert _program(out) == bytes(_byte(a) for a in range(BASE, BASE + SIZE))
    assert "internal" not in out and not out["padded"]
    assert out["read"] == ["boot", "program"] and out["unreadable"] == ["mpc"]
    assert "boot_virtual" not in out
    assert not any("refused" in m or "could not" in m for m in stages)


def test_a_u31_without_the_alias_reads_the_mpc_and_not_boot(monkeypatch):
    """No alias: the boot area is not asked for; the MPC (upload granted) is."""
    small_mpc = dataclasses.replace(B.MPC, read=(B.MPC_ADDR, B.MPC_ADDR + 0x8000))
    out, stages = _read(monkeypatch, Recorder(), blocks=("boot", SMALL, small_mpc))
    assert out["external"][:0x40000] == b"\xFF" * 0x40000
    assert "internal" in out
    assert out["read"] == ["program", "mpc"] and out["unreadable"] == ["boot"]
    assert not any("refused" in m or "padded" in m for m in stages)


def test_boot_without_the_boot_database_is_just_not_read(monkeypatch):
    """The public build has no boot database: on an ECU that does not give boot
    out, ticking Boot is not an error or a warning, only 'not on this ECU'."""
    from ovtsuite import bootdb
    monkeypatch.setattr(bootdb, "available", lambda: False)
    out, stages = _read(monkeypatch, Recorder(), blocks=("boot", SMALL))
    assert out["read"] == ["program"] and out["unreadable"] == ["boot"]
    assert "boot_virtual" not in out and not out["padded"]


def test_moved_counts_what_was_uploaded_not_the_padded_image(monkeypatch):
    """A calibration-only read is a 2 MB image of which 32 KB came off the ECU."""
    ecu = Recorder()
    small_cal = dataclasses.replace(B.CAL, read=(B.CAL_START, B.CAL_START + 0x8000))
    out, _stages = _read(monkeypatch, ecu, blocks=(small_cal,))
    assert len(out["external"]) == B.FULL_SIZE
    assert out["moved"] == 0x8000


def test_moved_leaves_out_what_the_ecu_refused(monkeypatch):
    out, _stages = _read(monkeypatch, Ecu(refuse=BASE + 0xC000))
    assert out["moved"] == SIZE - 0x4000
