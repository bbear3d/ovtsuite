# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The flasher's VDO cluster memory/NEC-ROM tools (ovtsuite.flash.gui_vdo_mem):
the Advanced buttons exist, show only for the VDO cluster, and the address/
length prompt parses hex input the way EDC16's RAM-probe prompt does.

Offscreen Qt, guarded like test_gui_flasher_entry.py: any failure to import
Qt is a skip.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6 import QtCore, QtWidgets
except ImportError as exc:
    pytest.skip("PySide6 is not usable here: %s" % exc, allow_module_level=True)

from ovtsuite.flash import gui_flash, gui_vdo_mem, standalone  # noqa: E402


@pytest.fixture(autouse=True)
def _own_settings(isolated_qsettings):
    """Whatever this module's windows and dialogs remember goes to a file
    of the test's own, not the real settings (conftest)."""


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, app):
    QtCore.QSettings.setPath(QtCore.QSettings.Format.NativeFormat,
                             QtCore.QSettings.Scope.UserScope, str(tmp_path))
    QtCore.QSettings.setPath(QtCore.QSettings.Format.IniFormat,
                             QtCore.QSettings.Scope.UserScope, str(tmp_path))
    yield


def _dialog(app):
    d = gui_flash.FlashDialog(standalone.StandaloneFlashHost())
    d.show()
    return d


def _mock_input(monkeypatch, text, ok=True):
    """_prepare_range's QInputDialog.getText would otherwise pop a real
    modal and hang offscreen; stand in for the user's typed text."""
    monkeypatch.setattr(QtWidgets.QInputDialog, "getText",
                        staticmethod(lambda *a, **k: (text, ok)))


def test_buttons_visible_only_for_vdo_cluster_in_advanced(app):
    d = _dialog(app)
    try:
        d.ecu_box.setCurrentText(gui_flash.VDO_ECU)
        d.adv_toggle.setChecked(True)
        for attr in gui_vdo_mem.WIDGETS:
            assert getattr(d, attr).isVisibleTo(d), attr
        d.ecu_box.setCurrentText("EDC16")
        for attr in gui_vdo_mem.WIDGETS:
            assert not getattr(d, attr).isVisibleTo(d), attr
    finally:
        d.close()


def test_buttons_disabled_while_a_job_runs(app):
    d = _dialog(app)
    try:
        d.ecu_box.setCurrentText(gui_flash.VDO_ECU)
        d.adv_toggle.setChecked(True)
        d._busy(True)
        for attr in gui_vdo_mem.WIDGETS:
            assert not getattr(d, attr).isEnabled(), attr
        d._busy(False)
        for attr in gui_vdo_mem.WIDGETS:
            assert getattr(d, attr).isEnabled(), attr
    finally:
        d.close()


def test_prepare_range_parses_hex_start_and_length(app, monkeypatch):
    d = _dialog(app)
    try:
        d.ecu_box.setCurrentText(gui_flash.VDO_ECU)
        _mock_input(monkeypatch, "2000 10000")
        opts = gui_vdo_mem._prepare_range(
            d, "t", "p", "2000 10000", addr_mask=0xFFFFFF)
        assert opts == {"start": 0x2000, "length": 0x10000}
    finally:
        d.close()


def test_prepare_range_default_length_is_bounded(app, monkeypatch):
    """Leaving the length off never falls back to the whole 24-bit space."""
    d = _dialog(app)
    try:
        d.ecu_box.setCurrentText(gui_flash.VDO_ECU)
        _mock_input(monkeypatch, "2000")
        opts = gui_vdo_mem._prepare_range(
            d, "t", "p", "2000", addr_mask=0xFFFFFF)
        assert opts == {"start": 0x2000, "length": 0x10000}
    finally:
        d.close()


def test_prepare_range_honours_limit(app, monkeypatch):
    d = _dialog(app)
    try:
        d.ecu_box.setCurrentText(gui_flash.VDO_ECU)
        # starts near the end of the upper bank: the default length would
        # overshoot 0x10000, so it is capped to what is left
        _mock_input(monkeypatch, "FF00")
        opts = gui_vdo_mem._prepare_range(
            d, "t", "p", "FF00", addr_mask=0xFFFF, limit=0x10000)
        assert opts == {"start": 0xFF00, "length": 0x100}
    finally:
        d.close()


def test_prepare_range_rejects_bad_hex(app, monkeypatch):
    d = _dialog(app)
    try:
        d.ecu_box.setCurrentText(gui_flash.VDO_ECU)
        monkeypatch.setattr(QtWidgets.QMessageBox, "warning",
                            lambda *a, **k: QtWidgets.QMessageBox.StandardButton.Ok)
        _mock_input(monkeypatch, "not hex")
        opts = gui_vdo_mem._prepare_range(
            d, "t", "p", "not hex", addr_mask=0xFFFFFF)
        assert opts is None
    finally:
        d.close()


def test_prepare_range_rejects_overflow_past_limit(app, monkeypatch):
    d = _dialog(app)
    try:
        d.ecu_box.setCurrentText(gui_flash.VDO_ECU)
        monkeypatch.setattr(QtWidgets.QMessageBox, "warning",
                            lambda *a, **k: QtWidgets.QMessageBox.StandardButton.Ok)
        _mock_input(monkeypatch, "FF00 200")
        opts = gui_vdo_mem._prepare_range(
            d, "t", "p", "FF00 200", addr_mask=0xFFFF, limit=0x10000)
        assert opts is None
    finally:
        d.close()


def test_prepare_range_cancelled_returns_none(app, monkeypatch):
    d = _dialog(app)
    try:
        d.ecu_box.setCurrentText(gui_flash.VDO_ECU)
        _mock_input(monkeypatch, "2000 10000", ok=False)
        opts = gui_vdo_mem._prepare_range(
            d, "t", "p", "2000 10000", addr_mask=0xFFFFFF)
        assert opts is None
    finally:
        d.close()


def test_prepare_refuses_for_a_non_vdo_ecu(app, monkeypatch):
    d = _dialog(app)
    try:
        d.ecu_box.setCurrentText("EDC16")
        monkeypatch.setattr(QtWidgets.QMessageBox, "warning",
                            lambda *a, **k: QtWidgets.QMessageBox.StandardButton.Ok)
        assert gui_vdo_mem.prepare(d, "vdo_mem_read") is None
    finally:
        d.close()
