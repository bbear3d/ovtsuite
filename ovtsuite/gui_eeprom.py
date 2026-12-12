# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Tools > EEPROM editor: one editor for every ECU EEPROM a module knows.

The editor is the base app's; what an EEPROM holds is the module's. A module
that knows an EEPROM layout names it in its ``ModuleSpec.eeprom`` hook, which
returns a *layout* object (Bosch EDC15: ``ovtsuite.edc15.eeprom_layout``,
EDC16: ``ovtsuite.edc16.eeprom_layout``). The layout protocol, duck-typed:

``name``            "Bosch EDC16"
``size``            image size in bytes (512, 4096)
``flasher_ecu``     the flasher's ECU entry that writes it, or None
``fields``          objects with ``key name offset length kind note`` and
                    ``locations()`` (the primary copy first, then mirrors)
``identify(data)``  how sure it is that ``data`` is its layout: 0 (no) .. 2
                    (its own checksums agree); 1 = right size only
``get(data, f)``    the field's value as shown
``mirrors_agree(data, f)``
``apply(data, f, text)``  new bytes with the value written to every copy and
                    the checksums corrected (ValueError with the reason)
``checksum_text(data)``   one line on the checksum state
``actions``         ``[(label, tooltip, question, fn(data) -> bytes)]`` --
                    e.g. EDC15 Virginize, EDC16 Correct checksums
``immo_state(data)``  optional: "on", "off", or None (a state that is neither)
``immo_set(data, on)``  optional: new bytes with the immobiliser switched on
                    or off (every copy, checksums corrected). A layout with
                    both gets the **Immobiliser** On / Off radio buttons;
                    clicking the state already shown leaves the image alone
                    (unless the copies of its ``kind == "immo"`` field differ).

Comparison: ``versions=[(label, bytes, version id or None)]`` (built by
:mod:`ovtsuite.gui_eeprom_versions`: the original, then the newest few) are
what the **Compare with** box offers, besides "(none)" and another file;
``compare_id`` is the one it opens on (else the original), and picking a
version with an id calls ``on_compare(id)`` so the tab's comparison follows.
A version older than the list is chosen in the project panel. The comparison is a
second, read-only table beside the fields (same rows; selecting in one selects
in the other), an orange outline on every field that differs from it, and the
hex view marks the bytes that differ. It opens on the original.

The editor opens on an EEPROM the tab holds (an EEPROM tab, a paired EEPROM,
one stored in a .edc15 / .edc16 / .dim); it opens no files. A 512-byte image
is EDC15 and a 4 KB one EDC16 when their modules are installed; when two
layouts fit, the one whose checksums agree wins and the other stays one click
away (Layout).
"""

from __future__ import annotations

import os
from typing import List, Optional

from PySide6 import QtCore, QtGui, QtWidgets

from . import gui_cellmarks as _cm

#: changed in the editor, not applied yet (the app's pending yellow)
_CHANGED_BG = _cm.PENDING_BG
_CHANGED_FG = QtGui.QColor(20, 20, 20)
_MISMATCH_BG = QtGui.QColor(240, 150, 150)
FILTER = "EEPROM images (*.bin *.eep *.rom);;All files (*)"


def layouts() -> List[object]:
    """The EEPROM layouts of the installed modules."""
    from .modules import registry as _registry
    return [lay for _spec, lay in _registry.eeprom_layouts()]


def available() -> bool:
    return bool(layouts())


def layouts_for(data) -> List[object]:
    """The layouts ``data`` fits, the most likely first."""
    fits = []
    for lay in layouts():
        try:
            score = int(lay.identify(bytes(data)))
        except Exception:
            score = 0
        if score > 0:
            fits.append((score, lay))
    fits.sort(key=lambda t: -t[0])
    return [lay for _s, lay in fits]


def _icon():
    try:
        from .gui import app_icon
        return app_icon()
    except Exception:
        return QtGui.QIcon()


class EepromEditor(QtWidgets.QDialog):
    """The fields of the EEPROM (editable; mirrors and checksums follow), a
    hex view with the edited bytes marked, and Save / Save As / the layout's
    own actions / Write to ECU."""

    def __init__(self, parent, data, path=None, name=None, on_save=None,
                 layout=None, versions=None, compare_id=None, on_compare=None):
        super().__init__(parent)
        data = bytes(data)
        self._on_compare = on_compare
        self._versions = [(str(v[0]), bytes(v[1]), v[2] if len(v) > 2 else None)
                          for v in (versions or []) if len(v[1]) == len(data)]
        self._cmp = None                 # the bytes compared with, or None
        self._cmp_label = ""
        self._window = parent
        self._on_save = on_save          # held by a project / container: Save keeps it there
        self._after = None               # a flasher read to open once closed
        self.path = path
        self._name = name or (os.path.basename(path) if path else
                              "ECU EEPROM (unsaved)")
        cands = [layout] if layout is not None else layouts_for(data)
        if not cands:
            raise ValueError(self._no_layout_text(len(data)))
        self.layout = cands[0]
        self._cands = cands if layout is None else [layout]
        self.original = data
        self.data = data
        self._updating = False
        self.setWindowIcon(_icon())
        avail = QtGui.QGuiApplication.primaryScreen().availableGeometry() \
            if QtGui.QGuiApplication.primaryScreen() else QtCore.QRect(0, 0, 1280, 720)
        self.resize(min(940, avail.width() - 40), min(660, int(avail.height() * 0.85)))

        v = QtWidgets.QVBoxLayout(self)
        top = QtWidgets.QHBoxLayout()
        top.addWidget(QtWidgets.QLabel("Layout:"))
        self.layout_box = QtWidgets.QComboBox()
        for lay in self._cands:
            self.layout_box.addItem("%s (%d bytes)" % (lay.name, lay.size))
        self.layout_box.setEnabled(len(self._cands) > 1)
        self.layout_box.setToolTip("Which control unit's EEPROM this is -- chosen "
                                   "from its size and its own checksums")
        self.layout_box.currentIndexChanged.connect(self._layout_changed)
        top.addWidget(self.layout_box)
        top.addSpacing(16)
        top.addWidget(QtWidgets.QLabel("Compare with:"))
        self.cmp_box = QtWidgets.QComboBox()
        self.cmp_box.setMinimumWidth(240)
        self.cmp_box.setToolTip(
            "What the table on the right shows beside the fields: a saved "
            "version of this EEPROM, or another EEPROM file. Fields that "
            "differ are outlined in orange.")
        self._fill_cmp_box()
        self.cmp_box.currentIndexChanged.connect(self._cmp_picked)
        top.addWidget(self.cmp_box)
        top.addStretch(1)
        v.addLayout(top)

        self.immo_box = QtWidgets.QGroupBox("Immobiliser")
        ih = QtWidgets.QHBoxLayout(self.immo_box)
        self.immo_on = QtWidgets.QRadioButton("On")
        self.immo_off = QtWidgets.QRadioButton("Off")
        self.immo_on.setToolTip("Switch the immobiliser on (every copy; "
                                "checksums corrected)")
        self.immo_off.setToolTip("Switch the immobiliser off (every copy; "
                                 "checksums corrected)")
        self.immo_state_lbl = QtWidgets.QLabel()
        self.immo_state_lbl.setStyleSheet("color:gray")
        # "neither" (an unusual state) needs both unchecked, so the pair is
        # not auto-exclusive; a click sets the state and _populate re-ticks
        for rb in (self.immo_on, self.immo_off):
            rb.setAutoExclusive(False)
            rb.clicked.connect(self._immo_clicked)
            ih.addWidget(rb)
        ih.addWidget(self.immo_state_lbl)
        ih.addStretch(1)
        v.addWidget(self.immo_box)

        self.table = QtWidgets.QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Field", "Value", "Address", "Note"])
        self.table.setAlternatingRowColors(True)
        self.table.setItemDelegate(_cm.CellDelegate(self.table))
        self.table.verticalHeader().setVisible(False)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setDefaultSectionSize(22)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        # the value keeps a width of its own (a 17-character VIN shows whole);
        # the note takes what is left and gives way beside the comparison
        # (it is also in a tooltip)
        hdr.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Interactive)
        self.table.setColumnWidth(1, 190)
        hdr.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.Stretch)
        hdr.setMinimumSectionSize(110)
        # the comparison: the same rows, only its Value column shown
        self.cmp_table = QtWidgets.QTableWidget(0, 4)
        self.cmp_table.setHorizontalHeaderLabels(["Field", "Comparison", "", ""])
        for c in (0, 2, 3):
            self.cmp_table.setColumnHidden(c, True)
        self.cmp_table.setAlternatingRowColors(True)
        self.cmp_table.setItemDelegate(_cm.CellDelegate(self.cmp_table))
        self.cmp_table.setEditTriggers(
            QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.cmp_table.verticalHeader().setVisible(False)
        self.cmp_table.verticalHeader().setDefaultSectionSize(22)
        self.cmp_table.setWordWrap(False)
        self.cmp_table.horizontalHeader().setSectionResizeMode(
            1, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.cmp_table.setVerticalScrollBarPolicy(
            QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.table.verticalScrollBar().valueChanged.connect(
            self.cmp_table.verticalScrollBar().setValue)
        # the fields' horizontal bar takes room: the comparison keeps its rows
        # level with them by showing a bar of its own then
        self.table.horizontalScrollBar().rangeChanged.connect(
            lambda _lo, hi: self.cmp_table.setHorizontalScrollBarPolicy(
                QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOn if hi > 0
                else QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded))
        _cm.link_selection(self.table, self.cmp_table)
        self.table.currentCellChanged.connect(
            lambda r, c, *_: _cm.follow_current(self.cmp_table, r, c))
        tsplit = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        tsplit.addWidget(self.table)
        tsplit.addWidget(self.cmp_table)
        tsplit.setStretchFactor(0, 4)
        tsplit.setStretchFactor(1, 1)
        self.cmp_table.setVisible(False)
        split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical)
        split.addWidget(tsplit)
        self.hex = QtWidgets.QTextEdit()
        self.hex.setReadOnly(True)
        self.hex.setFont(QtGui.QFontDatabase.systemFont(
            QtGui.QFontDatabase.SystemFont.FixedFont))
        self.hex.setLineWrapMode(QtWidgets.QTextEdit.LineWrapMode.NoWrap)
        self.hex.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored,
                               QtWidgets.QSizePolicy.Policy.Expanding)
        split.addWidget(self.hex)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 2)
        v.addWidget(split, 1)

        self.status = QtWidgets.QLabel()
        self.status.setStyleSheet("color:gray")
        self.status.setWordWrap(True)
        self.status.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored,
                                  QtWidgets.QSizePolicy.Policy.Preferred)
        v.addWidget(self.status)

        btns = QtWidgets.QHBoxLayout()
        self.buttons = {}
        for text, slot, tip in (
                ("Apply", self.save, ""),
                ("Export...", self.save_as, "Write the image to a .bin file"),
                ("Revert", self.revert, "Undo every edit since it was opened")):
            b = QtWidgets.QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(slot)
            btns.addWidget(b)
            self.buttons[text] = b
        self.save_btn = self.buttons["Apply"]
        self._sync_save_btn()
        self._action_btns = []
        self._action_row = btns
        btns.addStretch(1)
        self.write_btn = QtWidgets.QPushButton("Write to ECU...")
        self.write_btn.clicked.connect(self.write_to_ecu)
        btns.addWidget(self.write_btn)
        close = QtWidgets.QPushButton("Close")
        close.clicked.connect(self.reject)
        btns.addWidget(close)
        v.addLayout(btns)

        self.table.itemChanged.connect(self._item_changed)
        self._build_layout()
        if self._versions:                       # the tab's choice, else the original
            at = next((k for k, v in enumerate(self._versions, start=1)
                       if compare_id and v[2] == compare_id), 1)
            self.cmp_box.setCurrentIndex(at)

    # ---- comparison -----------------------------------------------------
    def _fill_cmp_box(self):
        self.cmp_box.blockSignals(True)
        self.cmp_box.clear()
        self.cmp_box.addItem("(none)")
        for v in self._versions:
            self.cmp_box.addItem(v[0])
        self.cmp_box.addItem("Another file...")
        self.cmp_box.blockSignals(False)

    def set_comparison(self, label, data):
        """Compare with ``data`` (``label`` names it); ``None`` for no
        comparison. A different size is refused (ValueError)."""
        if data is not None and len(data) != len(self.data):
            raise ValueError("%s is %d bytes; this EEPROM is %d."
                             % (label, len(data), len(self.data)))
        self._cmp = None if data is None else bytes(data)
        self._cmp_label = label if data is not None else ""
        self._populate()
        # (once the window has its size: a hex view not laid out yet has no
        # scroll range)
        QtCore.QTimer.singleShot(0, self._show_first_difference)

    def _cmp_picked(self, i):
        n = len(self._versions)
        if i <= 0:
            self.set_comparison("", None)
        elif i <= n:
            label, d, cid = self._versions[i - 1]
            self.set_comparison(label, d)
            if cid and self._on_compare is not None:
                self._on_compare(cid)
        else:                                     # Another file...
            from . import recent as _recent
            path, _ = QtWidgets.QFileDialog.getOpenFileName(
                self, "Compare with an EEPROM file",
                _recent.get_last_dir("eeprom"), FILTER)
            got = None
            if path:
                try:
                    with open(path, "rb") as fh:
                        d = fh.read()
                    if len(d) != len(self.data):
                        raise ValueError("%s is %d bytes; this EEPROM is %d."
                                         % (os.path.basename(path), len(d),
                                            len(self.data)))
                    got = (os.path.basename(path), d, None)
                    _recent.set_last_dir(os.path.dirname(path), "eeprom")
                except (OSError, ValueError) as ex:
                    QtWidgets.QMessageBox.warning(self, "Compare", str(ex))
            if got is None:
                self._reselect_cmp()
                return
            self._versions.append(got)
            self._fill_cmp_box()
            self.cmp_box.blockSignals(True)
            self.cmp_box.setCurrentIndex(len(self._versions))
            self.cmp_box.blockSignals(False)
            self.set_comparison(got[0], got[1])

    def _reselect_cmp(self):
        """The box shows what is compared (after a refused file)."""
        idx = 0
        for k, (label, d, _cid) in enumerate(self._versions, start=1):
            if self._cmp is not None and d == self._cmp and label == self._cmp_label:
                idx = k
        self.cmp_box.blockSignals(True)
        self.cmp_box.setCurrentIndex(idx)
        self.cmp_box.blockSignals(False)

    def _differs_from_cmp(self, f) -> bool:
        return self._cmp is not None and any(
            self.data[o:o + n] != self._cmp[o:o + n] for o, n in _spans(f))

    # ---- layout ---------------------------------------------------------
    @staticmethod
    def _no_layout_text(n):
        names = ["%s (%d bytes)" % (lay.name, lay.size) for lay in layouts()]
        if not names:
            return ("No installed module knows an ECU EEPROM layout (the EDC15 "
                    "and EDC16 modules do).")
        return ("A %d-byte image is no EEPROM this editor knows: %s."
                % (n, ", ".join(names)))

    def _layout_changed(self, i):
        if 0 <= i < len(self._cands):
            self.layout = self._cands[i]
            self._build_layout()

    def _build_layout(self):
        lay = self.layout
        for b in self._action_btns:
            self._action_row.removeWidget(b)
            b.deleteLater()
        self._action_btns = []
        for i, (label, tip, question, fn) in enumerate(getattr(lay, "actions", ())):
            b = QtWidgets.QPushButton(label)
            b.setToolTip(tip)
            b.clicked.connect(lambda _c=False, l=label, q=question, f=fn:
                              self._run_action(l, q, f))
            self._action_row.insertWidget(4 + i, b)
            self._action_btns.append(b)
        self.write_btn.setVisible(bool(getattr(lay, "flasher_ecu", None)))
        self.immo_box.setVisible(hasattr(lay, "immo_state")
                                 and hasattr(lay, "immo_set"))
        self.table.setRowCount(len(lay.fields))
        self._populate()

    # ---- view -------------------------------------------------------------
    def _title(self):
        mod = " *" if self.data != self.original else ""
        self.setWindowTitle("EEPROM editor (%s) - %s%s"
                            % (self.layout.name, self._name, mod))

    def _populate(self):
        lay = self.layout
        self._updating = True
        try:
            for row, f in enumerate(lay.fields):
                try:
                    val = lay.get(self.data, f)
                    ok = lay.mirrors_agree(self.data, f)
                except Exception as ex:          # a field past this image's end
                    val, ok = "(unreadable: %s)" % ex, True
                name = QtWidgets.QTableWidgetItem(f.name)
                name.setFlags(_RO)
                self.table.setItem(row, 0, name)
                it = QtWidgets.QTableWidgetItem(str(val))
                it.setFlags(_RO | QtCore.Qt.ItemFlag.ItemIsEditable)
                if any(self.data[o:o + n] != self.original[o:o + n]
                       for o, n in _spans(f)):
                    _cm.mark_pending(it, self.table.font())
                if self._differs_from_cmp(f):
                    _cm.mark_differs(it)
                self.table.setItem(row, 1, it)
                self._cmp_row(row, f)
                locs = [o for o, _n in _spans(f)]
                addr = "0x%03X" % locs[0]
                if len(locs) > 1:
                    addr += " (+" + ", ".join("0x%03X" % m for m in locs[1:]) + ")"
                a = QtWidgets.QTableWidgetItem(addr)
                a.setFlags(_RO)
                if not ok:
                    a.setText(addr + "  copies differ")
                    a.setBackground(_MISMATCH_BG)
                    a.setForeground(_CHANGED_FG)
                self.table.setItem(row, 2, a)
                n = QtWidgets.QTableWidgetItem(f.note)
                n.setFlags(_RO)
                n.setToolTip(f.note)
                self.table.setItem(row, 3, n)
        finally:
            self._updating = False
        self._cmp_header()
        self._sync_immo()
        self._render_hex()
        self._title()
        nchg = sum(1 for a, b in zip(self.data, self.original) if a != b)
        try:
            cks = lay.checksum_text(self.data)
        except Exception as ex:
            cks = "checksums could not be checked (%s)" % ex
        vs = ""
        if self._cmp is not None:
            ndiff = sum(1 for a, b in zip(self.data, self._cmp) if a != b)
            vs = " %d byte(s) differ from %s." % (ndiff, self._cmp_label)
        self.status.setText("%d byte(s) changed.%s %s Edits update every copy of "
                            "a field and the checksums." % (nchg, vs, cks))

    def _show_first_difference(self):
        """Scroll the hex view to the first byte that differs from the
        comparison (it keeps its place when an edit redraws it)."""
        if self._cmp is None:
            return
        at = next((i for i, (a, b) in enumerate(zip(self.data, self._cmp))
                   if a != b), None)
        if at is None:
            return
        bar = self.hex.verticalScrollBar()
        lines = max(1, (len(self.data) + 15) // 16)
        bar.setValue(max(0, round(bar.maximum() * ((at // 16) - 1) / lines)))

    def _cmp_row(self, row, f):
        """The comparison table's row for field ``f``."""
        if self.cmp_table.rowCount() != self.table.rowCount():
            self.cmp_table.setRowCount(self.table.rowCount())
        if self._cmp is None:
            for c in (0, 1):
                self.cmp_table.setItem(row, c, QtWidgets.QTableWidgetItem(""))
            return
        try:
            val = self.layout.get(self._cmp, f)
        except Exception as ex:
            val = "(unreadable: %s)" % ex
        nm = QtWidgets.QTableWidgetItem(f.name)
        nm.setFlags(_RO)
        it = QtWidgets.QTableWidgetItem(str(val))
        it.setFlags(_RO)
        it.setForeground(_cm.cmp_fg(self.cmp_table))
        if self._differs_from_cmp(f):
            _cm.mark_differs(it)
        self.cmp_table.setItem(row, 0, nm)
        self.cmp_table.setItem(row, 1, it)

    def _cmp_header(self):
        on = self._cmp is not None
        self.cmp_table.setVisible(on)
        if on:
            self.cmp_table.setHorizontalHeaderItem(
                1, QtWidgets.QTableWidgetItem(self._cmp_label))
            self.cmp_table.setToolTip("Read-only: %s" % self._cmp_label)

    def _sync_immo(self):
        """Point the On / Off radio buttons at the image's immobiliser state."""
        lay = self.layout
        if not hasattr(lay, "immo_state"):
            return
        try:
            st = lay.immo_state(self.data)
        except Exception:
            st = None
        for rb, want in ((self.immo_on, "on"), (self.immo_off, "off")):
            rb.blockSignals(True)
            rb.setChecked(st == want)
            rb.blockSignals(False)
        changed = False
        try:
            changed = lay.immo_state(self.data) != lay.immo_state(self.original)
        except Exception:
            pass
        note = "" if st else "(neither: an unusual state -- see the status field)"
        if self._cmp is not None:
            try:
                cs = lay.immo_state(self._cmp)
            except Exception:
                cs = None
            if cs != st:
                note = (note + " " if note else "") + \
                    "(%s: %s)" % (self._cmp_label, cs or "neither")
        self.immo_state_lbl.setText(note)
        self.immo_box.setStyleSheet(
            "QGroupBox{background:%s}" % _CHANGED_BG.name() if changed else "")

    def _immo_clicked(self, _checked=False):
        if self._updating:
            return
        on = self.sender() is self.immo_on
        lay = self.layout
        try:
            # clicking the state already shown changes nothing: rewriting it
            # would turn e.g. a factory EDC15 0x33 into 0x73 (still "on").
            # Copies that disagree are still made to agree.
            same = lay.immo_state(self.data) == ("on" if on else "off") and all(
                lay.mirrors_agree(self.data, f) for f in lay.fields
                if getattr(f, "kind", None) == "immo")
        except Exception:
            same = False
        try:
            if not same:
                self.data = bytes(lay.immo_set(self.data, on))
        except (ValueError, TypeError) as ex:
            QtWidgets.QMessageBox.warning(self, "Immobiliser", str(ex))
        self._populate()

    def _render_hex(self):
        fg = self.palette().color(QtGui.QPalette.ColorRole.Text).name()
        lines = []
        for off in range(0, len(self.data), 16):
            cells = []
            for i in range(off, min(off + 16, len(self.data))):
                h = "%02X" % self.data[i]
                pend = i >= len(self.original) or self.data[i] != self.original[i]
                diff = self._cmp is not None and (
                    i >= len(self._cmp) or self.data[i] != self._cmp[i])
                if pend or diff:
                    st = []
                    if pend:                  # not applied yet: the pending yellow
                        st.append("background:%s;color:%s" % (
                            _CHANGED_BG.name(), _CHANGED_FG.name()))
                    if diff:                  # differs from the comparison: orange,
                        st.append("font-weight:bold;text-decoration:underline")
                        if not pend:          # drawn as text, never a fill
                            st.append("color:%s" % _cm.DIFF_OUTLINE.name())
                    h = '<span style="%s">%s</span>' % (";".join(st), h)
                cells.append(h)
            asc = "".join(chr(c) if 32 <= c < 127 else "."
                          for c in self.data[off:off + 16])
            asc = asc.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            lines.append('<span style="color:gray">%03X</span>  %s  %s'
                         % (off, " ".join(cells), asc))
        bar = self.hex.verticalScrollBar()
        keep = bar.value()               # an edit redraws, it does not scroll
        self.hex.setHtml('<pre style="color:%s">%s</pre>' % (fg, "\n".join(lines)))
        bar.setValue(keep)

    # ---- edits ------------------------------------------------------------
    def _item_changed(self, item):
        if self._updating or item.column() != 1:
            return
        f = self.layout.fields[item.row()]
        try:
            self.data = bytes(self.layout.apply(self.data, f, item.text().strip()))
        except (ValueError, TypeError) as ex:
            QtWidgets.QMessageBox.warning(self, "EEPROM editor", str(ex))
        self._populate()

    def _run_action(self, label, question, fn):
        if question:
            if QtWidgets.QMessageBox.question(self, label.rstrip("."), question) \
                    != QtWidgets.QMessageBox.StandardButton.Yes:
                return
        try:
            self.data = bytes(fn(self.data))
        except (ValueError, TypeError) as ex:
            QtWidgets.QMessageBox.warning(self, label.rstrip("."), str(ex))
        self._populate()

    def revert(self):
        self.data = self.original
        self._populate()

    # ---- files ------------------------------------------------------------
    def _sync_save_btn(self):
        """**Apply** puts the edits into the tab as one undoable edit (File >
        Save keeps them in the project). The editor works on the EEPROM its
        tab holds; an EEPROM leaves it with **Export...**."""
        btn = getattr(self, "save_btn", None)
        if btn is None:
            return
        btn.setText("Apply")
        btn.setEnabled(self._on_save is not None)
        btn.setToolTip("Put the edits into the tab, as one undoable "
                       "edit; File > Save keeps them in the project")

    def save(self):
        """Apply: the edits go into the tab."""
        if self._on_save is not None:
            self._on_save(self.data)
            self.original = self.data
            self._populate()

    def save_as(self):
        """Export...: the EEPROM as a plain .bin. The tab and its project are
        not changed by it."""
        from . import recent as _recent
        base = os.path.join(
            _recent.get_last_dir("eeprom"),
            os.path.splitext(self._name.split(" [")[0])[0] + "_EEPROM.bin")
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "Export EEPROM", base, "EEPROM images (*.bin);;All files (*)")
        if not path:
            return
        if not os.path.splitext(path)[1]:
            path += ".bin"
        with open(path, "wb") as fh:
            fh.write(self.data)
        _recent.set_last_dir(os.path.dirname(path), "eeprom")

    def write_to_ecu(self):
        ecu = getattr(self.layout, "flasher_ecu", None)
        if not ecu:
            return
        try:
            from .flash.gui_flash import FlashDialog
        except Exception as ex:
            QtWidgets.QMessageBox.critical(self, "Flashing", str(ex))
            return
        # The flasher belongs to the main window (a tab's editor has the tab
        # as parent): a read made in it then goes to the read prompt like any
        # other, and a write marks this tab's version as flashed.
        win = getattr(self._window, "win", None) or self._window
        if win is not self._window and hasattr(win, "_flash_source"):
            win._flash_source = self._window
        dlg = FlashDialog(win, "eeprom", eeprom_image=self.data, owner=self)
        # A read finished in it opens only once this editor has closed, and
        # its edits have gone into the tab: else they would land on top of
        # the read, or the prompt would sit behind this editor.
        dlg.hand_over_to = self._close_then
        i = dlg.ecu_box.findText(ecu)
        if i >= 0:
            dlg.ecu_box.setCurrentIndex(i)
        dlg.exec()
        if self._after is None:
            return
        if self._in_exec:
            self.accept()               # exec() then runs it
        else:                           # shown, not exec'd: no caller waits
            after, self._after = self._after, None
            self.accept()
            QtCore.QTimer.singleShot(0, after)

    def _close_then(self, fn):
        self._after = fn

    _in_exec = False

    def exec(self):
        """As QDialog.exec; a read handed over by the flasher (write_to_ecu)
        runs after the caller has taken this editor's edits."""
        self._in_exec = True
        try:
            r = super().exec()
        finally:
            self._in_exec = False
        after, self._after = self._after, None
        if after is not None:
            QtCore.QTimer.singleShot(0, after)
        return r


#: a selectable, read-only cell (selecting one selects its row-mate in the
#: comparison table)
_RO = QtCore.Qt.ItemFlag.ItemIsEnabled | QtCore.Qt.ItemFlag.ItemIsSelectable


def _spans(f):
    """``[(offset, length)]`` of every copy of field ``f`` (a field split
    over two blocks lists each part)."""
    sp = getattr(f, "spans", None)
    if sp is not None:
        return list(sp())
    return [(o, f.length) for o in f.locations()]


def open_editor(parent, data, **kw) -> Optional[EepromEditor]:
    """The editor on ``data``, or None (said) when no layout fits."""
    try:
        return EepromEditor(parent, data, **kw)
    except ValueError as ex:
        QtWidgets.QMessageBox.information(parent, "EEPROM editor", str(ex))
        return None


__all__ = ["EepromEditor", "open_editor", "layouts", "layouts_for", "available",
           "FILTER"]
