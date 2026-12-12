# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The flasher's BDM transport (an EDC16 on a BDM-100).

BDM is a third transport next to K-line and CAN-Bus: the same dialog, the same
four buttons (Read / Write calibration, Read full / Write full), the same block
picker -- with the configuration row and the EEPROM added to it, which only this
transport can reach. :class:`gui_flash.FlashDialog` calls in here at a few points
(``make_widgets``, ``sync``, ``start``) so it carries no BDM logic of its own.

A job: the ECU is taken into debug mode and identified (about five seconds; this is
when the picker learns whether it has an internal flash), the user picks, and a
worker thread reads or writes. ``bdm100_job`` does the work and is free of Qt.
"""
import datetime
import os
import threading
from typing import Dict, List, Optional

from PySide6 import QtCore, QtWidgets

from . import bdm100 as B
from . import bdm100_devices as D
from . import bdm100_job as J
from . import detect_override as _override
from . import edc16_blocks as EB

#: the dialog's buttons that mean something over BDM
SUPPORTED = ("read", "write", "read_program_full", "write_program")


def is_bdm(dlg) -> bool:
    return dlg._transport_kind() == "bdm"


# ------------------------------------------------------------- dialog parts
def make_widgets(dlg, port_row) -> QtWidgets.QLabel:
    """The Install driver button (in the port row, shown only when a BDM-100 has no
    driver) and the line under the row that says why. Returns the label for the
    caller to add under the row."""
    dlg.bdm_install_btn = QtWidgets.QPushButton("Install driver...")
    dlg.bdm_install_btn.setToolTip(
        "Bind Windows' own WinUSB driver to this BDM-100 so the app can talk to it.")
    dlg.bdm_install_btn.clicked.connect(lambda: install_driver(dlg))
    dlg.bdm_install_btn.setVisible(False)
    port_row.addWidget(dlg.bdm_install_btn)
    dlg.bdm_warn_lbl = QtWidgets.QLabel()
    dlg.bdm_warn_lbl.setWordWrap(True)
    dlg.bdm_warn_lbl.setStyleSheet("color:#b36b00")
    dlg.bdm_warn_lbl.setVisible(False)
    return dlg.bdm_warn_lbl


def sync(dlg):
    """Bring the dialog in line with the transport: BDM shows the driver controls and
    hides what only a diagnostic line has; any other transport hides them."""
    if not hasattr(dlg, "bdm_install_btn"):
        return                                           # still building the dialog
    bdm = is_bdm(dlg)
    if hasattr(dlg, "pair_btn"):
        dlg.pair_btn.setVisible(not bdm)
    if bdm:
        dlg.ecu_box.blockSignals(True)
        dlg.ecu_box.setCurrentText("EDC16")
        dlg.ecu_box.blockSignals(False)
        dlg.ecu_box.setEnabled(False)
        dlg.speed_box.setEnabled(False)
        dlg.fast_disable_chk.setVisible(False)
        dlg.staged_chk.setVisible(False)
        dlg.port_lbl.setText("Device:")
        dlg.force_full.setToolTip(
            "Rewrite every block of the memories picked, even the ones that already match. "
            "Without it, each block is checked by the ECU itself and only the ones that "
            "differ are written.")
        dlg.note.setText(
            "BDM reads and writes the ECU's flash through its debug port: no diagnostic "
            "session, so it works on an ECU that no longer starts. Power the ECU and "
            "connect the BDM cable first. Write rewrites only the blocks that differ. "
            "<b>Do not disconnect during a write.</b>")
    on_port(dlg)


def on_port(dlg):
    """Show the driver button and the warning line for the device now selected."""
    if not hasattr(dlg, "bdm_install_btn"):
        return
    dev = dlg.port_box.currentData() if is_bdm(dlg) else None
    text, install = "", False
    if D.is_bdm(dev):
        if dev.state == D.NEEDS_DRIVER:
            text = "Windows has no driver for this BDM-100 yet. Install one to use it."
            install = True
        elif dev.state == D.NO_ACCESS:
            text = D.no_access_hint()
    dlg.bdm_install_btn.setVisible(install and not _not_windows())
    dlg.bdm_warn_lbl.setText("⚠ " + text if text else "")
    dlg.bdm_warn_lbl.setVisible(bool(text))


def _not_windows() -> bool:
    return os.name != "nt"


def empty_text() -> str:
    return "(no BDM-100 found on USB)"


# ---------------------------------------------------------- driver install
class _CallThread(QtCore.QThread):
    """Runs a blocking call off the GUI thread."""
    result = QtCore.Signal(object)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self):
        try:
            self.result.emit(self._fn())
        except Exception as ex:                          # noqa: BLE001
            self.result.emit((False, str(ex)))


def _run_blocking(dlg, text: str, fn):
    """Run ``fn`` in a thread behind a waiting box; its result."""
    box = QtWidgets.QProgressDialog(text, None, 0, 0, dlg)
    box.setWindowModality(QtCore.Qt.WindowModality.WindowModal)
    box.setMinimumDuration(0)
    loop = QtCore.QEventLoop()
    out = {}
    th = _CallThread(fn, dlg)
    th.result.connect(lambda r: (out.update(r=r), loop.quit()))
    th.start()
    box.show()
    loop.exec()
    th.wait()
    box.close()
    return out.get("r")


def install_driver(dlg) -> bool:
    """Ask, then bind WinUSB to the BDM-100 (Windows asks for administrator rights).
    True when it worked; the port list is rescanned either way."""
    ask = QtWidgets.QMessageBox.question(
        dlg, "Install the BDM-100 driver",
        "Windows will use its own built-in WinUSB driver (signed by Microsoft) for this "
        "one BDM-100. No driver file or certificate is added.\n\n"
        "This needs administrator rights; Windows will ask.",
        QtWidgets.QMessageBox.StandardButton.Ok | QtWidgets.QMessageBox.StandardButton.Cancel)
    if ask != QtWidgets.QMessageBox.StandardButton.Ok:
        return False
    ok, msg = _run_blocking(dlg, "Installing the driver...", D.install_driver) or (False, "no result")
    (QtWidgets.QMessageBox.information if ok else QtWidgets.QMessageBox.warning)(
        dlg, "BDM-100 driver", msg)
    dlg._refresh_ports()
    return bool(ok)


# ------------------------------------------------------------------- trace
def begin_trace(dlg, session, op: str):
    """Tools > Options > Flasher: when its trace is on, every byte over the USB pipe and
    the job's status lines go to the trace file, as for any other flash job; it closes
    with the session. Never fails the job."""
    session.trace, session.note = None, (lambda text: None)
    try:
        from . import flashtrace
        tr = flashtrace.begin("EDC16 %s (BDM)" % op, log=dlg._show_stage)
    except Exception:                                   # noqa: BLE001 - tracing is best effort
        return None
    if tr is None:
        return None

    def wire(kind: str, data: bytes):
        try:
            if kind == "OUT":
                tr.kline("tx", data)
            elif kind == "IN":
                tr.kline("rx", data)
            else:                                       # PARTIAL, HISTORY, RETRY: for the reader
                tr.note("BDM %s %s" % (kind, bytes(data).decode("latin-1")
                                       if kind != "PARTIAL" else bytes(data).hex()))
        except Exception:                               # noqa: BLE001
            pass

    def note(text: str):
        try:
            tr.note(text)
        except Exception:                               # noqa: BLE001
            pass
    session.trace, session.note = wire, note
    session.closers.append(tr.close)
    return tr


# ------------------------------------------------------------- connecting
class _ConnectThread(QtCore.QThread):
    stage = QtCore.Signal(str)
    ok = QtCore.Signal(object)
    failed = QtCore.Signal(str)

    def __init__(self, session, parent=None):
        super().__init__(parent)
        self._session = session

    def run(self):
        try:
            self.ok.emit(self._session.open(self.stage.emit))
        except Exception as ex:                          # noqa: BLE001
            self.failed.emit(str(ex))


def connect(dlg, session, op: str = "") -> Optional["B.Target"]:
    """Open the session behind a waiting box; the ECU it found, or None (the user
    cancelled, or nothing answered: told why)."""
    begin_trace(dlg, session, op)
    box = QtWidgets.QProgressDialog("Connecting to the BDM-100...", "Cancel", 0, 0, dlg)
    box.setWindowTitle("BDM")
    box.setWindowModality(QtCore.Qt.WindowModality.WindowModal)
    box.setMinimumDuration(0)
    loop = QtCore.QEventLoop()
    out = {}
    th = _ConnectThread(session, dlg)
    th.stage.connect(box.setLabelText)
    th.stage.connect(session.note, QtCore.Qt.ConnectionType.DirectConnection)
    th.ok.connect(lambda t: (out.update(target=t), loop.quit()))
    th.failed.connect(lambda m: (out.update(error=m), loop.quit()))
    box.canceled.connect(lambda: out.update(cancel=True))
    th.start()
    box.show()
    loop.exec()
    th.wait()
    box.canceled.disconnect()                  # closing the box would otherwise count as Cancel
    box.close()
    if out.get("cancel") or "error" in out:
        session.close()
        if "error" in out and not out.get("cancel"):
            session.note("FAILED: %s" % out["error"])
            QtWidgets.QMessageBox.warning(dlg, "BDM", out["error"])
        return None
    return out["target"]


# ---------------------------------------------------------------- the worker
class BdmWorker(QtCore.QThread):
    """Runs one read or write on an open session, then lets the ECU go."""
    stage = QtCore.Signal(str)
    percent = QtCore.Signal(int)
    finished_ok = QtCore.Signal(object)
    failed = QtCore.Signal(str)

    def __init__(self, session, op: str, keys: List[str], src: Optional[Dict[str, bytes]] = None,
                 force: bool = False, parent=None):
        super().__init__(parent)
        self.session, self.op, self.keys = session, op, list(keys)
        self.src, self.force = src or {}, force
        self._stop = threading.Event()
        self.writing = False                             # the first block has been touched
        self.stage.connect(session.note, QtCore.Qt.ConnectionType.DirectConnection)
        self.failed.connect(lambda m: session.note("FAILED: %s" % m), QtCore.Qt.ConnectionType.DirectConnection)
        self.finished_ok.connect(lambda _r: session.note("finished OK"), QtCore.Qt.ConnectionType.DirectConnection)

    def request_stop(self):
        self._stop.set()

    def run(self):
        from .gui_flash import _session_guard
        try:
            with _session_guard("BDM %s" % self.op):
                self.finished_ok.emit(self._job())
        except B.BdmStopped:
            self.failed.emit("Stopped." if not self.writing else
                             "Stopped. The ECU holds a partly written image: write again to finish.")
        except Exception as ex:                          # noqa: BLE001
            self.failed.emit(str(ex))
        finally:
            try:
                self.session.close()                     # the ECU runs again
            except Exception:                            # noqa: BLE001
                pass

    # ---- the work
    def _events(self, tracker):
        names = {"ext": "external flash", "int": "internal flash", "eeprom": "EEPROM", "cfg": "configuration row"}

        def ev(kind, **info):
            part = names.get(info.get("part"), "")
            if kind == "test":
                self.stage.emit("Checking the %s (%d/%d)..." % (part, info["index"] + 1, info["count"]))
            elif kind == "write":
                self.writing = True
                where = " at 0x%06X" % info["offset"] if "offset" in info else ""
                self.stage.emit("Writing the %s%s..." % (part, where))
            elif kind == "retry":
                self.stage.emit("Checking again after a failed %s block..." % part)
            elif kind == "geometry":
                self.stage.emit("The boot area is one 64 KB block on this flash: rewriting it whole...")
            elif kind == "head_kept":
                self.stage.emit("The file carries no start-up code for the internal flash: "
                                "keeping the ECU's own.")
            elif kind == "sum_unavailable":
                self.stage.emit("The ECU could not checksum itself; comparing by reading instead "
                                "(slower).")
            tracker(kind, **info)
        return ev

    def _job(self):
        stop = self._stop.is_set
        target = self.session.check(self.stage.emit)
        bdm = self.session.bdm
        if self.op in ("read", "read_program_full"):
            res = J.read_blocks(bdm, target, self.keys, progress=self.percent.emit, stop=stop,
                                stage=self.stage.emit)
            res["target"] = target.name
            return res
        parts = (1 if any(k in J.EXT_SPANS for k in self.keys) else 0) \
            + (1 if "mpc" in self.keys or ("config" in self.keys) else 0) \
            + (1 if "eeprom" in self.keys else 0)
        tracker = J.Tracker(parts, self.percent.emit)
        ev = self._events(tracker)
        plans = J.plan_write(bdm, target, self.keys, self.src, events=ev, stop=stop, force=self.force)
        res = J.apply_write(bdm, target, plans, self.src, events=ev, stop=stop, force=self.force)
        res["target"] = target.name
        return res


# ------------------------------------------------------------ sources / start
def source_eeprom(dlg) -> Optional[bytes]:
    """The 4 KB EEPROM the loaded project or file holds, or None."""
    from .. import dim as _dim
    prim = getattr(dlg._window, "primary", None)
    found = None
    try:
        chunks = getattr(prim, "_dim_chunks", None)
        if chunks is not None:
            found = _dim.eeprom(chunks)
        cont = getattr(prim, "_container", None)
        if found is None and cont is not None:
            found = cont.eeprom()
        if found is None:
            ref = getattr(getattr(dlg._window, "current", None), "project_ref", None)
            if ref is not None:
                from ..project import companions as _co
                found = _co.bytes_of(ref.doc.project, ref.set.id, "eeprom", branch=ref.bid)
    except Exception:                                    # noqa: BLE001
        found = None
    return bytes(found) if found is not None and len(found) == 4096 else None


def write_availability(dlg, target) -> Dict[str, bool]:
    """Which blocks can be offered for a write: the ECU has them and the loaded file
    holds data for them."""
    from .. import mpc as _mpc
    src_image, src_mpc = dlg._block_sources()
    have = J.available(target)
    held = EB.available(src_image, src_mpc)
    out = {k: bool(have[k] and held.get(k)) for k in ("boot", "program", "cal", "mpc")}
    # a blank row is a value like any other (it is what the ECU holds when nothing is
    # set), so a file with an internal-flash image can always write it
    out["config"] = bool(have["config"] and src_mpc is not None and len(src_mpc) >= _mpc.FLASH_SIZE)
    out["eeprom"] = bool(have["eeprom"] and source_eeprom(dlg) is not None)
    return out


def prepare_sources(dlg, keys: List[str]) -> Dict[str, bytes]:
    """The images to write, from the loaded file (checksums corrected as for any
    write). Raises ``_WriteCancelled`` when the user declines a correction prompt."""
    from .. import mpc as _mpc
    from ..modules import registry as _registry
    src: Dict[str, bytes] = {}
    need_image = any(k in J.EXT_SPANS for k in keys)
    image = None
    mpc_image = kind = None
    if "mpc" in keys or "config" in keys:
        mpc_image, kind = dlg._source_mpc_image()
        if mpc_image is None:
            raise ValueError("The loaded file holds no internal flash.")
        need_image = need_image or kind == "dim"
    if need_image:
        image = bytes(dlg._prepare_write_image())
        if len(image) != 0x200000:
            raise ValueError("The external flash image is %d bytes, not 2 MB." % len(image))
        if any(k in J.EXT_SPANS for k in keys):
            src["external"] = image
    if mpc_image is not None:
        full = _mpc.pad(bytes(mpc_image))
        row = _mpc.config_row(_mpc.config_block(full))
        if kind == "dim":
            cs = _registry.checksum("edc16")
            if cs is not None:
                full = _mpc.join(_mpc.flash_part(cs.correct(full, key_image=image)), row)
        if "mpc" in keys:
            src["internal"] = _mpc.flash_part(full)
        if "config" in keys:
            src["config"] = row
    if "eeprom" in keys:
        ee = source_eeprom(dlg)
        if ee is None:
            raise ValueError("The loaded file holds no EEPROM.")
        src["eeprom"] = ee
    return src


def _summary(keys) -> str:
    return ", ".join(J.LABELS[k] if J.LABELS[k].isupper() else J.LABELS[k].lower()
                     for k in J.ORDER if k in keys)           # "EEPROM", "MPC" stay as written


def start(dlg, op: str):
    """The dialog's button ``op`` over BDM."""
    from .gui_flash import _WriteCancelled
    from . import gui_edc16_blocks as _pick
    warn = lambda text: QtWidgets.QMessageBox.warning(dlg, "BDM", text)        # noqa: E731
    if op not in SUPPORTED:
        warn("That operation is not available over BDM.")
        return
    dev = dlg.port_box.currentData()
    if not D.is_bdm(dev):
        warn("No BDM-100 was found on USB. Plug it in and press Refresh.")
        return
    if not dev.ready:
        if dev.state == D.NEEDS_DRIVER:
            ask = QtWidgets.QMessageBox.question(
                dlg, "BDM-100 needs a driver",
                "A BDM-100 is plugged in but Windows has no driver for it, so the app can't "
                "talk to it yet.\n\nInstall the driver now?")
            if ask != QtWidgets.QMessageBox.StandardButton.Yes or not install_driver(dlg):
                return
            dev = D.scan()
            if dev is None or not dev.ready:
                warn("The BDM-100 is still not usable; unplug it and plug it back in, then try again.")
                return
        else:
            warn(D.no_access_hint())
            return
    writing = op in ("write", "write_program")
    if writing:
        hook = getattr(dlg._window, "before_flash_write", None)
        if hook is not None and not hook():
            return
    force = dlg.force_full.isChecked()
    session = getattr(dlg, "_bdm_session", None)
    if session is None:
        session = dlg._bdm_session = J.Session()
    # ---- which blocks
    keys = ["cal"]
    src = None
    if op == "write":
        try:
            src = prepare_sources(dlg, keys)
        except _WriteCancelled:
            return
        except Exception as ex:                          # noqa: BLE001
            QtWidgets.QMessageBox.critical(dlg, "BDM", str(ex))
            return
        if QtWidgets.QMessageBox.question(
                dlg, "Write to ECU",
                "This will ERASE and REPROGRAM the ECU's calibration flash over BDM.\n"
                "Blocks that already match are left alone%s.%s\n\nProceed?"
                % (" (Force full write is ticked: every block is rewritten)" if force else "",
                   _override.confirm_note(dlg._detect_overridden()))) \
                != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        if connect(dlg, session, op) is None:
            return
    elif op == "read":
        if connect(dlg, session, op) is None:
            return
    else:                                                # read_program_full / write_program
        if connect(dlg, session, op) is None:
            return
        target = session.target
        read = op == "read_program_full"
        on = dict(J.available(target)) if read else write_availability(dlg, target)
        if not any(on.values()):
            session.close()
            warn("The loaded file holds no data for this %s. Open the file or project to "
                 "write first." % target.name)
            return
        keys = _pick.pick(dlg, _pick.READ if read else _pick.WRITE, bdm_on=on)
        if not keys:
            session.close()
            return
        if not read:
            try:
                src = prepare_sources(dlg, keys)
            except _WriteCancelled:
                session.close()
                return
            except Exception as ex:                      # noqa: BLE001
                session.close()
                QtWidgets.QMessageBox.critical(dlg, "BDM", str(ex))
                return
            extra = ""
            if "boot" in keys:
                extra += ("\n\n*** BOOT BLOCK INCLUDED ***\nThis rewrites the ECU's start-up "
                          "area. A write that stops partway is put right by writing again.")
            if "config" in keys:
                extra += ("\n\nThe configuration row is included. On its own it is programmed "
                          "without an erase, so it can only have bits cleared; a row that needs a "
                          "bit set again is refused unless the MPC is written with it (that "
                          "erases the internal flash's first block).")
            skip = ("\n\nEvery block of these memories is erased and rewritten." if force else
                    "\n\nEach block is checked by the ECU itself first, and only the ones "
                    "that differ are written; tick Force full write to rewrite them all.")
            if QtWidgets.QMessageBox.question(
                    dlg, "Write full",
                    "DESTRUCTIVE: this ERASES and REPROGRAMS the %s from the loaded file." % _summary(keys)
                    + extra + skip + _override.confirm_note(dlg._detect_overridden())
                    + "\n\nProceed?") != QtWidgets.QMessageBox.StandardButton.Yes:
                session.close()
                return
    # ---- go
    dlg._op = op
    dlg._save_settings()
    dlg.bar.setValue(0)
    dlg._busy(True)
    worker = BdmWorker(session, op, keys, src, force=force, parent=dlg)
    dlg._worker = worker
    worker.stage.connect(dlg._show_stage)
    worker.percent.connect(dlg.bar.setValue)
    worker.finished_ok.connect(lambda r: done(dlg, op, r))
    worker.failed.connect(dlg._error)
    worker.start()


# ------------------------------------------------------------------ results
def done(dlg, op: str, res: Dict[str, object]):
    """A BDM job finished: show what it did, or hand the read to a project."""
    dlg._busy(False)
    dlg.bar.setValue(100)
    took = "" if dlg._last_elapsed is None else " in %s" % dlg._fmt_elapsed(dlg._last_elapsed)
    if op in ("write", "write_program"):
        what = J.describe(res)
        dlg.stage.setText("Write complete%s -- %s." % (took, what))
        dlg._flashed("BDM write")
        QtWidgets.QMessageBox.information(
            dlg, "Flashing",
            "Write complete%s and every block checked.\n\n%s." % (took, what.capitalize()))
        return
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    if op == "read":
        dlg.stage.setText("Read complete%s -- into a project." % took)
        dlg._hand_over(dlg._read_loader(res["external"], "ECU-read-%s" % stamp[9:],
                                        moved=res.get("moved")))
        return
    from .. import edc16_container as _cont
    container = _cont.Edc16Container()
    if res.get("external") is not None and any(k in J.EXT_SPANS for k in res["read"]):
        container.add(_cont.BLOCK_EXTERNAL, res["external"])
    if res.get("internal") is not None and "mpc" in res["read"]:
        container.add(_cont.BLOCK_MPC, res["internal"])
    if res.get("eeprom") is not None:
        container.add(_cont.BLOCK_EEPROM, res["eeprom"])
    cfg_note = ""
    if res.get("config") is not None:
        from .. import mpc as _mpc
        cfg_note = " Config block: %s." % _mpc.describe_config(res["config"])
    if not container.blocks:
        dlg.stage.setText("Read complete%s -- nothing to save.%s" % (took, cfg_note))
        QtWidgets.QMessageBox.information(dlg, "Read full", "Read complete; nothing to save.%s" % cfg_note)
        return
    dlg.stage.setText("Read full complete%s -- %s.%s" % (
        took, " ".join(container.summary().split()), cfg_note))
    dlg._hand_over(dlg._read_loader(container.to_bytes(), "edc16-full-%s" % stamp,
                                    moved=res.get("moved")))
