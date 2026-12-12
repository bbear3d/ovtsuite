# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Message boxes open centred over the window they belong to.

A ``QMessageBox`` with an informative or long text is placed using the width
it has *before* its text wraps, then shrinks to the wrapped width keeping that
top-left corner: it comes up left of centre (seen on macOS, over the flasher
and over its completion messages). One application-wide filter puts every
message box -- the static ``information()`` / ``question()`` calls included --
back in the middle of its parent's window once it has its final size, or of
the active window, or of the screen it is on.
"""
from __future__ import annotations

from typing import Optional

from PySide6 import QtCore, QtGui, QtWidgets


def target_center(box) -> Optional[QtCore.QPoint]:
    """Where the middle of ``box`` should go: the window of its parent,
    else the active window, else its screen."""
    for w in (box.parentWidget(), QtWidgets.QApplication.activeWindow()):
        if w is not None:
            top = w.window()
            if top is not box and top.isVisible() and not top.isMinimized():
                return top.frameGeometry().center()
    scr = box.screen() or QtGui.QGuiApplication.primaryScreen()
    return scr.availableGeometry().center() if scr is not None else None


def center(box) -> None:
    """Move ``box`` so its middle is the target's, kept on its screen."""
    if not box.isVisible():
        return
    want = target_center(box)
    if want is None:
        return
    frame = box.frameGeometry()
    frame.moveCenter(want)
    scr = QtGui.QGuiApplication.screenAt(want) or box.screen()
    if scr is not None:
        avail = scr.availableGeometry()
        x = min(max(frame.left(), avail.left()),
                max(avail.right() - frame.width() + 1, avail.left()))
        y = min(max(frame.top(), avail.top()),
                max(avail.bottom() - frame.height() + 1, avail.top()))
        frame.moveTopLeft(QtCore.QPoint(x, y))
    box.move(frame.topLeft())


def _again(box) -> None:
    try:
        center(box)
    except RuntimeError:                        # closed and deleted meanwhile
        pass


class _Filter(QtCore.QObject):
    def eventFilter(self, obj, event):          # noqa: N802 (Qt name)
        if (event.type() == QtCore.QEvent.Type.Show
                and isinstance(obj, QtWidgets.QMessageBox) and obj.isWindow()):
            # once the layout has its final size, not before
            QtCore.QTimer.singleShot(0, lambda b=obj: _again(b))
        return False


_filter: Optional[_Filter] = None


def install(app) -> None:
    """Idempotent."""
    global _filter
    if _filter is None:
        _filter = _Filter(app)
        app.installEventFilter(_filter)
