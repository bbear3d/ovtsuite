# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Tab bars whose close button is always drawn.

A ``QTabBar`` made closable gets its close buttons from the platform style.
The macOS style draws them only while the pointer is over the tab (and not at
all in some themes), and the tabs here paint their own shape and label, so on
macOS the "x" was simply never there. :class:`CloseTabBar` puts its own small
button on every tab instead, drawn from the palette so it reads in both
themes, a little dim at rest and bright with a soft round behind it under the
pointer. Clicking it emits ``tabCloseRequested`` like the style's own button,
so nothing that listens for a close has to change.

Use it in place of ``setTabsClosable(True)``: the bar is not "closable" in
Qt's sense (that would add the style's button as well)."""

from __future__ import annotations

from PySide6 import QtCore, QtGui, QtWidgets

#: the button's side, in pixels
SIZE = 16


class CloseButton(QtWidgets.QAbstractButton):
    """A small "x" for a tab. Drawn here, not by the style."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(SIZE, SIZE)
        self.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.setCursor(QtCore.Qt.CursorShape.ArrowCursor)
        self.setToolTip("Close tab")
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_Hover, True)

    def sizeHint(self):
        return QtCore.QSize(SIZE, SIZE)

    def paintEvent(self, _ev):
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        text = self.palette().color(QtGui.QPalette.ColorRole.WindowText)
        hot = self.underMouse() or self.isDown()
        if hot:
            bg = QtGui.QColor(text)
            bg.setAlpha(60 if self.isDown() else 38)
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(bg)
            p.drawEllipse(QtCore.QRectF(0.5, 0.5, SIZE - 1, SIZE - 1))
        fg = QtGui.QColor(text)
        fg.setAlpha(255 if hot else 150)
        pen = QtGui.QPen(fg, 1.4)
        pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        m = 5.0                                   # the cross's inset
        p.drawLine(QtCore.QPointF(m, m), QtCore.QPointF(SIZE - m, SIZE - m))
        p.drawLine(QtCore.QPointF(SIZE - m, m), QtCore.QPointF(m, SIZE - m))
        p.end()


class CloseTabBar(QtWidgets.QTabBar):
    """A tab bar with a close button on every tab (see the module docstring)."""

    def tabInserted(self, index: int):
        super().tabInserted(index)
        btn = CloseButton(self)
        btn.clicked.connect(lambda _checked=False, b=btn: self._close_clicked(b))
        self.setTabButton(index, QtWidgets.QTabBar.ButtonPosition.RightSide, btn)

    def _close_clicked(self, btn):
        """Close the tab the button sits on (tabs move, so ask the bar)."""
        for i in range(self.count()):
            if self.tabButton(i, QtWidgets.QTabBar.ButtonPosition.RightSide) is btn:
                self.tabCloseRequested.emit(i)
                return


def _exec_menu(menu, pos):
    """Run ``menu`` at ``pos`` and return the action chosen (a seam for tests)."""
    return menu.exec(pos)


class ClosableTabs(CloseTabBar):
    """The window's file tabs: the close button, and a right-click menu with
    "Close tab" on the tab under the pointer. Subclass and draw as needed."""

    def contextMenuEvent(self, ev):
        i = self.tabAt(ev.pos())
        if i < 0:
            return
        menu = QtWidgets.QMenu(self)
        close = menu.addAction("Close tab")
        if _exec_menu(menu, ev.globalPos()) is close:
            self.tabCloseRequested.emit(i)
