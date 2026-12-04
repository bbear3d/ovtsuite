# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The module explorer window of OVT Diag: read-only probing of the connected
KWP2000 module (:mod:`ovtsuite.diag.explorer`), for a module nothing is
defined for. Qt only.

The sweeps run on the module's own session thread (``LiveSession.post``) so
the keep-alive and the other functions share the link properly; each answer
arrives through a signal and lands in the table. Nothing here can send a
service that is not a read: the engine behind it refuses every other one.

The table follows the suite's table standard (:mod:`ovtsuite.gui_cellmarks`):
alternating rows, the shared delegate so a selected cell stays legible with
and without focus in either theme. It has no comparison, so no orange outline.
"""
from __future__ import annotations

from typing import Callable, Optional

from PySide6 import QtCore, QtGui, QtWidgets

from .. import gui_cellmarks as CM
from .explorer import READ_SERVICES, Row, caps_of

Qt = QtCore.Qt

#: the sweeps the window offers: (button text, Explorer method, tooltip)
SWEEPS = (
    ("Identification options", "ident_options",
     "readEcuIdentification (1A) options 80-9F: which identification records the module serves"),
    ("Local identifiers", "local_ids",
     "readDataByLocalIdentifier (21) 00-FF: the measuring groups the module serves (256 requests; it stops "
     "after three unanswered ones)"),
    ("Data identifiers", "data_ids", "readDataByIdentifier (22) for the identifiers VAG modules serve"),
    ("Fault requests", "fault_forms", "Which fault read requests (18 with each status form, 13, 17) the module takes"),
    ("Service support", "services", "One harmless read of each read service: which the module has"),
)

COLUMNS = ("Request", "Result", "Detail", "Text")
OUTCOME_TEXT = {"positive": "answers", "negative": "refused", "none": "no answer", "unexpected": "unexpected"}


class ExplorerDialog(QtWidgets.QDialog):
    """Open on a live session. ``save(addr, caps)`` -- if given -- is called by
    *Save to my pack* with the module's address and the compact record of what
    answered (:func:`ovtsuite.diag.explorer.caps_of`)."""

    rowFound = QtCore.Signal(object)
    sweepFinished = QtCore.Signal(str, object)

    def __init__(self, live, parent=None, save: Optional[Callable[[str, dict], None]] = None):
        super().__init__(parent)
        self.live = live
        self._save = save
        self._rows: list = []
        self._busy = False
        self._stop = False
        self.setObjectName("ExplorerDialog")
        self.setWindowTitle("Module explorer - %s %s" % (live.addr, (live.row or {}).get("name", "")))
        self.resize(760, 520)
        lay = QtWidgets.QVBoxLayout(self)
        note = QtWidgets.QLabel(
            "Read-only. The explorer sends only read requests (%s) -- never a session, reset, fault clear, "
            "security access, write, actuator or routine request -- so it is safe on a module nothing is "
            "defined for. What answers can be kept in your local pack."
            % ", ".join("%02X" % s for s in sorted(READ_SERVICES)))
        note.setWordWrap(True)
        note.setStyleSheet("color: palette(placeholder-text);")
        lay.addWidget(note)
        bar = QtWidgets.QHBoxLayout()
        self.buttons = {}
        for text, method, tip in SWEEPS:
            b = QtWidgets.QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(lambda _=False, m=method: self.run(m))
            bar.addWidget(b)
            self.buttons[method] = b
        self.all_btn = QtWidgets.QPushButton("Run all")
        self.all_btn.setToolTip("Every sweep in turn (a minute or two)")
        self.all_btn.clicked.connect(lambda: self.run("run_all"))
        bar.addWidget(self.all_btn)
        lay.addLayout(bar)
        self.table = QtWidgets.QTableWidget(0, len(COLUMNS))
        self.table.setObjectName("explorerTable")
        self.table.setHorizontalHeaderLabels(list(COLUMNS))
        self.table.setAlternatingRowColors(True)                # the suite's table standard (gui_cellmarks)
        self.table.setItemDelegate(CM.CellDelegate(self.table))
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        hh = self.table.horizontalHeader()
        hh.setStretchLastSection(True)
        for col, w in ((0, 180), (1, 90), (2, 260)):
            hh.setSectionResizeMode(col, QtWidgets.QHeaderView.ResizeMode.Interactive)
            self.table.setColumnWidth(col, w)
        CM.install_clipboard(self.table)
        lay.addWidget(self.table, 1)
        foot = QtWidgets.QHBoxLayout()
        self.status = QtWidgets.QLabel("Pick a sweep.")
        self.status.setStyleSheet("color: palette(placeholder-text);")
        foot.addWidget(self.status, 1)
        self.stop_btn = QtWidgets.QPushButton("Stop")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self._stop_clicked)
        foot.addWidget(self.stop_btn)
        self.clear_btn = QtWidgets.QPushButton("Clear")
        self.clear_btn.clicked.connect(self.clear)
        foot.addWidget(self.clear_btn)
        self.save_btn = QtWidgets.QPushButton("Save to my pack")
        self.save_btn.setToolTip("Keep what answered on this module's row of your local pack, with the rest of "
                                 "what OVT Diag learned about how to reach it")
        self.save_btn.clicked.connect(self._save_clicked)
        self.save_btn.setEnabled(False)
        self.save_btn.setVisible(save is not None)
        foot.addWidget(self.save_btn)
        self.close_btn = QtWidgets.QPushButton("Close")
        self.close_btn.clicked.connect(self.close)
        foot.addWidget(self.close_btn)
        lay.addLayout(foot)
        self.rowFound.connect(self._add_row)
        self.sweepFinished.connect(self._finished)
        live.failed.connect(self._failed)

    # --------------------------------------------------------------- running
    def run(self, method: str):
        """Start one sweep (or ``run_all``) on the module's session thread."""
        if self._busy:
            return
        sess_alive = getattr(self.live, "sess", None) is not None
        if not sess_alive:
            self.status.setText("The module is not connected.")
            return
        self._busy, self._stop = True, False
        self._set_busy(True)
        self.status.setText("Running %s..." % method.replace("_", " "))
        emit = self.rowFound.emit
        stop = lambda: self._stop                                  # noqa: E731

        def job(sess):
            ex = sess.explorer(on_row=emit, is_stop=stop)
            getattr(ex, method)()
            self.sweepFinished.emit(method, (ex.asked, ex.stopped))
            return None

        self.live.post("explore", job)

    def _set_busy(self, busy: bool):
        for b in list(self.buttons.values()) + [self.all_btn]:
            b.setEnabled(not busy)
        self.stop_btn.setEnabled(busy)
        self.clear_btn.setEnabled(not busy)

    def _stop_clicked(self):
        self._stop = True
        self.status.setText("Stopping...")

    def _failed(self, op: str, msg: str):
        if op != "explore" or not self._busy:
            return
        self._busy = False
        self._set_busy(False)
        self.status.setText("The sweep failed: %s" % msg)

    def _finished(self, method: str, result):
        asked, stopped = result
        self._busy = False
        self._set_busy(False)
        self.status.setText("%s: %d request%s sent, %d row%s%s" % (
            method.replace("_", " "), asked, "" if asked == 1 else "s", self.table.rowCount(),
            "" if self.table.rowCount() == 1 else "s", " (stopped)" if stopped else ""))
        self.save_btn.setEnabled(bool(self._rows))

    # ------------------------------------------------------------------ rows
    def _add_row(self, row: Row):
        self._rows.append(row)
        r = self.table.rowCount()
        self.table.insertRow(r)
        if row.kind == "note":
            cells = (row.label, "", row.text, "")
        else:
            cells = (row.label, OUTCOME_TEXT.get(row.outcome, row.outcome), row.detail, row.text)
        for c, text in enumerate(cells):
            it = QtWidgets.QTableWidgetItem(text)
            it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.table.setItem(r, c, it)
        self.table.scrollToBottom()

    def clear(self):
        self._rows.clear()
        self.table.setRowCount(0)
        self.save_btn.setEnabled(False)
        self.status.setText("Pick a sweep.")

    def rows(self) -> list:
        return list(self._rows)

    def caps(self) -> dict:
        return caps_of(self._rows)

    def _save_clicked(self):
        caps = self.caps()
        if not caps or self._save is None:
            return
        try:
            self._save(self.live.addr, caps)
        except Exception as ex:                                    # noqa: BLE001
            self.status.setText("Could not save: %s" % ex)
            return
        self.status.setText("Saved to your local pack: %s" % ", ".join(sorted(caps)))

    def closeEvent(self, ev):
        self._stop = True
        try:
            self.live.failed.disconnect(self._failed)
        except Exception:
            pass
        super().closeEvent(ev)


__all__ = ["ExplorerDialog", "SWEEPS"]
