# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The flasher's VDO cluster memory / NEC ROM tools: Read cluster memory,
Read NEC ROM/RAM (low 64 KB) and Read NEC ROM (high bank, 128 KB chips).
Advanced, read-only research tools, kept out of :mod:`gui_flash`'s own VDO
branches the way :mod:`gui_edc16` keeps EDC16's.

:class:`gui_flash.FlashDialog` and its worker call in here at the same three
points as ``gui_edc16`` -- ``prepare`` (before the job: ask for an address
range, confirm), ``run`` (on the worker thread) and ``done`` (save the
result) -- so the dialog carries no VDO-memory branches of its own beyond
the plain Read EEPROM / Write EEPROM.
"""
import datetime
import os

from PySide6 import QtWidgets

#: (button attribute, label, op, tooltip)
_BUTTONS = (
    ("vdo_mem_btn", "Read cluster memory...", "vdo_mem_read",
     "Read a range of the cluster's own (main-CPU) memory: its internal "
     "ROM and its RAM share this one 24-bit address space. Asks for the "
     "start address and length."),
    ("vdo_nec_btn", "Read NEC ROM/RAM (low 64 KB)", "vdo_nec_read",
     "Reads the whole low bank of the display controller's own memory, "
     "0x0000-0xFFFF: its mask ROM for most of the window, and, near the "
     "top of it, its RAM. Covers a 64 KB NEC chip in full; on a 128 KB "
     "chip this is only the low half."),
    ("vdo_nec_high_btn", "Read NEC ROM (high bank, 128 KB chips)...",
     "vdo_nec_high_read",
     "128 KB NEC chips only, and only on the one firmware build this "
     "recognises (not every VWK503MH -- it declines cleanly on others). "
     "Experimental and invasive: briefly redirects one display-task return "
     "address to read each chunk, and restores it afterwards. Bench "
     "cluster only."),
)
#: every control here, by attribute name
WIDGETS = tuple(attr for attr, *_ in _BUTTONS)
#: the ops this module answers for (gui_flash routes them to prepare/run/done)
OPS = tuple(op for _attr, _label, op, _tip in _BUTTONS)


def make_widgets(dlg):
    """Create the three controls as attributes of ``dlg`` (hidden; the
    dialog places them in Advanced and shows them only for the VDO
    cluster)."""
    for attr, label, op, tip in _BUTTONS:
        w = QtWidgets.QPushButton(label)
        w.setToolTip(tip)
        w.clicked.connect(lambda _checked=False, op=op: dlg._start(op))
        w.setVisible(False)
        setattr(dlg, attr, w)


# --------------------------------------------------------------- the dialog
def prepare(dlg, op):
    """Confirm and collect what ``op`` needs. Returns the worker's
    ``vdo_mem`` options dict, or None when the user cancelled."""
    from .gui_flash import VDO_ECU
    warn = lambda text: QtWidgets.QMessageBox.warning(dlg, "Flashing", text)  # noqa: E731
    if dlg._ecu() != VDO_ECU:
        warn("This operation is for the VDO cluster only.")
        return None
    if op == "vdo_mem_read":
        return _prepare_range(
            dlg, "Read cluster memory",
            "24-bit start address and byte count (hex), e.g. 0000 10000.\n"
            "This is the cluster's own (main-CPU) memory: its internal ROM "
            "and its RAM share this one address space. A long read can "
            "take a while -- about the same pace as Read EEPROM.",
            "0000 10000", addr_mask=0xFFFFFF)
    if op == "vdo_nec_read":
        if QtWidgets.QMessageBox.question(
                dlg, "Read NEC ROM/RAM",
                "Reads the display controller's whole low 64 KB "
                "(0x0000-0xFFFF): its mask ROM, and, near the top of the "
                "window, its RAM. Covers a 64 KB NEC chip in full; on a "
                "128 KB chip this is only the low half. Takes a while "
                "(about the same pace as Read EEPROM).\n\nProceed?") \
                != QtWidgets.QMessageBox.StandardButton.Yes:
            return None
        return {}
    if op == "vdo_nec_high_read":
        if QtWidgets.QMessageBox.warning(
                dlg, "Read NEC ROM (high bank)",
                "128 KB NEC chips only. EXPERIMENTAL and INVASIVE: while "
                "each chunk is read, one display-task return address is "
                "briefly redirected on the NEC itself, then restored. If "
                "this firmware does not carry the one signature this "
                "recognises, nothing is written and it reports that "
                "cleanly. If something does go wrong partway and the "
                "display does not recover by itself, a power cycle "
                "clears it.\n\nBench cluster only. Proceed?",
                QtWidgets.QMessageBox.StandardButton.Yes
                | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.No) \
                != QtWidgets.QMessageBox.StandardButton.Yes:
            return None
        return _prepare_range(
            dlg, "Read NEC ROM (high bank)",
            "Upper-bank start offset and length (hex), e.g. 0000 10000.\n"
            "The offset is into the upper 64 KB (the real NEC address is "
            "this plus 0x10000); a non-zero start is for resuming a dump "
            "you are appending to yourself.",
            "0000 10000", addr_mask=0xFFFF, limit=0x10000)
    return None


def _prepare_range(dlg, title, prompt, default, addr_mask, limit=None):
    warn = lambda text: QtWidgets.QMessageBox.warning(dlg, "Flashing", text)  # noqa: E731
    txt, ok = QtWidgets.QInputDialog.getText(dlg, title, prompt, text=default)
    if not ok:
        return None
    try:
        parts = txt.replace(",", " ").split()
        start = int(parts[0], 16) & addr_mask
        default_length = (limit - start) if limit is not None else 0x10000
        length = int(parts[1], 16) if len(parts) > 1 else default_length
    except Exception:
        warn("Couldn't parse the address/length.")
        return None
    if length <= 0:
        warn("Length must be more than zero.")
        return None
    if limit is not None and start + length > limit:
        warn("Start + length must stay within 0x%X." % limit)
        return None
    return {"start": start, "length": length}


# --------------------------------------------------------------- the worker
def run(worker, link, op, opts):
    """Run one of :data:`OPS` on ``worker``'s already-opened K-line
    ``link``; returns the result for the worker to hand back."""
    from . import vdo_cluster as _vdo
    log = worker.stage.emit
    fast = worker._speed == "High"
    if op == "vdo_mem_read":
        start = opts["start"]
        data, meta = _vdo.read_cluster_memory(
            link, start, opts["length"], log=log, on_percent=worker.percent.emit,
            is_stop=worker._stop.is_set, fast=fast)
        return {"_vdo_mem": "mem", "data": data, "meta": meta, "start": start}
    if op == "vdo_nec_read":
        data, meta = _vdo.read_cluster_nec_memory(
            link, 0, 0x10000, log=log, on_percent=worker.percent.emit,
            is_stop=worker._stop.is_set, fast=fast)
        return {"_vdo_mem": "nec", "data": data, "meta": meta, "start": 0}
    if op == "vdo_nec_high_read":
        from . import vdo_nec_upper as _up
        start = opts.get("start", 0)
        c = _vdo.VdoCluster(link, log, worker._stop.is_set, fast=fast)
        try:
            c.open_for_eeprom()
            length = opts.get("length", 0x10000 - start)
            log("Reading the NEC display controller's ROM, high bank, "
                "0x%04X-0x%04X (%d bytes)..." % (start, start + length - 1, length))
            dumper = _up.NecUpperBankDumper(c)
            data = dumper.dump(start, length, on_percent=worker.percent.emit)
            meta = c.info.meta()
        finally:
            c.end()
        return {"_vdo_mem": "nec_high", "data": data, "meta": meta, "start": start}
    raise ValueError("unknown VDO memory operation %r" % op)


# --------------------------------------------------------------- results
#: kind (result["_vdo_mem"]) -> (label, file-name prefix)
_LABELS = {
    "mem": ("cluster memory", "Cluster-MEM"),
    "nec": ("NEC ROM/RAM", "Cluster-NEC-ROM"),
    "nec_high": ("NEC ROM, high bank", "Cluster-NEC-ROM-HIGH"),
}


def done(dlg, op, result) -> bool:
    """Save ``op``'s result (raw bytes) into the project's attachments, or
    to a file. False when ``op`` is not one of ours."""
    if op not in OPS or not isinstance(result, dict) or "data" not in result:
        return False
    data = bytes(result["data"])
    label, prefix = _LABELS.get(result.get("_vdo_mem"), ("memory", "Cluster-MEM"))
    start = result.get("start", 0)
    dlg.stage.setText("%s read complete (%d bytes)." % (label, len(data)))
    fname = "%s-0x%06X-%s.bin" % (
        prefix, start, datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    keep = getattr(dlg._window, "keep_attachment", None)
    path = None
    if keep is not None and keep(fname, data, "the %s dump" % label):
        path = "the project's attachments (%s)" % fname
    else:
        from .. import recent as _recent
        chosen, _f = QtWidgets.QFileDialog.getSaveFileName(
            dlg, "Save %s dump" % label,
            os.path.join(_recent.get_last_dir(), fname),
            "Binary dumps (*.bin);;All files (*)")
        if chosen:
            with open(chosen, "wb") as fh:
                fh.write(data)
            _recent.set_last_dir(os.path.dirname(chosen))
            path = chosen
    body = "Read %d byte(s) from 0x%06X." % (len(data), start)
    if path:
        body += "\n\nSaved to %s." % (
            path if path.startswith("the project") else os.path.basename(path))
    else:
        body += "\n\nNot saved."
    QtWidgets.QMessageBox.information(dlg, label[0].upper() + label[1:], body)
    return True
