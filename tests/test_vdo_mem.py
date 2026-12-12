# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""VDO cluster memory / NEC ROM reading (custom 0x86 / 0xA6 / 0xA7) and the
NEC upper-bank (128 KB chip) dumper -- ovtsuite.flash.vdo_cluster's new
read_memory/read_nec_memory/write_nec_memory and
ovtsuite.flash.vdo_nec_upper.NecUpperBankDumper.

The upper-bank dumper hijacks a live return address on real NEC hardware and
cannot be driven by SimClusterLink (which has no CPU to execute the
uploaded stub); it is instead exercised against _FakeNecCluster, a model of
just the behaviour NecUpperBankDumper depends on (the stub's own documented
effect: copy a chunk, bump a counter), to check its bookkeeping -- chunking,
re-finding the slot, verify-by-two-reads, final restore -- without needing a
real cluster.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from ovtsuite.flash import kwp
from ovtsuite.flash import vdo_cluster as _vc
from ovtsuite.flash import vdo_nec_upper as _up
from ovtsuite.flash.vdo_sim import SimClusterLink
from ovtsuite.flash.transport import KLineError


@pytest.fixture(autouse=True)
def _no_wire_delays(monkeypatch):
    """No real waits: the KW1281 inter-byte pacing (test_vdo_flash.py's own
    fixture), and the NEC dumper's settle/poll/retry sleeps."""
    monkeypatch.setattr(kwp, "R6", 0)
    monkeypatch.setattr(kwp, "BLOCK_LEAD", 0)
    monkeypatch.setattr(_vc.time, "sleep", lambda s: None)
    monkeypatch.setattr(_up.time, "sleep", lambda s: None)


def _connected_cluster(**sim_kwargs):
    """A VdoCluster already connected and unlocked against a SimClusterLink."""
    eeprom = bytes(2048)
    link = SimClusterLink(eeprom, require_seed_key=False, **sim_kwargs)
    c = _vc.VdoCluster(link, fast=True)
    c.open_for_eeprom()
    return c, link


# --------------------------------------------------------------- read_memory
def test_read_memory_round_trips_through_sim():
    c, link = _connected_cluster()
    data = c.read_memory(0x2000, 10)
    assert data == bytes(link.mem[0x2000:0x2000 + 10])
    assert 0x2000 in link.reads


def test_read_memory_refused_when_locked():
    """Connected but never unlocked: the sim NAKs the custom memory read,
    the same permission gate a real locked cluster applies."""
    eeprom = bytes(2048)
    link = SimClusterLink(eeprom)
    c = _vc.VdoCluster(link, fast=True)
    c.connect()
    with pytest.raises(KLineError):
        c.read_memory(0x2000, 10)


def test_dump_memory_chunks_and_assembles():
    c, link = _connected_cluster()
    length = c.MEM_CHUNK * 3 + 4        # not a whole number of chunks
    data = c.dump_memory(0x1000, length)
    assert data == bytes(link.mem[0x1000:0x1000 + length])


# ----------------------------------------------------------- read_nec_memory
def test_read_nec_memory_round_trips_through_sim():
    c, link = _connected_cluster()
    data = c.read_nec_memory(0x100, 16)
    assert data == bytes(link.nec_mem[0x100:0x100 + 16])


def test_dump_nec_memory_full_low_bank():
    c, link = _connected_cluster()
    length = c.NEC_CHUNK * 5
    data = c.dump_nec_memory(0, length)
    assert data == bytes(link.nec_mem[:length])


def test_write_nec_memory_applies_and_is_tracked():
    c, link = _connected_cluster()
    c.write_nec_memory(0xF700, bytes([0x11, 0x22]))
    assert bytes(link.nec_mem[0xF700:0xF702]) == bytes([0x11, 0x22])
    assert 0xF700 in link.nec_writes


def test_write_nec_memory_rejects_long_payload():
    c, _link = _connected_cluster()
    with pytest.raises(ValueError):
        c.write_nec_memory(0xF700, bytes(14))


# --------------------------------------------------------------- C5 refusal
def test_c5_cluster_refuses_memory_and_nec_commands():
    c, _link = _connected_cluster()
    c.c5 = True          # the sim has no C5 dialog; force the flag to check the guard
    with pytest.raises(_vc.ClusterError):
        c.read_memory(0, 1)
    with pytest.raises(_vc.ClusterError):
        c.read_nec_memory(0, 1)
    with pytest.raises(_vc.ClusterError):
        c.write_nec_memory(0xF700, b"\x00")


# --------------------------------------------------------- top-level helpers
def test_read_cluster_memory_top_level():
    eeprom = bytes(2048)
    link = SimClusterLink(eeprom, require_seed_key=False)
    data, meta = _vc.read_cluster_memory(link, 0x4000, 32, fast=True)
    assert data == bytes(link.mem[0x4000:0x4000 + 32])
    assert meta.get("ident")


def test_read_cluster_nec_memory_top_level_default_range():
    eeprom = bytes(2048)
    link = SimClusterLink(eeprom, require_seed_key=False)
    data, _meta = _vc.read_cluster_nec_memory(link, fast=True, length=64)
    assert data == bytes(link.nec_mem[:64])


# ================================================================ NEC upper
class _FakeNecCluster:
    """Just enough of VdoCluster's NEC-memory surface, plus a model of the
    stub's documented effect, for NecUpperBankDumper's bookkeeping to be
    tested without real NEC hardware (see the module docstring)."""

    def __init__(self, upper: bytes, slot_offset: int = 0x20):
        self.mem = bytearray(0x10000)
        self.upper = bytes(upper)
        self.slot = _up.STACK_START + slot_offset
        self.mem[self.slot:self.slot + len(_up.FRAME_SIGNATURE)] = _up.FRAME_SIGNATURE
        self.write_log = []
        self.fail_reads_at = set()       # addresses to raise KLineError for, once each

    def log(self, msg):
        pass

    def _check_stop(self):
        pass

    def read_nec_memory(self, address, count):
        if address in self.fail_reads_at:
            self.fail_reads_at.discard(address)
            raise KLineError("sim: injected read failure")
        return bytes(self.mem[address:address + count])

    def write_nec_memory(self, address, data):
        data = bytes(data)
        self.mem[address:address + len(data)] = data
        self.write_log.append((address, data))
        stub_ptr = bytes([_up.STUB_ADDRESS & 0xFF, _up.STUB_ADDRESS >> 8])
        if address == self.slot and data == stub_ptr:
            self._run_stub()

    def _run_stub(self):
        """What the stub NecUpperBankDumper built actually does, modelled
        directly rather than by interpreting the opcodes: copy the chunk the
        parameter names into the buffer, then bump the counter."""
        length = self.mem[_up.STUB_ADDRESS + 19]      # the stub's own #length operand
        offset = self.mem[_up.PARAM_ADDRESS] | (self.mem[_up.PARAM_ADDRESS + 1] << 8)
        self.mem[_up.BUFFER_ADDRESS:_up.BUFFER_ADDRESS + length] = \
            self.upper[offset:offset + length]
        self.mem[_up.COUNTER_ADDRESS] = (self.mem[_up.COUNTER_ADDRESS] + 1) & 0xFF


def test_build_stub_is_the_documented_byte_sequence():
    """A golden test against kw1281test's own stub bytes (NecUpperBankDumper.cs
    BuildStub), transcribed into vdo_nec_upper._build_stub -- a transcription
    slip here would silently corrupt NEC RAM on real hardware, so this pins
    the exact bytes for one (resume, length) pair."""
    stub = _up._build_stub(resume=0x3B00, length=0xC0)
    assert stub == bytes([
        0x09, 0x8F,
        0x09, 0x8D,
        0x3E, 0xE8, 0x00, 0xF7,
        0x65, 0x40, 0xF7,
        0x07, 0x67, 0x01,
        0x07, 0x65, 0x00,
        0x3A, 0xF2, 0xC0,
        0x4A,
        0x5D,
        0x54,
        0x47,
        0x46,
        0x3B, 0xF2, 0xF9,
        0x4B,
        0x09, 0x9D,
        0x09, 0x9F,
        0x3E, 0x10, 0x0B, 0xF7,
        0xC1,
        0x3E, 0x11, 0x0B, 0xF7,
        0x2C, 0x00, 0x3B,
    ])
    assert len(stub) == 45


def test_find_frame_slot_locates_signature_and_resume():
    fake = _FakeNecCluster(bytes(range(256)) * 4)
    dumper = _up.NecUpperBankDumper(fake)
    assert dumper._find_frame_slot()
    assert dumper._slot == fake.slot
    assert dumper._resume == 0x3B00


def test_find_frame_slot_reports_absent_signature():
    fake = _FakeNecCluster(bytes(16))
    fake.mem[fake.slot:fake.slot + 6] = bytes(6)      # wipe the signature
    dumper = _up.NecUpperBankDumper(fake)
    assert not dumper._find_frame_slot()


def test_dump_reads_upper_bank_and_restores_slot():
    upper = bytes((i * 7 + 3) & 0xFF for i in range(0x10000))
    fake = _FakeNecCluster(upper)
    dumper = _up.NecUpperBankDumper(fake)
    out = dumper.dump(start_offset=0, length=0x300)    # several CHUNK_LENGTH chunks
    assert out == upper[:0x300]
    # the return address is back to the clean signature once dump() returns
    assert bytes(fake.mem[fake.slot:fake.slot + 6]) == _up.FRAME_SIGNATURE


def test_dump_resume_offset_and_odd_length():
    upper = bytes((i * 11 + 1) & 0xFF for i in range(0x10000))
    fake = _FakeNecCluster(upper)
    dumper = _up.NecUpperBankDumper(fake)
    start, length = 0x50, 0x1A5         # not aligned to CHUNK_LENGTH
    out = dumper.dump(start_offset=start, length=length)
    assert out == upper[start:start + length]


def test_dump_raises_cleanly_when_signature_not_found():
    fake = _FakeNecCluster(bytes(16))
    fake.mem[fake.slot:fake.slot + 6] = bytes(6)
    dumper = _up.NecUpperBankDumper(fake)
    with pytest.raises(_vc.ClusterError):
        dumper.dump(0, 0x10)
    assert fake.write_log == []        # nothing was written


def test_dump_rejects_out_of_range_request():
    fake = _FakeNecCluster(bytes(16))
    dumper = _up.NecUpperBankDumper(fake)
    with pytest.raises(ValueError):
        dumper.dump(0xFF00, 0x200)      # start + length > 0x10000


def test_read_chunk_retries_a_transient_failure():
    upper = bytes(range(0x40))
    fake = _FakeNecCluster(upper)
    fake.fail_reads_at.add(_up.STACK_START)
    dumper = _up.NecUpperBankDumper(fake)
    assert dumper._find_frame_slot()     # the one injected failure is retried silently


def test_a_memory_read_says_what_it_reads_and_does_not_call_it_eeprom():
    # the status line used to stay at "Cluster unlocked for EEPROM access" for
    # a cluster-memory or NEC ROM/RAM read
    log = []
    link = SimClusterLink(bytes(2048), require_seed_key=False)
    _vc.read_cluster_memory(link, 0x4000, 32, log=log.append, fast=True)
    link = SimClusterLink(bytes(2048), require_seed_key=False)
    _vc.read_cluster_nec_memory(link, log=log.append, fast=True, length=64)
    assert any("Reading the cluster's memory, 0x004000-0x00401F (32 bytes)" in m for m in log)
    assert any("Reading the NEC display controller's ROM/RAM, 0x0000-0x003F (64 bytes)" in m
               for m in log)
    assert not any("EEPROM" in m for m in log)
