# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""A message box opens in the middle of the window it belongs to, also when
its text is long enough to wrap after it was first placed."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6 import QtCore, QtWidgets
except ImportError as exc:                              # no Qt, or no GL libs
    pytest.skip("PySide6 is not usable here: %s" % exc, allow_module_level=True)

from ovtsuite import gui_msgcenter as M  # noqa: E402

pytestmark = pytest.mark.slow

LONG = ("Save it first, so the version written is in the project's history "
        "(and marked as flashed)? Writing without saving sends the changes as "
        "they are on screen.")


@pytest.fixture(scope="module")
def app():
    a = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    M.install(a)
    return a


def _shown_center(app, parent):
    box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Icon.Question, "Write",
                                "X has unsaved changes.",
                                QtWidgets.QMessageBox.StandardButton.Cancel, parent)
    box.setInformativeText(LONG)
    seen = []

    def look():
        app.processEvents()
        seen.append(box.frameGeometry().center())
        box.close()
    QtCore.QTimer.singleShot(200, look)
    box.exec()
    return seen[0]


def test_a_box_opens_over_its_parent_window(app):
    win = QtWidgets.QMainWindow()
    win.setGeometry(0, 0, 790, 560)
    win.show()
    dlg = QtWidgets.QDialog(win)
    dlg.setGeometry(60, 60, 500, 400)
    dlg.show()
    app.processEvents()
    for parent in (win, dlg):
        c = _shown_center(app, parent)
        want = parent.window().frameGeometry().center()
        assert abs(c.x() - want.x()) <= 3 and abs(c.y() - want.y()) <= 3
    dlg.close()
    win.close()


def test_install_is_idempotent(app):
    M.install(app)
    M.install(app)


def test_center_moves_a_misplaced_box_to_the_middle_of_its_parent(app):
    win = QtWidgets.QMainWindow()
    win.setGeometry(0, 0, 790, 560)
    win.show()
    box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Icon.Information, "Done",
                                "Finished.", QtWidgets.QMessageBox.StandardButton.Ok, win)
    box.show()
    app.processEvents()
    box.move(5, 5)                              # where the unwrapped width put it
    app.processEvents()
    M.center(box)
    want = win.frameGeometry().center()
    got = box.frameGeometry().center()
    assert abs(got.x() - want.x()) <= 3 and abs(got.y() - want.y()) <= 3
    box.close()
    win.close()
