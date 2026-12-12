# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Removing a log, patch or attachment from a project is a step in the undo
history of a tab of that project, like any edit: Undo (toolbar, Edit menu,
Ctrl+Z, the history drop-down) puts it back, Redo takes it out again. The
Project panel's "Removed ... Undo" bar and its menu entry take the same step
back.

The step is recorded on the tab in front when it belongs to the project, else
on the project's first open tab; with no tab open the bar and menu are all
there is."""
from __future__ import annotations

from PySide6 import QtCore

from .session import Command


class RemoveCommand(Command):
    """One removal as an undo step. It writes no bytes: undoing puts the
    items back in the project, redoing takes them out again."""

    def __init__(self, panel, doc, batch):
        names = [a.filename for _k, a, _d, _i in batch]
        what = names[0] if len(names) == 1 else "%d items" % len(names)
        super().__init__("Remove %s from the project" % what, [])
        self.panel, self.doc, self.batch = panel, doc, batch

    def apply(self, binfile):                       # redo
        self.doc.project.retake_batch(self.batch)
        self._shown(True)

    def revert(self, binfile):                      # undo
        self.doc.project.restore_batch(self.batch)
        self._shown(False)

    def merge(self, other):
        return False

    def _shown(self, removed):
        # after the undo / redo that called this has finished refreshing
        QtCore.QTimer.singleShot(0, lambda: self.panel.after_removal_step(
            self.doc, removed))


def _tab_for(win, doc):
    cur = getattr(win, "current", None)
    ref = getattr(cur, "project_ref", None)
    if ref is not None and ref.doc is doc:
        return cur
    tabs = doc.tabs(win)
    return tabs[0] if tabs else None


def record(panel, doc, batch):
    """Put the removal ``batch`` of ``doc``'s project into the undo history
    of one of its tabs. Returns the command, or None (no tab open)."""
    ws = _tab_for(panel.win, doc)
    session = getattr(ws, "primary", None) if ws is not None else None
    if session is None or getattr(session, "undo_stack", None) is None:
        return None
    cmd = RemoveCommand(panel, doc, batch)
    cmd.session = session
    session.undo_stack.push(cmd)
    try:
        from . import gui_undomenu as _gum
        _gum.sync(panel.win)
    except Exception:                               # noqa: BLE001
        pass
    return cmd


def take_back(cmd) -> bool:
    """The panel's own Undo for ``cmd``: through the history when it is the
    next step there (so Redo works), else the step is dropped from it. True
    when the items are back."""
    session = getattr(cmd, "session", None)
    stack = getattr(session, "undo_stack", None)
    if stack is None:
        return False
    if stack.top() is cmd:
        session.undo()
    else:
        stack.discard(cmd)
        cmd.doc.project.restore_batch(cmd.batch)
    try:
        from . import gui_undomenu as _gum
        _gum.sync(cmd.panel.win)
    except Exception:                               # noqa: BLE001
        pass
    return True
