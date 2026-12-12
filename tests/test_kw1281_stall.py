# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""KW1281 over a host that stalls.

A K-line module wants each byte of a block answered within about 50 ms. An
interface behind a busy USB stack now and then holds a transfer for 60-150 ms,
and then the module (a VDO cluster on the bench) either starts the block it was
sending over from its length byte, or drops the block the tester was sending.
:class:`ovtsuite.flash.kwp.Kw1281` has to ride both out; the Diag session worker
has to reopen a session that is lost anyway, and a prompt that waits on the user
has to keep the session going."""
import os
import queue
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from mock_kw1281 import Link, MockKw1281Module  # noqa: E402

from ovtsuite.diag import defs as D
from ovtsuite.diag import link as L
from ovtsuite.diag.session import ModuleSession
from ovtsuite.flash import kwp as K
from ovtsuite.flash.transport import KLineError, KLineTimeout


class StallingModule(MockKw1281Module):
    """A module that reacts to a stall the way the bench cluster does."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.restart_at = []         # indexes of its own block's bytes whose complement draws a restart
        self.late_at = None          # index of the tester's block byte that arrives late (a real pause)
        self.late_every_time = False
        self.late_fired = 0
        self.bad_end = False

    def _byte(self, b):
        if self._out_block is not None and self.restart_at and self._out_idx == self.restart_at[0]:
            assert b == (~self._out_block[self._out_idx]) & 0xFF
            self.restart_at.pop(0)
            self._out_idx = 0                       # the block again, from its length byte
            self.rx.append(self._out_block[0])
            return True
        if self._out_block is None and self.late_at is not None:
            n = len(self._in_block) if self._in_block is not None else 0
            if n == self.late_at and (self.late_every_time or not self.late_fired) and b != 0x03:
                self.late_fired += 1
                time.sleep(0.06)                    # the host's stall; the module drops the block on it
        if self.bad_end and self._out_block is not None and self._out_idx == len(self._out_block) - 1:
            super()._byte(b)
            self.rx[-1] = 0x55                      # ... and the block ends in something else
            self.bad_end = False
            return True
        return super()._byte(b)

    def reset_input_buffer(self):
        self._in_block = None                       # it gave up the half block it had
        super().reset_input_buffer()


def _resolver():
    return D.Resolver(D.load_packs([D.bundled_dir()], "bundled"))


def _session(ecu, log=None):
    res = _resolver()
    row = res.module_address("17", None)
    sess = ModuleSession(L.Link(Link(ecu), [], "kline"), row, res, log, generation="C6")
    sess.connect()
    return sess


@pytest.fixture(autouse=True)
def _quick(monkeypatch):
    monkeypatch.setattr(K, "LATE_QUIET_S", 0.01)


def _clean_group(addr="17"):
    sess = _session(StallingModule(address=0x17))
    cells = sess.kw1281.read_group(1).cells
    sess.close()
    return [(c.fid, c.a, c.b) for c in cells]


# --------------------------------------------------------------- receiving
@pytest.mark.parametrize("idx", range(0, 14))
def test_a_block_the_module_started_over_is_read_from_its_new_start(idx):
    """The group-1 reply is 15 bytes long (length, counter, title, 12 data) and its end byte is not
    answered: a late complement at any of those draws a restart."""
    want = _clean_group()
    ecu = StallingModule(address=0x17)
    sess = _session(ecu)
    ecu.restart_at = [idx]
    got = sess.kw1281.read_group(1)
    assert [(c.fid, c.a, c.b) for c in got.cells] == want
    assert sess.kw.restarts == 1
    # the dialog is still in step
    sess.keepalive()
    again = sess.kw1281.read_group(1)
    assert [(c.fid, c.a, c.b) for c in again.cells] == want
    assert sess.kw.restarts == 1


def test_a_block_started_over_twice_is_read_from_the_last_start():
    """The bytes read are all kept, so the last start in them is the one the module is on."""
    want = _clean_group()
    ecu = StallingModule(address=0x17)
    sess = _session(ecu)
    ecu.restart_at = [3, 6]
    got = sess.kw1281.read_group(1)
    assert [(c.fid, c.a, c.b) for c in got.cells] == want
    assert sess.kw.restarts == 1
    sess.keepalive()


def test_a_block_that_does_not_frame_and_did_not_restart_still_fails():
    """No restart to find: the error stays, so a bad line is not read as a good block."""
    ecu = StallingModule(address=0x17)
    sess = _session(ecu)
    ecu.bad_end = True
    with pytest.raises(K.KLineFraming, match="block end 0x55"):
        sess.kw1281.read_group(1)
    assert sess.kw.restarts == 0


def test_the_restart_search_wants_the_length_byte_and_this_blocks_counter():
    hist = [[15, True], [11, True], [0xE7, True], [7, True], [100, True], [15, True], [11, True], [0xE7, True]]
    assert K._restart_index(hist, 0, 11) == 5
    assert K._restart_index(hist[:5], 0, 11) is None                  # no second start
    assert K._restart_index([[15, True], [11, True], [0xE7, True], [15, False]], 0, 11) == 3
    assert K._restart_index([[15, True], [11, True], [0xE7, True], [9, False]], 0, 11) is None
    assert K._restart_index([[15, True]], 0, 11) is None


# ----------------------------------------------------------------- sending
@pytest.mark.parametrize("late", [1, 2, 3])
def test_a_block_sent_with_a_late_byte_is_sent_again_whole(late):
    want = _clean_group()
    ecu = StallingModule(address=0x17)
    sess = _session(ecu)
    ecu.late_at = late
    before = len(ecu.log)
    got = sess.kw1281.read_group(1)
    assert [(c.fid, c.a, c.b) for c in got.cells] == want
    assert sess.kw.late_sends == 1
    # one request carried out, not two
    assert [t for t, _b in ecu.log[before:]] == [0x29]


def test_a_late_byte_is_not_a_reason_to_send_a_write_twice():
    """The module never saw the dropped block to its end, so the second send is the only one it carries out."""
    ecu = StallingModule(address=0x17)
    sess = _session(ecu)
    sess.kw1281.login(ecu.login_code, 12345)
    ecu.late_at = 4
    before = len(ecu.log)
    assert sess.kw1281.write_eeprom(0x10, b"\x01\x02\x03\x04")
    assert sess.kw.late_sends == 1
    assert [t for t, _b in ecu.log[before:]].count(0x1A) == 1
    assert ecu.wrote == [(0x10, b"\x01\x02\x03\x04")]


def test_the_resends_are_bounded():
    ecu = StallingModule(address=0x17)
    sess = _session(ecu)
    ecu.late_at, ecu.late_every_time = 2, True
    got = sess.kw1281.read_group(1)             # the last try goes out unguarded, slow as it is
    assert got.cells
    assert sess.kw.late_sends == K.LATE_RESENDS


def test_a_slow_module_is_not_mistaken_for_a_stall():
    """The gap that counts is relative to this session's own pace."""
    kw = K.Kw1281(None)
    kw._cycle = 0.060
    assert not kw._is_late(0.150)
    assert kw._is_late(0.300)
    kw._cycle = 0.002
    assert not kw._is_late(0.030)               # not under the 40 ms floor
    assert kw._is_late(0.060)
    kw._cycle = None
    assert not kw._is_late(5.0)                 # no pace known yet: nothing to hold it against


def test_the_pace_is_not_moved_far_by_one_stall():
    kw = K.Kw1281(None)
    for _ in range(20):
        kw._learn_cycle(0.015)
    kw._learn_cycle(0.5)
    assert kw._cycle < 0.018


# ------------------------------------------------------------ the Diag worker
def _app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6 import QtWidgets
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def test_a_prompt_that_waits_keeps_the_session_going():
    _app()
    from ovtsuite.diag.gui_procedure import GuiPrompter
    p = GuiPrompter()
    sent = []
    p.keepalive, p.keepalive_s = lambda: sent.append(time.monotonic()), 0.02
    out = []
    t = threading.Thread(target=lambda: out.append(p.confirm("Go on?")))
    t.start()
    time.sleep(0.25)
    assert t.is_alive()
    p.answer(True)
    t.join(2)
    assert out == [True]
    assert len(sent) >= 5
    gaps = [b - a for a, b in zip(sent, sent[1:])]
    assert max(gaps) < 0.12


def test_a_prompt_without_a_session_hook_waits_as_before():
    _app()
    from ovtsuite.diag.gui_procedure import GuiPrompter
    p = GuiPrompter()
    out = []
    t = threading.Thread(target=lambda: out.append(p.confirm("Go on?")))
    t.start()
    time.sleep(0.1)
    p.answer(False)
    t.join(2)
    assert out == [False]


def test_a_failing_keepalive_is_dropped_and_the_wait_goes_on():
    _app()
    from ovtsuite.diag.gui_procedure import GuiPrompter
    p = GuiPrompter()
    calls = []

    def dead():
        calls.append(1)
        raise KLineError("gone")
    p.keepalive, p.keepalive_s = dead, 0.01
    out = []
    t = threading.Thread(target=lambda: out.append(p.confirm("Go on?")))
    t.start()
    time.sleep(0.15)
    p.answer(True)
    t.join(2)
    assert out == [True] and calls == [1]


class _Collector:
    def __init__(self, live):
        from PySide6 import QtCore
        self.results, self.failed, self.logs, self.gone = queue.Queue(), queue.Queue(), [], queue.Queue()
        d = QtCore.Qt.ConnectionType.DirectConnection
        live.result.connect(lambda op, p: self.results.put((op, p)), d)
        live.failed.connect(lambda op, m: self.failed.put((op, m)), d)
        live.log.connect(self.logs.append, d)
        live.disconnected.connect(self.gone.put, d)


def _live(monkeypatch, ecu, idle=0.03):
    _app()
    from ovtsuite.diag import gui_diag as G
    res = _resolver()
    row = res.module_address("17", None)
    monkeypatch.setattr(G.L, "open_link", lambda *a, **k: L.Link(Link(ecu), [], "kline"))
    monkeypatch.setitem(G.KEEPALIVE_S, "kw1281", idle)
    live = G.LiveSession(L.Interface("x", "x", "serial"), "kline", row, res, "C6", 500000)
    c = _Collector(live)
    live.start()
    return live, c


def _drop(ecu):
    """The module ends the session (its own timeout)."""
    ecu.mode = "idle"
    ecu.rx.clear()


def test_a_session_the_module_ended_is_reopened_and_a_read_asked_again(monkeypatch):
    ecu = StallingModule(address=0x17)
    live, c = _live(monkeypatch, ecu, idle=30)
    try:
        time.sleep(0.5)
        live.logged_in = True
        _drop(ecu)
        live.post("faults", lambda s: s.read_faults())
        op, faults = c.results.get(timeout=20)
        assert op == "faults" and [f.code for f in faults] == [1314]
        assert any("open again" in m for m in c.logs)
        assert live.logged_in is False
        assert c.failed.empty() and c.gone.empty()
    finally:
        live.stop()
        live.wait(5000)


def test_a_write_the_drop_interrupted_is_reported_not_repeated(monkeypatch):
    ecu = StallingModule(address=0x17)
    live, c = _live(monkeypatch, ecu, idle=30)
    try:
        time.sleep(0.5)
        _drop(ecu)
        ran = []

        def write(s):
            ran.append(1)
            return s.kw1281.write_eeprom(0, b"\x01")
        live.post("write", write)
        op, msg = c.failed.get(timeout=20)
        assert op == "write" and "reopened" in msg
        assert len(ran) == 1
        # and the session works again
        live.post("faults", lambda s: s.read_faults())
        assert c.results.get(timeout=10)[0] == "faults"
    finally:
        live.stop()
        live.wait(5000)


def test_an_idle_session_that_dropped_is_reopened_by_the_keepalive(monkeypatch):
    ecu = StallingModule(address=0x17)
    live, c = _live(monkeypatch, ecu)
    try:
        time.sleep(0.4)
        _drop(ecu)
        deadline = time.time() + 15
        while time.time() < deadline and not any("open again" in m for m in c.logs):
            time.sleep(0.05)
        assert any("open again" in m for m in c.logs)
        assert c.gone.empty()
        live.post("faults", lambda s: s.read_faults())
        assert c.results.get(timeout=10)[0] == "faults"
    finally:
        live.stop()
        live.wait(5000)


def test_a_stop_is_not_a_drop(monkeypatch):
    ecu = StallingModule(address=0x17)
    live, c = _live(monkeypatch, ecu)
    time.sleep(0.3)
    live.stop()
    live.wait(5000)
    assert c.gone.get(timeout=5) == ""
    assert not any("open again" in m for m in c.logs)
