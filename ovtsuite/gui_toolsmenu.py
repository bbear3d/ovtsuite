# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Tools menu: only the tools the active tab can use.

A tool that works on the tab (``needs_file`` / ``enabled_when`` in
``MainWindow._act``) and is disabled for it -- another platform's editor, a
module's own tool (:mod:`ovtsuite.gui_modtools`), a tool that needs the
module's maps, anything with no file open -- is hidden while the menu is
open, and a sub-menu goes when none of its items is left. Window-wide tools
(the flasher, the logger, Modules...) always show, and so does a disabled
sub-menu.

Only the menu hides them: the actions stay visible elsewhere (a toolbar
button greys out rather than disappearing as tabs change), and are made
visible again as the menu closes.
"""

from PySide6 import QtCore, QtGui


def _tab_actions(win) -> set:
    return set(getattr(win, "_needs_file", [])) | {
        a for a, _c in getattr(win, "_conditional", [])}


def _hide(menu, tab, hidden) -> bool:
    """Hide ``menu``'s disabled tab tools (into ``hidden``); True when
    something in it is still shown."""
    shown = False
    for a in menu.actions():
        if a.isSeparator() or not a.isVisible():
            continue
        sub = a.menu()
        if sub is not None:
            if not a.isEnabled():
                shown = True                # disabled: says why
            elif _hide(sub, tab, hidden):
                shown = True
            else:
                a.setVisible(False)
                hidden.append(a)
        elif a in tab and not a.isEnabled():
            a.setVisible(False)
            hidden.append(a)
        else:
            shown = True
    return shown


def _show(win):
    _restore(win)
    win._refresh_enabled()                  # the tab's state as it is now
    _hide(win.tools_menu, _tab_actions(win), win.__dict__["_tools_hidden"])


def _restore(win):
    for a in win.__dict__.pop("_tools_hidden", []):
        try:
            a.setVisible(True)
        except RuntimeError:                # gone with its window
            pass
    win.__dict__["_tools_hidden"] = []


def _place(win):
    """Put the open menu back under its title.

    The menu bar picks the position from the menu's size *before*
    ``aboutToShow``, every tool still in it. On a short screen that fits
    neither below nor above the bar, so Qt opens it beside the title -- and it
    stays there once the other tabs' tools are hidden and it is short."""
    try:
        m, bar = win.tools_menu, win.menuBar()
        if not m.isVisible() or bar.activeAction() is not m.menuAction():
            return                      # closed again, or not opened by the bar
        title = bar.actionGeometry(m.menuAction())
        left = bar.mapToGlobal(title.bottomLeft())
        right = bar.mapToGlobal(title.bottomRight())
        screen = (QtGui.QGuiApplication.screenAt(left)
                  or bar.screen()).availableGeometry()
        top = left.y() + 1
        if top + m.height() - 1 > screen.bottom():
            return                      # really too tall: Qt's place stands
        x = (right.x() - m.width() + 1
             if bar.layoutDirection() == QtCore.Qt.RightToLeft else left.x())
        x = max(screen.left(), min(x, screen.right() - m.width() + 1))
        m.move(x, top)
    except RuntimeError:                # gone with its window
        pass


def install(win) -> None:
    """Follow the active tab whenever the Tools menu opens."""
    m = win.tools_menu

    def opening():
        _show(win)
        QtCore.QTimer.singleShot(0, lambda: _place(win))  # once Qt has placed it

    m.aboutToShow.connect(opening)
    m.aboutToHide.connect(lambda: _restore(win))


__all__ = ["install"]
