# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The flasher's "Override binary detection (expert use only)" option.

Without it a write refuses a file that is not recognisably an image of the
selected unit; with it the write goes on (the checksums, which cannot be
corrected on an unrecognised image, are left as they are). The file size is
still checked. Offscreen Qt, guarded like test_fix_flasher.py.
"""
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6 import QtCore, QtWidgets
except ImportError as exc:
    pytest.skip("PySide6 is not usable here: %s" % exc, allow_module_level=True)

from ovtsuite.flash import detect_override, gui_flash, image  # noqa: E402

pytestmark = pytest.mark.slow


@pytest.fixture(autouse=True)
def _own_settings(isolated_qsettings):
    """Remembered dialog settings go to the test's own file (conftest)."""


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class _Window(QtWidgets.QWidget):
    _eeprom = None

    def __init__(self, primary=None):
        super().__init__()
        self.primary = primary


def _primary(platform, data):
    return types.SimpleNamespace(platform=platform, is_edc15=False,
                                 binfile=types.SimpleNamespace(data=bytearray(data)),
                                 correct_program_area=False)


def _dialog(ecu, data):
    d = gui_flash.FlashDialog(_Window(_primary(ecu.lower(), data)))
    d.ecu_box.setCurrentText(ecu)
    return d


class _NoChecksum:
    """A checksum provider that recognises nothing: it cannot correct."""

    def is_supported(self, raw):
        return False

    def correct(self, raw, **kw):
        raise AssertionError("an unrecognised image must not be 'corrected'")

    def verify(self, raw, **kw):
        raise AssertionError("not reached")


@pytest.fixture
def no_checksums(monkeypatch):
    monkeypatch.setattr(gui_flash._registry, "checksum", lambda pid, *a, **k: _NoChecksum())


BLANK_EDC16 = b"\xff" * 0x80000          # 512 KB, no calibration marker
BLANK_EDC15 = b"\xff" * 0x80000


# ---- the option itself (global: Tools > Options > Flasher) --------------------

@pytest.fixture
def override_on(monkeypatch):
    monkeypatch.setattr(detect_override, "enabled", lambda: True)


def test_option_is_global_and_off_by_default(app):
    from ovtsuite import options
    o = options.BY_KEY[detect_override.KEY]
    assert o.default is False and o.page == options.FLASHER and o.kind == "bool"
    assert "expert use only" in o.label.lower() and "brick" in o.warning.lower()
    assert detect_override.enabled() is False


def test_flasher_has_no_per_dialog_control_and_edc16_advanced_is_empty(app):
    d = gui_flash.FlashDialog(_Window(None))
    assert not hasattr(d, "override_detect_chk")
    d.ecu_box.setCurrentText("EDC16")
    assert not d.adv_toggle.isEnabled()                 # nothing in Advanced


@pytest.mark.parametrize("ecu,hit", [
    ("EDC16", True), ("EDC15", True), ("Climatronic", True), ("ZF6HP", True),
    (gui_flash.VDO_ECU, True),
    ("Cluster", False), ("ABS", False), ("Aisin TRx", False)])   # read-only: nothing to override
def test_option_reaches_every_unit_that_is_written(app, override_on, ecu, hit):
    d = gui_flash.FlashDialog(_Window(None))
    d.ecu_box.setCurrentText(ecu)
    assert d._detect_overridden() is hit
    assert detect_override.applies(ecu) is hit


def test_every_flasher_unit_is_accounted_for(app):
    d = gui_flash.FlashDialog(_Window(None))
    units = [d.ecu_box.itemText(i) for i in range(d.ecu_box.count())]
    for u in units:
        assert detect_override.applies(u) or u in detect_override.NO_CHECK, u


# ---- Climatronic, ZF6HP (TP 2.0): the "checksum cannot be corrected" question -----

class _Questions:
    def __init__(self, answer=False):
        self.texts, self.answer = [], answer

    def __call__(self, parent, title, text, *a, **k):
        self.texts.append(text)
        return (QtWidgets.QMessageBox.StandardButton.Yes if self.answer
                else QtWidgets.QMessageBox.StandardButton.No)


@pytest.mark.parametrize("on", [False, True])
def test_zf6hp_unreadable_checksum_question_is_skipped_by_the_override(
        app, monkeypatch, no_checksums, on):
    from ovtsuite.flash import zf6hp
    raw = bytes(zf6hp.IMAGE_SIZE)
    monkeypatch.setattr(detect_override, "enabled", lambda: on)
    q = _Questions(False)
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", q)
    d = _dialog("ZF6HP", raw)
    if on:
        assert d._prepare_write_image() == raw and not q.texts
    else:
        with pytest.raises(gui_flash._WriteCancelled):
            d._prepare_write_image()
        assert len(q.texts) == 1


def test_zf6hp_size_check_stays_under_the_override(app, override_on, no_checksums):
    d = _dialog("ZF6HP", b"\x00" * 0x1000)
    with pytest.raises(RuntimeError, match="at least"):
        d._prepare_write_image()


@pytest.mark.parametrize("on", [False, True])
def test_climatronic_unmapped_checksum_question_is_skipped_by_the_override(
        app, monkeypatch, on):
    monkeypatch.setattr(detect_override, "enabled", lambda: on)
    monkeypatch.setattr(gui_flash._registry, "for_platform", lambda pid: object())
    monkeypatch.setattr(gui_flash._registry, "checksum", lambda *a, **k: _NoChecksum())
    q = _Questions(False)
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", q)
    d = _dialog("Climatronic", b"")
    himg = types.SimpleNamespace(image=bytearray(16))
    if on:
        d._hvac_checksum_or_confirm(himg)
        assert not q.texts
    else:
        with pytest.raises(gui_flash._WriteCancelled):
            d._hvac_checksum_or_confirm(himg)
        assert len(q.texts) == 1


# ---- VDO cluster -------------------------------------------------------------------

@pytest.mark.parametrize("on", [False, True])
def test_vdo_file_that_is_not_a_cluster_eeprom(app, monkeypatch, on):
    monkeypatch.setattr(detect_override, "enabled", lambda: on)
    d = _dialog(gui_flash.VDO_ECU, b"\x12" * 512)
    d._window.primary.platform = "edc16"
    if on:
        data, prim = d._vdo_image()
        assert data == b"\x12" * 512
    else:
        with pytest.raises(RuntimeError, match="not a VDO cluster EEPROM"):
            d._vdo_image()


class _FakeCluster:
    """Stands in for the connected cluster: unknown type, takes any write."""
    last = None

    def __init__(self, link, log=None, is_stop=None, fast=False):
        self.c5 = False
        self.info = types.SimpleNamespace(software_version="", ident="fake")
        self.written = []
        _FakeCluster.last = self

    def open_for_eeprom(self): pass
    def dump(self, a, n): return b"\xff" * n
    def start_keep_alive(self): raise AssertionError("not asked about the type")
    def _check_stop(self): pass
    def _write_block(self, a, data): self.written.append(a); return True
    def reset(self): return True
    def end(self): pass


def test_vdo_write_unrecognised_file_and_type_mismatch(monkeypatch):
    from ovtsuite.flash import vdo_cluster as vc
    monkeypatch.setattr(vc, "VdoCluster", _FakeCluster)
    unknown = b"\x12" * 512                       # not a recognised cluster EEPROM
    with pytest.raises(vc.ClusterError, match="not a recognised"):
        vc.write_cluster(None, unknown)
    with pytest.raises(vc.ClusterError, match="a cluster EEPROM image is"):
        vc.write_cluster(None, b"\x12" * 100, override_detect=True)   # the size stays checked
    rep = vc.write_cluster(None, unknown, verify=False, override_detect=True)
    assert rep.size == 512 and len(_FakeCluster.last.written) == 512 // vc.BLOCK
    assert not rep.cancelled


# ---- EDC16 -------------------------------------------------------------------

def test_edc16_unrecognised_file_is_refused_by_default(app):
    d = _dialog("EDC16", BLANK_EDC16)
    with pytest.raises(image.ImageError, match="recognizable EDC16"):
        d._prepare_write_image()


def test_edc16_override_writes_the_unrecognised_file_as_it_is(app, no_checksums, override_on):
    d = _dialog("EDC16", BLANK_EDC16)
    out = d._prepare_write_image()
    assert len(out) == image.FULL_SIZE                       # placed in the 2 MB flash
    assert out[image.CAL_START:] == BLANK_EDC16              # untouched
    assert out[:image.CAL_START] == b"\xff" * image.CAL_START


def test_edc16_override_still_checks_the_size(app, no_checksums, override_on):
    d = _dialog("EDC16", b"\xff" * 0x1000)
    with pytest.raises(image.ImageError, match="512 KB, 1 MB or 2 MB"):
        d._prepare_write_image()


def test_normalize_recognize_flag():
    with pytest.raises(image.ImageError):
        image.normalize(BLANK_EDC16)
    assert len(image.normalize(BLANK_EDC16, recognize=False)) == image.FULL_SIZE
    with pytest.raises(image.ImageError):
        image.normalize(b"\xff" * 100, recognize=False)


# ---- EDC15 -------------------------------------------------------------------

def test_edc15_unrecognised_file_is_refused_by_default(app, no_checksums):
    d = _dialog("EDC15", BLANK_EDC15)
    with pytest.raises(RuntimeError, match="isn't recognized as an EDC15"):
        d._prepare_write_image()


def test_edc15_override_writes_it_without_correcting(app, no_checksums, override_on):
    d = _dialog("EDC15", BLANK_EDC15)
    assert d._prepare_write_image() == BLANK_EDC15


def test_edc15_override_still_checks_the_size(app, no_checksums, override_on):
    d = _dialog("EDC15", b"\xff" * 0x40000)
    with pytest.raises(RuntimeError, match="must be 512 KB"):
        d._prepare_write_image()


# ---- the confirmation says so ------------------------------------------------

class _Worker(QtCore.QObject):
    stage = QtCore.Signal(str)
    percent = QtCore.Signal(int)
    finished_ok = QtCore.Signal(object)
    failed = QtCore.Signal(str)
    vdo_mismatch = QtCore.Signal(str, str, str)
    last = None

    def __init__(self, op, ecu, port, speed, **kw):
        super().__init__()
        self.args = dict(op=op, ecu=ecu, port=port, **kw)
        _Worker.last = self

    def start(self):
        pass


@pytest.mark.parametrize("on", [False, True])
def test_write_confirmation_warns_when_overridden(app, monkeypatch, no_checksums, on):
    monkeypatch.setattr(detect_override, "enabled", lambda: on)
    _Worker.last = None
    monkeypatch.setattr(gui_flash, "_Worker", _Worker)
    d = _dialog("EDC16", BLANK_EDC16)
    d.port_box.blockSignals(True)
    d.port_box.clear()
    d.port_box.addItem("dummy", "dummy-port")
    d.port_box.blockSignals(False)
    texts = []

    def ask(parent, title, text, *a, **k):
        texts.append(text)
        return QtWidgets.QMessageBox.StandardButton.Yes
    errors = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", ask)
    monkeypatch.setattr(QtWidgets.QMessageBox, "critical",
                        lambda parent, title, text, *a, **k: errors.append(text))
    d._start("write")
    if not on:
        assert errors and "recognizable EDC16" in errors[0]
        assert _Worker.last is None                          # nothing was started
        return
    assert not errors
    assert len(texts) == 1 and "BINARY DETECTION IS OVERRIDDEN" in texts[0]
    assert _Worker.last is not None and _Worker.last.args["op"] == "write"
    assert len(_Worker.last.args["image"]) == image.FULL_SIZE


# ---- the CAN transport is labelled "CAN-Bus", naming no interface ------------

def test_can_transport_is_labelled_can_bus(app):
    d = gui_flash.FlashDialog(_Window(None))
    labels = [d.transport_box.itemText(i) for i in range(d.transport_box.count())]
    assert labels[:2] == ["K-line", "CAN-Bus"]       # the BDM-100 is a third transport
    assert d.transport_box.itemData(1) == "can"      # what is stored and compared
    assert not any(w in " ".join(labels) for w in ("J2534", "OpenPort", "Openport"))


def test_sniffer_names_the_bus_not_the_interface(app):
    from ovtsuite.sniff import gui_sniff as S
    d = S.SnifferDialog()
    try:
        assert "J2534" not in d.windowTitle()
        assert [d.src_box.itemText(i) for i in range(d.src_box.count())] == [
            "Interface", "Serial K-line tap"]
        d._add_source()
        kinds = [d._rows[-1].kind_box.itemText(i)
                 for i in range(d._rows[-1].kind_box.count())]
        assert kinds[0] == "CAN-Bus" and not any("J2534" in k for k in kinds)
    finally:
        d.close()
