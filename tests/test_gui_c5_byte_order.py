# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Audi C5 chip file byte order: remembered from the last EEPROM chip read
opened here (ovtsuite.gui_project), defaulted to on Export / the "change
encryption key" tool, Shift the one-off override. Offscreen Qt, guarded
like test_gui_flasher_entry.py: any failure to import Qt is a skip.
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

from ovtsuite import branding, gui_project as gp  # noqa: E402


@pytest.fixture(autouse=True)
def _own_settings(isolated_qsettings):
    """Whatever this remembers goes to a file of the test's own, not the
    real settings (conftest)."""


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def test_nothing_remembered_yet_defaults_to_the_files_own(app):
    assert gp.c5_remembered_byte_order() is None
    assert gp.c5_byte_order_swapped(0xAAAA, shift_held=False) is False
    assert gp.c5_byte_order_swapped(0x5555, shift_held=False) is False


def test_a_remembered_order_is_the_default_regardless_of_the_files_own(app):
    QtCore.QSettings(*branding.QSETTINGS).setValue(
        gp.C5_BYTE_ORDER_SETTING, 0xAAAA)
    assert gp.c5_remembered_byte_order() == 0xAAAA
    # the file already matches: no swap needed
    assert gp.c5_byte_order_swapped(0xAAAA, shift_held=False) is False
    # the file is the other way round: swap to reach the remembered one
    assert gp.c5_byte_order_swapped(0x5555, shift_held=False) is True


def test_shift_overrides_the_default_without_changing_what_is_remembered(app):
    QtCore.QSettings(*branding.QSETTINGS).setValue(
        gp.C5_BYTE_ORDER_SETTING, 0xAAAA)
    assert gp.c5_byte_order_swapped(0xAAAA, shift_held=True) is True
    assert gp.c5_byte_order_swapped(0x5555, shift_held=True) is False
    assert gp.c5_remembered_byte_order() == 0xAAAA   # unchanged


def test_a_bad_or_foreign_stored_value_is_ignored(app):
    QtCore.QSettings(*branding.QSETTINGS).setValue(
        gp.C5_BYTE_ORDER_SETTING, "nonsense")
    assert gp.c5_remembered_byte_order() is None
