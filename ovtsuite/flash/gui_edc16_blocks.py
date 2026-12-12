# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The EDC16 flasher's block picker: which blocks **Read full...** reads and
**Write full...** writes, asked in a small dialog when one of them is chosen.

* Read full offers every block, all ticked the first time: which of them
  this ECU gives out is found when it reads (the MPC where it has one, the
  boot area where the ECU shows it, else filled from the boot database), and
  the result says what was read.
* Write full offers only the blocks the loaded project or file holds (the
  rest are greyed out); the first time, all of them are ticked -- Boot too,
  with a warning beside it (the riskiest block to write). Boot is offered
  only with the program and calibration, and ticking it ticks and locks them:
  erasing the boot also erases them, so a boot write always rewrites them.
* After that, each picker brings back what was ticked the last time
  (``flash/edc16_blocks_read`` / ``flash/edc16_blocks_write``), less any
  block it cannot offer now.
* Over BDM the same picker also lists the configuration row and the EEPROM
  (``bdm100_job.ORDER``); what is offered is what the ECU on the interface has
  (and, to write, what the loaded file holds), the boot block does not drag the
  program and calibration along, and the ticks are remembered apart
  (``flash/bdm_blocks_read`` / ``flash/bdm_blocks_write``).
"""
from typing import Dict, List, Optional

from PySide6 import QtCore, QtWidgets

from .. import branding
from . import bdm100_job as J
from . import edc16_blocks as B

READ, WRITE = "read", "write"

_KEY = {READ: "flash/edc16_blocks_read", WRITE: "flash/edc16_blocks_write"}
_BDM_KEY = {READ: "flash/bdm_blocks_read", WRITE: "flash/bdm_blocks_write"}

_TIPS = {
    "boot": "The boot block. Read from the ECU where it gives it out, else "
            "filled from the boot database. The riskiest block to write, and "
            "it is always written with the program and calibration.",
    "program": "The program (software).",
    "cal": "The calibration (maps).",
    "mpc": "The processor's internal flash, on an ECU that has one.",
    "config": "The internal flash's configuration (shadow) row: 512 bytes that "
              "belong to the processor's boot setup. Only an ECU with an "
              "internal flash has it.",
    "eeprom": "The serial EEPROM (4 KB).",
}


def offered(mode: str, avail: Optional[Dict[str, bool]] = None) -> Dict[str, bool]:
    """{key: whether the picker offers it}. ``avail``: which blocks the
    source holds (edc16_blocks.available), for a write."""
    if mode == READ:
        return {k: True for k in B.UI_ORDER}
    avail = avail or {}
    out = {k: bool(avail.get(k)) for k in B.UI_ORDER}
    if not all(out[k] for k in B.WITH_BOOT):
        out["boot"] = False                 # a boot write rewrites these too
    return out


def defaults(mode: str, on: Dict[str, bool]) -> List[str]:
    """The first-time ticks: every readable block for a read; every block
    the source holds for a write (Boot too: the picker warns when it is
    ticked, and the confirmation says so in capitals)."""
    return [k for k in B.UI_ORDER if on.get(k)]


def remembered(mode: str, bdm: bool = False) -> Optional[List[str]]:
    """The blocks ticked the last time (None: never picked)."""
    v = QtCore.QSettings(*branding.QSETTINGS).value((_BDM_KEY if bdm else _KEY)[mode])
    if v is None:
        return None
    if isinstance(v, (list, tuple)):
        items = [str(x) for x in v]
    else:
        items = [x for x in str(v).split(",") if x]
    return [k for k in items if k in (J.ORDER if bdm else B.UI_ORDER)]


def remember(mode: str, keys: List[str], bdm: bool = False) -> None:
    s = QtCore.QSettings(*branding.QSETTINGS)
    s.setValue((_BDM_KEY if bdm else _KEY)[mode], ",".join(keys))
    s.sync()


def initial(mode: str, on: Dict[str, bool], bdm: bool = False) -> List[str]:
    """What the picker opens with: the last pick (of what is offered now),
    else the defaults."""
    last = remembered(mode, bdm)
    if last is not None:
        got = [k for k in last if on.get(k)]
        if mode == WRITE and not bdm:
            got = [k for k in B.with_boot(got) if on.get(k)]
        if got:
            return got
    order = J.ORDER if bdm else B.UI_ORDER
    return [k for k in order if on.get(k)]


class BlockPickDialog(QtWidgets.QDialog):
    """Tick the blocks for one Read full / Write full."""

    def __init__(self, parent, mode: str, on: Dict[str, bool], ticked: List[str], bdm: bool = False):
        super().__init__(parent)
        self.mode = mode
        self.bdm = bdm
        self.order = J.ORDER if bdm else B.UI_ORDER
        self.setWindowTitle("Read full" if mode == READ else "Write full")
        v = QtWidgets.QVBoxLayout(self)
        v.addWidget(QtWidgets.QLabel(
            "Blocks to read from the ECU:" if mode == READ else
            "Blocks to erase and rewrite from the loaded file:"))
        self.chks = {}
        self.on = dict(on)
        for k in self.order:
            c = QtWidgets.QCheckBox(J.LABELS[k] if bdm else B.get(k).label)
            c.setEnabled(bool(on.get(k)))
            c.setChecked(bool(on.get(k)) and k in ticked)
            tip = _TIPS.get(k, "")
            if not on.get(k):
                if bdm:
                    tip += ("  Not offered: this ECU has no %s." % J.LABELS[k].lower()
                            if mode == READ else
                            "  Not offered: this ECU has none, or the loaded file holds no data for it.")
                else:
                    tip += ("  Not offered: the loaded file holds no data for it."
                            if k != "boot" else
                            "  Not offered: it needs the program and calibration too, "
                            "and the loaded file lacks one of them.")
            c.setToolTip(tip.strip())
            c.toggled.connect(self._check)
            self.chks[k] = c
            v.addWidget(c)
        self.hint = QtWidgets.QLabel()
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet("color:gray")
        v.addWidget(self.hint)
        bb = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok
            | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        self.ok = bb.button(QtWidgets.QDialogButtonBox.StandardButton.Ok)
        self.ok.setText("Read" if mode == READ else "Write...")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)
        self._check()

    def picked(self) -> List[str]:
        return [k for k in self.order
                if self.on.get(k) and self.chks[k].isChecked()]

    def _check(self, *_a):
        if self.bdm:
            sel = self.picked()
            why = ""
            if not sel:
                why = "Tick at least one block."
            elif self.mode == WRITE and "boot" in sel:
                why = ("Boot is ticked: this rewrites the ECU's start-up area. A write that "
                       "stops partway is put right by writing again over BDM.")
            self.hint.setText(why)
            self.hint.setVisible(bool(why))
            self.ok.setEnabled(bool(sel))
            return
        if self.mode == WRITE and self.chks["boot"].isChecked():
            for k in B.WITH_BOOT:            # written with the boot, so locked on
                c = self.chks[k]
                if self.on.get(k):
                    c.blockSignals(True)
                    c.setChecked(True)
                    c.blockSignals(False)
                    c.setEnabled(False)
        elif self.mode == WRITE:
            for k in B.WITH_BOOT:
                self.chks[k].setEnabled(bool(self.on.get(k)))
        sel = self.picked()
        why = ""
        if not sel:
            why = "Tick at least one block."
        elif self.mode == WRITE and "boot" in sel:
            why = ("Boot is ticked: erasing the boot also erases the program and "
                   "calibration, so they are written with it. A failed boot write "
                   "needs a bench (BDM) recovery.")
        self.hint.setText(why)
        self.hint.setVisible(bool(why))
        self.ok.setEnabled(bool(sel))


def _ask(dlg: BlockPickDialog) -> bool:
    """Run the picker (a seam for tests)."""
    return dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted


def pick(parent, mode: str, avail: Optional[Dict[str, bool]] = None,
         bdm_on: Optional[Dict[str, bool]] = None) -> Optional[List[str]]:
    """Ask which blocks; None when cancelled. The pick is remembered. ``bdm_on``
    (over BDM): {key: offered}, instead of the diagnostic-line rules."""
    bdm = bdm_on is not None
    on = dict(bdm_on) if bdm else offered(mode, avail)
    if not any(on.values()):
        return []
    d = BlockPickDialog(parent, mode, on, initial(mode, on, bdm), bdm)
    if not _ask(d):
        return None
    sel = d.picked()
    remember(mode, sel, bdm)
    return sel
