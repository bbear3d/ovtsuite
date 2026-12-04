# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The flasher's standard window: one width for every unit, and every
standard button (Read, Write, the four extras, Cancel, Close) on one row.
Offscreen Qt, guarded like test_fix_flasher.py."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6 import QtCore, QtWidgets
except ImportError as exc:
    pytest.skip("PySide6 is not usable here: %s" % exc, allow_module_level=True)

from ovtsuite.flash import gui_flash  # noqa: E402
from ovtsuite.flash.standalone import StandaloneFlashHost  # noqa: E402

pytestmark = pytest.mark.slow

UNITS = ["EDC16", "EDC15", "Climatronic", "Cluster", gui_flash.VDO_ECU, "ABS",
         "ZF6HP", "Aisin TRx"]


@pytest.fixture(autouse=True)
def _own_settings(isolated_qsettings):
    """Nothing remembered from another run: the default size is the default."""


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class _Window(QtWidgets.QWidget):
    _eeprom = None
    primary = None


def _row_buttons(d):
    return (d.read_btn, d.write_btn, d.ee_read_btn, d.ee_write_btn,
            d.prog_readfull_btn, d.prog_arm_btn, d.backup_btn, d.restore_btn,
            d.cancel_btn, d.close_btn)


def test_the_standard_width_is_920():
    assert gui_flash.FlashDialog.STANDARD_WIDTH == 920


@pytest.mark.parametrize("ecu", UNITS)
def test_default_size_is_the_same_for_every_unit(app, ecu):
    sizes = set()
    d = gui_flash.FlashDialog(_Window())
    d.ecu_box.setCurrentText(ecu)
    sizes.add((d.width(), d.height()))
    for other in UNITS:
        d.ecu_box.setCurrentText(other)
        sizes.add((d.width(), d.height()))
    assert len(sizes) == 1
    assert d.width() == 920
    assert d.sizeHint().width() <= 920            # the row fits without growing it


@pytest.mark.parametrize("ecu", UNITS)
def test_the_buttons_do_not_wrap(app, ecu):
    d = gui_flash.FlashDialog(_Window())
    d.ecu_box.setCurrentText(ecu)
    d.show()
    app.processEvents()
    d.layout().activate()
    shown = [b for b in _row_buttons(d) if b.isVisibleTo(d)]
    assert shown
    ys = {b.mapTo(d, QtCore.QPoint(0, 0)).y() for b in shown}
    assert len(ys) == 1, "the buttons are on %d rows" % len(ys)
    for b in shown:                                # and all of them inside the window
        assert b.mapTo(d, b.rect().topRight()).x() <= d.width()
    d.close()


def test_every_extra_button_shares_the_read_write_row(app):
    d = gui_flash.FlashDialog(_Window())
    d.show()
    app.processEvents()
    top = lambda b: b.mapTo(d, QtCore.QPoint(0, 0)).y()      # noqa: E731
    d.ecu_box.setCurrentText("EDC15")
    assert all(top(b) == top(d.read_btn) for b in (
        d.write_btn, d.ee_read_btn, d.ee_write_btn, d.backup_btn, d.cancel_btn, d.close_btn))
    d.ecu_box.setCurrentText("EDC16")
    assert all(top(b) == top(d.read_btn) for b in (
        d.write_btn, d.prog_readfull_btn, d.prog_arm_btn, d.cancel_btn, d.close_btn))
    d.close()


def test_standalone_flasher_has_the_same_width(app):
    d = gui_flash.FlashDialog(StandaloneFlashHost(), "write")
    assert d.width() == 920
    d.close()


def test_a_larger_remembered_size_is_kept_but_never_a_smaller_one(app):
    from ovtsuite.flash import gui_dialogbase as base
    base.save_size(gui_flash.FlashDialog._SIZE_KEY, QtCore.QSize(1000, 700))
    assert gui_flash.FlashDialog(_Window()).width() == 1000
    base.save_size(gui_flash.FlashDialog._SIZE_KEY, QtCore.QSize(500, 300))
    assert gui_flash.FlashDialog(_Window()).width() == 920
