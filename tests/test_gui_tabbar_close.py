# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The tabs draw their own close buttons (the macOS style draws none), and a
right-click on a file tab offers Close tab."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6 import QtCore, QtWidgets
except ImportError as exc:                              # no Qt, or no GL libs
    pytest.skip("PySide6 is not usable here: %s" % exc, allow_module_level=True)

from ovtsuite import gui_tabs as T  # noqa: E402

RIGHT = QtWidgets.QTabBar.ButtonPosition.RightSide


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def _bar(app, cls=T.ClosableTabs, n=3):
    bar = cls()
    bar.setExpanding(False)
    bar.resize(600, 40)
    for i in range(n):
        bar.addTab("tab %d" % i)
    bar.show()
    return bar


def test_every_tab_has_its_own_close_button_and_the_style_adds_none(app):
    bar = _bar(app)
    assert not bar.tabsClosable()
    for i in range(bar.count()):
        b = bar.tabButton(i, RIGHT)
        assert isinstance(b, T.CloseButton) and b.isVisible()
        assert bar.tabButton(i, QtWidgets.QTabBar.ButtonPosition.LeftSide) is None


def test_a_click_closes_the_tab_the_button_is_on_even_after_tabs_moved(app):
    bar = _bar(app)
    got = []
    bar.tabCloseRequested.connect(got.append)
    bar.moveTab(0, 2)                     # "tab 0" is now last
    bar.tabButton(2, RIGHT).click()
    bar.tabButton(0, RIGHT).click()
    assert got == [2, 0]
    assert bar.tabText(2) == "tab 0"


def test_a_tab_added_later_gets_a_button_too(app):
    bar = _bar(app, n=1)
    bar.insertTab(0, "new")
    assert all(isinstance(bar.tabButton(i, RIGHT), T.CloseButton) for i in range(2))


def test_the_main_window_bars_use_it(app):
    from ovtsuite import gui
    assert issubclass(gui.TabBar, T.ClosableTabs)
    assert issubclass(gui.TableTabBar, T.CloseTabBar)
    assert not issubclass(gui.TableTabBar, T.ClosableTabs)    # it has its own menu


def test_the_button_is_painted(app):
    bar = _bar(app, n=1)
    img = bar.tabButton(0, RIGHT).grab().toImage()
    pal = bar.palette().color(bar.foregroundRole())
    dark = sum(1 for x in range(img.width()) for y in range(img.height())
               if img.pixelColor(x, y).alpha() > 0)
    assert dark > 0
    assert pal is not None


def test_right_click_offers_close_tab(app, monkeypatch):
    bar = _bar(app)
    got, shown = [], []
    bar.tabCloseRequested.connect(got.append)

    def fake_exec(menu, _pos):
        shown.append([x.text() for x in menu.actions()])
        return menu.actions()[0]

    monkeypatch.setattr(T, "_exec_menu", fake_exec)
    pos = bar.tabRect(1).center()
    ev = type("E", (), {"pos": lambda s: pos, "globalPos": lambda s: bar.mapToGlobal(pos)})()
    bar.contextMenuEvent(ev)
    assert shown == [["Close tab"]] and got == [1]
    gap = QtCore.QPoint(bar.width() - 1, bar.height() - 1)       # no tab there
    ev2 = type("E", (), {"pos": lambda s: gap, "globalPos": lambda s: bar.mapToGlobal(gap)})()
    bar.contextMenuEvent(ev2)
    assert len(shown) == 1
