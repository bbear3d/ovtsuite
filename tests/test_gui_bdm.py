# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The flasher's BDM transport: the dialog's controls, the block picker, and a whole
read and write job against a simulated ECU."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6 import QtCore, QtWidgets
except ImportError as exc:
    pytest.skip("PySide6 is not usable here: %s" % exc, allow_module_level=True)

from test_bdm100_write import ChipSim, _image  # noqa: E402

from ovtsuite.flash import bdm100_devices as D  # noqa: E402
from ovtsuite.flash import bdm100_job as J  # noqa: E402
from ovtsuite.flash import gui_bdm  # noqa: E402
from ovtsuite.flash import gui_edc16_blocks as P  # noqa: E402
from ovtsuite.flash import gui_flash  # noqa: E402

pytestmark = pytest.mark.slow


@pytest.fixture(autouse=True)
def _own_settings(isolated_qsettings):
    """Remembered picks and ports go to a file of the test's own (conftest)."""


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class _Window(QtWidgets.QWidget):
    _eeprom = None

    def __init__(self, primary=None):
        super().__init__()
        self.primary = primary
        self.loaded = []
        self.moved = []

    def load_from_image(self, data, name, took=None, moved=None):
        self.loaded.append((bytes(data), name))
        self.moved.append(moved)


def _dialog(monkeypatch, state=D.READY):
    dev = D.BdmDevice(state)
    monkeypatch.setattr(D, "list_devices", lambda: [(dev, dev.label)])
    monkeypatch.setattr(D, "scan", lambda: dev)
    d = gui_flash.FlashDialog(_Window())
    d.transport_box.setCurrentIndex(d.transport_box.findData("bdm"))
    # the port list is filled by a thread: put the device in directly
    d.port_box.clear()
    d.port_box.addItem(dev.label, dev)
    return d, dev


def _wait(cond, ms=20000):
    loop = QtCore.QEventLoop()
    t = QtCore.QTimer()
    t.setInterval(20)
    t.timeout.connect(lambda: loop.quit() if cond() else None)
    t.start()
    QtCore.QTimer.singleShot(ms, loop.quit)
    loop.exec()
    t.stop()
    return cond()


# ------------------------------------------------------------ the dialog

def test_bdm_is_a_third_transport(app, monkeypatch):
    d, _dev = _dialog(monkeypatch)
    assert [d.transport_box.itemData(i) for i in range(d.transport_box.count())][-1] == "bdm"
    assert d._transport_kind() == "bdm"


def test_bdm_fixes_the_ecu_and_hides_what_a_diagnostic_line_has(app, monkeypatch):
    d, _dev = _dialog(monkeypatch)
    gui_bdm.sync(d)
    assert d._ecu() == "EDC16" and not d.ecu_box.isEnabled()
    assert d.pair_btn.isHidden()
    assert not d.fast_disable_chk.isVisible() and not d.staged_chk.isVisible()


def test_leaving_bdm_gives_the_controls_back(app, monkeypatch):
    d, _dev = _dialog(monkeypatch)
    gui_bdm.sync(d)
    d.transport_box.setCurrentIndex(d.transport_box.findData("kline"))
    assert d.ecu_box.isEnabled() and not d.bdm_install_btn.isVisibleTo(d)


def test_the_install_button_shows_only_when_a_driver_is_needed(app, monkeypatch):
    if os.name != "nt":
        pytest.skip("the driver button is Windows only")
    d, _dev = _dialog(monkeypatch, D.NEEDS_DRIVER)
    gui_bdm.on_port(d)
    assert d.bdm_install_btn.isVisibleTo(d) and d.bdm_warn_lbl.isVisibleTo(d)
    d2, _ = _dialog(monkeypatch, D.READY)
    gui_bdm.on_port(d2)
    assert not d2.bdm_install_btn.isVisibleTo(d2) and not d2.bdm_warn_lbl.isVisibleTo(d2)


def test_a_missing_permission_is_explained_not_installed(app, monkeypatch):
    d, _dev = _dialog(monkeypatch, D.NO_ACCESS)
    gui_bdm.on_port(d)
    assert d.bdm_warn_lbl.isVisibleTo(d) and not d.bdm_install_btn.isVisibleTo(d)


# --------------------------------------------------------------- the picker

def _picker(bdm_on, mode=P.READ):
    return P.BlockPickDialog(None, mode, bdm_on, P.initial(mode, bdm_on, True), True)


def test_the_bdm_picker_lists_the_blocks_in_order(app):
    d = _picker(dict.fromkeys(J.ORDER, True))
    assert list(d.order) == list(J.ORDER)
    assert set(d.picked()) <= set(J.ORDER)


def test_a_u34_cannot_pick_the_internal_flash_or_its_config(app):
    on = J.available(J.B.TARGETS[0x35300000])
    d = _picker(on)
    for key in ("mpc", "config"):
        assert not d.chks[key].isEnabled() and not d.chks[key].isChecked()
    assert d.chks["eeprom"].isEnabled()


def test_ticking_boot_does_not_tick_program_and_calibration_over_bdm(app):
    d = _picker(dict.fromkeys(J.ORDER, True), P.WRITE)
    for k in d.chks.values():
        k.setChecked(False)
    d.chks["boot"].setChecked(True)
    assert d.picked() == ["boot"]


def test_bdm_picks_are_remembered_apart_from_the_diagnostic_ones(app):
    P.remember(P.READ, ["eeprom"], True)
    assert P.remembered(P.READ, True) == ["eeprom"]
    assert P.remembered(P.READ, False) != ["eeprom"]


# ------------------------------------------------------------- whole jobs

class _Wired:
    """The simulated link, calling the session's trace hook as the USB link does."""

    def __init__(self, sim, session):
        self._sim, self._session = sim, session

    def __getattr__(self, name):
        return getattr(self._sim, name)

    def write(self, data):
        if self._session.trace:
            self._session.trace("OUT", data)
        return self._sim.write(data)

    def read(self, n, *a, **k):
        out = self._sim.read(n, *a, **k)
        if self._session.trace:
            self._session.trace("IN", out)
        return out


class _FakeSession(J.Session):
    """A session over a simulated ECU."""

    def __init__(self, sim):
        super().__init__(link_factory=lambda: _Wired(sim, self), settle=0)


def _run(dlg, op, picks=None, answers=True):
    """Press ``op`` and wait for the worker to be done."""
    box = QtWidgets.QMessageBox
    yes = box.StandardButton.Yes if answers else box.StandardButton.No
    from unittest import mock
    with mock.patch.object(box, "question", return_value=yes), \
            mock.patch.object(box, "information"), mock.patch.object(box, "warning"), \
            mock.patch.object(box, "critical"), \
            mock.patch.object(P, "_ask", lambda d: True):
        gui_bdm.start(dlg, op)
        return _wait(lambda: getattr(dlg, "_worker", None) is None or dlg._worker.isFinished())


def test_read_calibration_reaches_a_project(app, monkeypatch):
    ext = _image(0x200000, 41)
    sim = ChipSim(ext=ext)
    d, _dev = _dialog(monkeypatch)
    d._bdm_session = _FakeSession(sim)
    monkeypatch.setattr(gui_bdm, "connect", lambda dlg, s, op='': s.open())
    assert _run(d, "read")
    assert _wait(lambda: d._worker.isFinished())
    QtWidgets.QApplication.processEvents()
    assert not d._bdm_session.is_open                  # the ECU is let go
    assert "Read complete" in d.stage.text()


def test_the_options_trace_gets_the_wire_and_the_status_lines(app, monkeypatch, tmp_path):
    from ovtsuite.flash import flashtrace
    path = tmp_path / "flash-trace.txt"
    monkeypatch.setattr(flashtrace, "settings",
                        lambda: {"on": True, "file": str(path), "max_mb": 5, "keep": 1})
    sim = ChipSim(ext=_image(0x200000, 44))
    d, _dev = _dialog(monkeypatch)
    d._bdm_session = _FakeSession(sim)
    assert _run(d, "read")
    assert _wait(lambda: d._worker.isFinished())
    QtWidgets.QApplication.processEvents()
    text = path.read_text()
    assert "EDC16 read (BDM)" in text and "finished OK" in text and "==== end" in text
    assert " kraw-tx 0#" in text and " kraw 0#" in text            # bytes out and in
    assert "Connected to an EDC16U31" in text


def test_no_trace_file_when_the_option_is_off(app, monkeypatch, tmp_path):
    from ovtsuite.flash import flashtrace
    monkeypatch.setattr(flashtrace, "settings",
                        lambda: {"on": False, "file": str(tmp_path / "t.txt"), "max_mb": 5, "keep": 1})
    d, _dev = _dialog(monkeypatch)
    d._bdm_session = _FakeSession(ChipSim())
    assert _run(d, "read")
    assert not (tmp_path / "t.txt").exists()


def test_read_full_hands_over_the_picked_blocks_as_one_set(app, monkeypatch):
    ext = _image(0x200000, 42)
    ee = _image(4096, 43)
    sim = ChipSim(ext=ext, eeprom=ee)
    d, _dev = _dialog(monkeypatch)
    d._bdm_session = _FakeSession(sim)
    monkeypatch.setattr(gui_bdm, "connect", lambda dlg, s, op='': s.open())
    monkeypatch.setattr(P, "pick", lambda *a, **k: ["cal", "eeprom"])
    handed = []
    monkeypatch.setattr(d, "_hand_over", lambda fn, *a: handed.append(fn))
    assert _run(d, "read_program_full")
    assert _wait(lambda: handed)
    from ovtsuite import edc16_container as C
    data = d._window.loaded
    assert handed and not data                       # the loader runs on the hand-over
    handed[0]()
    cont = C.Edc16Container.from_bytes(d._window.loaded[0][0])
    assert cont.external()[0x180000:] == ext[0x180000:]
    assert cont.eeprom() == ee and not cont.has(C.BLOCK_MPC)
    assert d._window.moved == [0x80000 + 4096]       # what was read, not the padded 2 MB image


def test_cancelling_the_picker_lets_the_ecu_go(app, monkeypatch):
    sim = ChipSim()
    d, _dev = _dialog(monkeypatch)
    d._bdm_session = _FakeSession(sim)
    monkeypatch.setattr(gui_bdm, "connect", lambda dlg, s, op='': s.open())
    monkeypatch.setattr(P, "pick", lambda *a, **k: None)
    _run(d, "read_program_full")
    assert not d._bdm_session.is_open and getattr(d, "_worker", None) is None


def test_nothing_is_offered_to_write_when_the_file_holds_nothing(app, monkeypatch):
    sim = ChipSim()
    d, _dev = _dialog(monkeypatch)
    d._bdm_session = _FakeSession(sim)
    monkeypatch.setattr(gui_bdm, "connect", lambda dlg, s, op='': s.open())
    asked = []
    monkeypatch.setattr(P, "pick", lambda *a, **k: asked.append(1))
    _run(d, "write_program")
    assert not asked and not d._bdm_session.is_open


def test_connecting_returns_the_ecu_and_closing_the_box_is_not_a_cancel(app, monkeypatch):
    d, _dev = _dialog(monkeypatch)
    sess = _FakeSession(ChipSim())
    t = gui_bdm.connect(d, sess)
    assert t is not None and t.name == "EDC16U31" and sess.is_open
    sess.close()


def test_a_connect_that_fails_says_why_and_leaves_nothing_open(app, monkeypatch):
    from unittest import mock
    sim = ChipSim()
    sim.flash_id = 0x1234
    d, _dev = _dialog(monkeypatch)
    sess = _FakeSession(sim)
    with mock.patch.object(QtWidgets.QMessageBox, "warning") as w:
        assert gui_bdm.connect(d, sess) is None
    assert w.called and not sess.is_open


def test_a_blank_config_row_can_still_be_written(app, monkeypatch):
    from ovtsuite import edc16_container as C
    from ovtsuite.flash import bdm100 as B
    cont = C.Edc16Container()
    img = bytearray(bytes([0xFF]) * 0x81000)                     # the row is blank
    img[0x4000:0x4100] = bytes(range(256))
    cont.add(C.BLOCK_MPC, bytes(img))
    prim = type("P", (), {"_container": cont, "binfile": type("F", (), {"data": b""})()})()
    d, _dev = _dialog(monkeypatch)
    d._window.primary = prim
    on = gui_bdm.write_availability(d, B.TARGETS[0x36200000])
    assert on["config"] and on["mpc"]
    assert not gui_bdm.write_availability(d, B.TARGETS[0x35300000])["config"]


def test_a_missing_driver_prompts_and_declining_stops(app, monkeypatch):
    d, _dev = _dialog(monkeypatch, D.NEEDS_DRIVER)
    monkeypatch.setattr(gui_bdm, "connect", lambda *a: pytest.fail("connected without a driver"))
    from unittest import mock
    with mock.patch.object(QtWidgets.QMessageBox, "question",
                           return_value=QtWidgets.QMessageBox.StandardButton.No) as q:
        gui_bdm.start(d, "read")
    assert q.called and "driver" in q.call_args[0][1].lower()


def test_without_a_device_start_says_so(app, monkeypatch):
    d, _dev = _dialog(monkeypatch)
    d.port_box.clear()
    from unittest import mock
    with mock.patch.object(QtWidgets.QMessageBox, "warning") as w:
        gui_bdm.start(d, "read")
    assert w.called and "BDM-100" in w.call_args[0][2]
