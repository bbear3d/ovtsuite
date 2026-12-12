# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Data logging dialog: live measuring-block browsing, cell selection,
logging to the native CSV layout, a live strip chart, and a log
viewer with VCDS export. The ECU side is :mod:`ovtsuite.flash.diag`.

The session runs in one QThread (:class:`LogWorker`) that runs one
connected session: connect (EDC16: 10 89 + optional link-speed raise;
EDC15: KW1281), then loop -- while browsing read one group and report its
cells; while logging read the distinct groups of the selected cells, write
one row, report the values; while paused send a keep-alive; on a K-line
error reconnect at the same baud for up to 10 s. Names for cells come from
the loaded binary (:class:`ChannelNamer`) so columns carry A2L signal
identities, falling back to "Group N / Cell M".
"""
import bisect
import os
import threading
import time
import weakref
from datetime import datetime
from typing import Dict, List, Optional

from PySide6 import QtCore, QtGui, QtWidgets

from ..flash import diag as _diag
from ..flash import ftdi as _ftdi
from ..flash import j2534 as _j2534
from ..flash import keepawake as _keepawake
try:
    from ..realtime import realtime_session as _realtime_session
except ImportError:             # the realtime module is not there yet
    def _realtime_session(why="", *, keep_awake=True, time_critical=True):
        return _keepawake.prevent_sleep(why)
from ..flash.transport import KLine, KLineError, KLineTimeout
from ..flash.gui_flash import (list_ports, kline_devices, is_j2534, open_j2534,
                               no_device_hint,
                               cable_allows_high)
from . import derived as _derived
from . import fastnotes as _fn
from . import logfile as _lf
from . import logtrace as _logtrace
from .. import units as _units
from .channels import ChannelNamer
from . import msbcatalogue as _msbcat
from .gui_presets import UserPresetDialog
from . import logview as _lv
from .. import branding

SPEED_LABELS = ["Low (10400)", "Medium (124800)", "High (244898)"]
SPEED_KEYS = ["Low", "Medium", "High"]

#: Every ECU the logger can address, and over what.
#:
#: EDC15 is K-line only -- it speaks KW1281 and has no TP2.0 presence. The ZF
#: 6HP TCU is the mirror image: no K-line on any car seen, CAN only. Keeping
#: the pairing here rather than in ``_transport_changed`` is what stopped the
#: old "CAN/TP2.0 is EDC16 only" line from having to be a hard-coded index.
ECUS = ("EDC16", "EDC15", "ZF6HP", "ZF6HP-UDS", "Aisin TRx")


def _check_col_width(table) -> int:
    """Width for a column that holds only a check box: the box, its margins
    and the heading ("Log"), no wider."""
    st = table.style()
    box = st.pixelMetric(QtWidgets.QStyle.PM_IndicatorWidth, None, table)
    head = table.horizontalHeader()
    text = head.fontMetrics().horizontalAdvance(
        str(table.horizontalHeaderItem(0).text()
            if table.horizontalHeaderItem(0) is not None else ""))
    return max(box + 14, text + 16)


def _resizable_columns(table, widths, fill=None, last_min=80) -> None:
    """Every column of ``table`` resizable by dragging its heading, starting
    at ``widths`` (None: Qt's default), the last one taking the room left.

    ``fill``: a column sized to the room the table has, so every column is
    in view at any pane width (``last_min`` is kept for the last one) --
    until a heading is dragged, after which the widths are the user's."""
    hdr = table.horizontalHeader()
    hdr.setSectionResizeMode(QtWidgets.QHeaderView.Interactive)
    hdr.setStretchLastSection(True)
    hdr.setMinimumSectionSize(min(24, min((w for w in widths if w), default=24)))
    for i, w in enumerate(widths):
        if w:
            hdr.resizeSection(i, w)
    if fill is not None:
        table._fit_columns = _FitColumn(table, fill, widths[fill] or 120,
                                        last_min)


class _FitColumn(QtCore.QObject):
    """Keeps one column of a table as wide as the room left beside the
    others (see ``_resizable_columns``) until the user drags a heading."""

    def __init__(self, table, col, least, last_min):
        super().__init__(table)
        self.table, self.col = table, col
        self.least, self.last_min = least, last_min
        self.user = False
        self._setting = False
        # the stretched last column never goes below the size it had when
        # stretching was switched on: start it at last_min
        hdr = table.horizontalHeader()
        hdr.setStretchLastSection(False)
        hdr.setDefaultSectionSize(min(hdr.defaultSectionSize(), last_min))
        hdr.resizeSection(table.columnCount() - 1, last_min)
        hdr.setStretchLastSection(True)
        table.viewport().installEventFilter(self)
        table.horizontalHeader().sectionResized.connect(self._dragged)

    def _dragged(self, i, _old, _new):
        last = self.table.columnCount() - 1
        if not self._setting and i != last:     # the last one only follows
            self.user = True

    def fit(self):
        t = self.table
        if self.user:
            return
        hdr = t.horizontalHeader()
        last = t.columnCount() - 1
        others = sum(hdr.sectionSize(i) for i in range(last)
                     if i != self.col)
        w = max(self.least // 3, t.viewport().width() - others - self.last_min)
        self._setting = True
        try:
            hdr.resizeSection(self.col, min(w, self.least * 2))
        finally:
            self._setting = False

    def eventFilter(self, obj, ev):
        if ev.type() == QtCore.QEvent.Resize:
            self.fit()
        return False


def _name_tip(ch) -> str:
    """A channel's tooltip: its full name (a long one is cut short in the
    cell), with the signal and unit when the name does not already say."""
    title = ch.title
    extra = [x for x in (getattr(ch, "signal", ""), getattr(ch, "unit", ""))
             if x and x not in title]
    return title + ("\n" + "  ".join(extra) if extra else "")


def _binary_platform(session):
    """"EDC15" / "EDC16" for a session whose measuring blocks the engine
    namers read, else None."""
    if session is None:
        return None
    try:
        from ..msblock import has_measuring_blocks
        if not has_measuring_blocks(session):
            return None
    except Exception:
        return None
    return "EDC15" if getattr(session, "is_edc15", False) else "EDC16"


def _identity_note(session, ecu: str, identity: str, namer) -> str:
    """A warning when the open file is not the software the ECU reported --
    its names are then only as good as the two calibrations' agreement."""
    if not identity:
        return ""
    try:
        if ecu == "EDC16":
            from .. import fileinfo
            got = _msbcat.edc16_identity(identity)
            ident = fileinfo.ident16(bytes(session.binfile.data))
            if got and ident.get("part") and got[0] != ident["part"]:
                return ("The ECU reported %s but the file is %s, so some names "
                        "may not match this car." % (got[0], ident["part"]))
        elif ecu == "EDC15" and getattr(namer, "dataset", None) is None:
            return ("The ECU's ident matches none of the file's datasets, so "
                    "cells are named from its first dataset.")
    except Exception:
        return ""
    return ""
CAN_ECUS = ("EDC16", "ZF6HP", "ZF6HP-UDS", "Aisin TRx")
KLINE_ECUS = ("EDC16", "EDC15", "Aisin TRx")
#: Controllers woken by 5-baud init only, never by ISO 14230 fast init (an
#: EDC15 must not be sent one; the 09D answers none).
SLOW_INIT_ECUS = ("EDC15", "EDC15-fast", "Aisin TRx")
PALETTE = [QtGui.QColor(c) for c in ("#1f77b4", "#d62728", "#2ca02c", "#ff7f0e", "#9467bd",
                                      "#8c564b", "#e377c2", "#17becf", "#bcbd22", "#7f7f7f")]


def kline_over_j2534(dev, ecu, fast_init, log, on_trace=None):
    """The K-line link for ``ecu`` on an opened J2534 device.

    EDC15 speaks KW1281, which acknowledges every byte with its complement:
    it needs the byte-stream link (the PassThru K-line interface),
    woken by the device's own 5-baud init -- never fast init, which an EDC15
    must not be sent. Everything else on K-line is KWP2000, whose frames the
    message link carries."""
    if ecu == "EDC15":
        from ..flash.kline_j2534_raw import J2534RawKLine
        return J2534RawKLine(dev, baud=_diag.EDC15_BAUD, log=log, on_trace=on_trace)
    if ecu == "Aisin TRx":
        # The 09D (KWP2000) takes only a 5-baud init, and its replies reach the
        # byte-stream link (loopback off, K-line only) but not the message link.
        from ..flash.kline_j2534_raw import J2534RawKLine
        return J2534RawKLine(dev, baud=10400, log=log, on_trace=on_trace)
    from ..flash.kline_j2534 import J2534KLine
    return J2534KLine(dev, log=log, fast_init=fast_init, on_trace=on_trace)


# ------------------------------------------------------------ thread lifetime
class _traced:
    """``with _traced(worker, title):`` -- the worker's connection, traced to
    the logging trace file while Tools > Options > Logger has it on: its
    ``_wire`` hooks get the trace for the links it opens, and its status and
    failure messages become the trace's comment lines. Closed (the bridge's
    frames merged in) when the block ends, after the worker has closed its
    link and device. Off: nothing happens."""

    def __init__(self, worker, title):
        self.w, self.title = worker, title
        self._slots = ()

    def __enter__(self):
        w = self.w
        w._wire = _logtrace.Hooks(_logtrace.begin(self.title, w.status.emit))
        if w._wire.trace is not None:
            direct = QtCore.Qt.ConnectionType.DirectConnection
            note = w._wire.note
            self._slots = ((w.status, note),
                           (w.failed, lambda m, _n=note: _n("FAILED: %s" % m)))
            for sig, slot in self._slots:
                sig.connect(slot, direct)
        return w._wire

    def __exit__(self, *_exc):
        for sig, slot in self._slots:
            try:
                sig.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        self.w._wire.close()
        return False


class _Reaper(QtCore.QObject):
    """Keeps a worker QThread alive until it has really finished.

    Crash fix (2026-10-02, logging over CAN): the dialog dropped its only
    reference to the worker as soon as the worker said it had ended -- but
    that signal is sent from INSIDE the thread, which still has to unwind
    (release the keep-awake hold, return from run). When Python's reference
    went first, PySide deleted the C++ QThread while it was still running,
    which Qt answers with a fatal abort: the whole app vanished on Disconnect.
    The slower the close (CAN: stopCommunication, TP 2.0 disconnect, J2534
    close, often through the 32-bit bridge) the wider that window. The same
    could happen to a fault-code task whose dialog closed before its
    connection was torn down.

    Lives in the GUI thread, so ``finished`` reaches it queued; a thread is
    released only once ``isRunning()`` is false.
    """

    def __init__(self):
        super().__init__()
        self._held = set()

    def hold(self, thread):
        if thread is None or not thread.isRunning():
            return
        if thread not in self._held:
            self._held.add(thread)
            thread.finished.connect(self._release)

    @QtCore.Slot()
    def _release(self):
        for t in list(self._held):
            if not t.isRunning():
                self._held.discard(t)
        if self._held:
            QtCore.QTimer.singleShot(50, self._release)


_reaper: Optional[_Reaper] = None


def retire_thread(thread):
    """Let go of ``thread`` without destroying it while it still runs."""
    global _reaper
    if _reaper is None:
        _reaper = _Reaper()
    _reaper.hold(thread)


# ------------------------------------------------------------------ worker
#: Read timeout for live data once a session is open. The links connect with
#: 8 s -- the slow init and the flasher need it -- but a measuring block
#: answers in tens of milliseconds, and with 8 s a dead line held every row,
#: and a Disconnect, for 8 s per request. Set after every (re)connect.
LIVE_READ_TIMEOUT = 1.5

#: Seconds the worker's own teardown (stopCommunication, channel and device
#: close) may take: the 32-bit bridge gets what is left of it to exit before
#: it is killed.
TEARDOWN_BUDGET = 2.5

#: After Disconnect (or closing the window) the worker gets this long to wind
#: down by itself; then the transport is cut under it (abort_transport).
#: Never on Stop -- Stop leaves the connection alone.
DISCONNECT_GRACE_MS = 8000

#: Closing the window: one shared wait for every connection, not one each.
CLOSE_WAIT_S = 5.0
#: ... and after cutting the transport, how long to wait before leaving the
#: thread to the reaper.
ABORT_WAIT_S = 1.5


class LogWorker(QtCore.QThread):
    connected = QtCore.Signal(str, int)              # identity, baud
    browsed = QtCore.Signal(int, list)               # group, [(field, text, value)]
    #: [(channel key, text)] -- the readings of the ticked cells while not
    #: logging (see set_watch), so each shows its value as soon as it is ticked
    watched = QtCore.Signal(list)
    #: monitor generation, texts, values -- one monitor pass of the ticked
    #: cells (parallel to the list given to set_watch), for the strip chart as
    #: well as the value column. The generation (set_watch's return) lets the
    #: pane drop a pass read for a cell set it has since changed.
    monitored = QtCore.Signal(int, list, list)
    #: generation, stamp, texts, values -- the generation is the recording the
    #: row belongs to (start_logging's return), so a row that was already on
    #: its way when Stop was pressed is recognised and dropped
    logged = QtCore.Signal(int, object, list, list)
    status = QtCore.Signal(str)
    failed = QtCore.Signal(str)
    ended = QtCore.Signal()
    bringup_log = QtCore.Signal(str)   # EDC15-fast: working-copy path to keep in the project
    #: (works, explanation) -- whether 0x23 answered, settled once on connect
    mem_probed = QtCore.Signal(bool, str)
    #: (token, {group: cells | None}) -- a request_probe answered: the
    #: optimised logging blocks read once (datalog.blockpack.probe)
    probed = QtCore.Signal(int, object)

    def __init__(self, port, ecu, speed, cap_high, transport="kline", can_rate=500000, can_dest=0x01,
                 fast_init=False):
        super().__init__()
        self._port, self._ecu, self._speed, self._cap = port, ecu, speed, cap_high
        self._transport, self._can_rate, self._can_dest = transport, can_rate, can_dest
        self._fast_init = fast_init
        self._can = None
        self._lock = threading.Lock()
        self._browse_group = 1
        self._watch: List[_lf.Channel] = []     # the monitor set (guarded by _lock)
        self._watch_gen = 0                     # bumped when the monitor set changes
        self._mem_probed_once = False           # the 0x23 probe has been run
        self.mem_bytes = 0
        self._fast_cells = {}           # EDC15-fast: {block: [fastlog15.FastCell]}
        self._fast_build = None         # EDC15-fast: the fasthook.HookBuild the binary carries
        self._fast_part = ""            # EDC15-fast: part number the open binary is for
        self._channels: List[_lf.Channel] = []
        self._writer: Optional[_lf.NativeWriter] = None
        self._fh = None
        self._logging = False
        self._paused = False
        self._stop = False
        self._gen = 0                   # recording generation (see ``logged``)
        self._link = None               # for abort_transport
        #: the logging trace's hooks (Tools > Options > Logger; no-ops while off)
        self._wire = _logtrace.Hooks()
        self._probe_req = None          # (token, groups) -- see request_probe
        self.rows = 0

    # -- controls (any thread) --
    def set_browse_group(self, g):
        with self._lock:
            self._browse_group = int(g)

    def set_watch(self, channels):
        """The monitor set: every ticked cell, of however many groups, read
        while not recording. Their groups are read in one pass together with
        the browsed one, and the readings come back as ``watched`` (texts, for
        the value column) and ``monitored`` (texts and values, for the strip
        chart). Cells read from memory join once the 0x23 probe has run (it is
        run on demand). Returns the monitor generation the readings carry."""
        with self._lock:
            self._watch = list(channels)
            self._watch_gen += 1
            return self._watch_gen

    def set_fast_expect_part(self, part):
        """EDC15-fast: the open binary's part number; the connect refuses an ECU
        whose KW1281 identification does not name it."""
        self._fast_part = str(part or "")

    def set_fast_build(self, build):
        """EDC15-fast: the patch build the open binary carries (its flag and
        stored-list RAM). The RAM was chosen and checked when the patch was made
        (edc15.fastpatch15 / fastprobe15), so nothing is probed here."""
        self._fast_build = build

    def set_fast_cells(self, by_block):
        """EDC15-fast: the open binary's resolved fast-log cells, keyed by block
        number, so the worker can validate the client-side read against a slow
        read without touching the GUI's session from the worker thread."""
        self._fast_cells = dict(by_block or {})

    def request_probe(self, token, groups):
        """Read ``groups`` once, before the next browse read, and answer with
        ``probed``: how the logger checks that the ECU has the optimised
        blocks a preset is about to use (never while recording)."""
        with self._lock:
            self._probe_req = (int(token), [int(g) for g in groups])

    def start_logging(self, channels, path):
        """Open ``path`` and start writing rows; returns the recording's
        generation, which every ``logged`` row of it carries."""
        with self._lock:
            self._channels = list(channels)
            self._fh = open(path, "w", encoding="utf-8", newline="")
            self._writer = _lf.NativeWriter(self._fh, self._channels)
            self._logging = True
            self._paused = False
            self.rows = 0
            self._gen += 1
            return self._gen

    def stop_logging(self):
        """Close the file and go back to browsing. The connection stays up."""
        with self._lock:
            self._logging = False
            self._paused = False
            self._gen += 1
            self._close_file()

    def pause(self, on):
        with self._lock:
            self._paused = bool(on)

    def stop(self):
        self._stop = True

    def abort_transport(self):
        """Cut the link under a worker that has not wound down by itself --
        the last resort after Disconnect, from the GUI thread. Only for a
        transport whose blocked call can be ended from outside:

        * the 32-bit J2534 bridge: kill the process; the worker's pending
          read sees EOF and unwinds with a J2534Error;
        * a serial K-line cable: cancel the pending read/write;
        * a J2534 DLL loaded in-process: nothing can interrupt a call into
          it, so the thread is left to finish (the reaper holds it).

        Returns what was done ("bridge", "serial") or None."""
        if not self._stop:
            return None                 # only ever after Disconnect / close
        can = self._can
        if isinstance(can, _j2534.BridgePassThru):
            can.kill()
            return "bridge"
        link = self._link
        if isinstance(link, KLine):
            link.cancel()
            return "serial"
        return None

    def _close_file(self):
        if self._fh is not None:
            try:
                self._fh.close()
            except Exception:
                pass
        self._fh = None
        self._writer = None

    # -- thread body --
    def _browse_read(self, sess, group):
        """One read while not recording: the browsed group, and with it the
        groups of every ticked cell (the monitor set), in a single pass."""
        with self._lock:
            watch = list(self._watch)
            mgen = self._watch_gen
        want = {c.group for c in watch
                if not c.is_derived and not c.is_memory}
        if want:
            # the browsed group and the ticked cells' groups,
            # in one read, as logging does
            res = sess.read_groups(sorted(want | {group}),
                                   is_stop=lambda: self._stop)
            cells = res.get(group)
        else:
            cells = sess.read_group(group)
            res = {group: cells} if watch else None
        out = []
        if cells:
            for f, cell in enumerate(cells):
                out.append((f, cell.text, cell.value))
        self.browsed.emit(group, out)
        if res is not None:
            texts, values = [], []
            for c in watch:
                if c.is_derived:
                    t, v = "N/A", None          # worked out below
                elif c.is_memory:
                    t, v = self._read_mem(sess, c)
                else:
                    got = res.get(c.group)
                    if got and c.field < len(got):
                        t, v = got[c.field].text, got[c.field].value
                    else:
                        t, v = "N/A", None
                texts.append(t)
                values.append(v)
            _derived.fill(watch, texts, values)
            self._emit_monitor(mgen, watch, texts, values)

    def _emit_monitor(self, mgen, watch, texts, values):
        if not watch:
            return
        self.watched.emit([(c.key, t) for c, t in zip(watch, texts)])
        with self._lock:
            current = mgen == self._watch_gen and not self._logging
        if current:
            self.monitored.emit(mgen, list(texts), list(values))

    def _maybe_probe_memory(self, sess):
        """Run the readMemoryByAddress probe once, the first time an
        address-read cell is ticked (for logging or just to watch)."""
        if self._mem_probed_once:
            return
        with self._lock:
            need = any(getattr(c, "is_memory", False)
                       for c in list(self._channels) + list(self._watch))
        if need:
            # Only a probe that reached an answer counts as done; one cut
            # short by a link error is asked again on the next pass.
            if self._probe_memory(sess):
                self._mem_probed_once = True

    def run(self):
        # A drive log is many minutes with nobody touching the laptop -- what
        # the OS idle timer waits for. Once the screen blanks and the machine
        # suspends, the USB cable stops being serviced and the session drops
        # (the flasher hit exactly this, see flash/keepawake.py). Hold the
        # computer awake for as long as this worker is connected or trying to
        # be; released the moment it ends. Entered HERE, on the worker thread:
        # the Windows hold belongs to the thread that asks for it.
        try:
            with _realtime_session(
                    "%s is logging from a control unit" % branding.APP_NAME,
                    keep_awake=True, time_critical=True):
                with _traced(self, "%s on %s" % (self._ecu, self._port)):
                    self._run_session()
        finally:
            # last thing the thread does: everything is closed and released
            self.ended.emit()

    def _run_session(self):
        link = None
        sess = None
        try:
            speed, cap = self._speed, self._cap
            if self._ecu == "EDC15-fast":
                # EDC15 fast-logging test harness, driven from the logger's own
                # Speed dropdown (the baud) and Group selector. Exercises the two
                # resident modes of the v1.3 flash: the measuring-group reader
                # (sub 0x91 -- the primary mode; slow-vs-fast compared in-session)
                # and the raw-RAM streamer (sub 0x90), both at the chosen baud.
                # The Speed keys map to a baud via _diag.SPEEDS (Low 10400 is a
                # no-speedup control). Folds into the normal logger once proven.
                from ..flash import edc15fast
                if is_j2534(self._port):
                    self._can = open_j2534(self._port)
                    link = kline_over_j2534(self._can, "EDC15", self._fast_init,
                                            self.status.emit, self._wire.kline())
                else:
                    link = KLine(self._port, baud=9600, prefer_fast_init=False,
                                 on_trace=self._wire.kline())
                self._link = link
                from ..flash import diag as _d
                from ..edc15 import fastlog15 as _fl
                from ..edc15 import fasthook as _fh
                fast_baud = _fh.FAST_BAUDS.get(self._speed, edc15fast.FAST_BAUD)
                if not self._fast_cells:
                    self.failed.emit(
                        "EDC15-fast: no measuring-block map. Open the 038906012GN "
                        "binary (or a matching EDC15 image) so blocks resolve.")
                    return
                # Live client-side fast log (v2.4 raw-RAM flash 2021eeb7de):
                # KW1281 handshake -> KWP 0x89 -> stream. Each row reads the
                # current group's RAM source addresses in one 0x90 burst at the
                # fast baud and scales client-side. The group is re-read every
                # row, so the Group selector switches on the fly with no ECU-side
                # group resolution. First read goes at 10400 and leaves the ECU
                # fast; the rest go at fast_baud.
                self.status.emit("EDC15-fast: connecting at %d baud..." % fast_baud)
                try:
                    kwp = edc15fast.fast_stream_connect(
                        link, fast_baud, self.status.emit, lambda: self._stop,
                        expect_part=self._fast_part or None,
                        build=self._fast_build)
                except (KLineError, KLineTimeout, OSError) as ex:
                    if not self._stop:
                        self.failed.emit("EDC15-fast connect failed: %s" % ex)
                    return
                if kwp is None:
                    return
                fast_baud = getattr(link, "_fl_baud", fast_baud)    # 10400 if the ECU would not switch
                self.connected.emit("%s   [fast logging]" % (getattr(link, "_fl_ident", "") or "EDC15"),
                                    fast_baud)
                if any(getattr(c, "is_memory", False) for c in self._channels):
                    self.status.emit("EDC15-fast: address-read (memory) channels "
                                     "log as N/A in fast mode -- use the standard "
                                     "logger for those.")
                win_rows = 0
                warned_gone = ()
                last_empty = None
                win_t = time.monotonic()
                while not self._stop:
                    try:
                        with self._lock:
                            logging_ = self._logging
                            paused = self._paused
                            group = self._browse_group
                            chans = list(self._channels)
                            gen = self._gen
                        if paused:
                            # keep the KWP session alive without logging a row
                            edc15fast.fast_read(link, kwp, [edc15fast.flag_addr(link)], fast_baud)
                            time.sleep(0.5)
                            continue
                        if logging_:
                            # Read every distinct measuring block the channels use
                            # in one 0x90 burst each, then assemble the row exactly
                            # as the slow logger does.
                            groups = sorted({c.group for c in chans
                                             if not c.is_memory and not c.is_derived})
                            gaddrs, union = self._fast_union(groups)
                            gone = tuple(g for g in groups
                                         if not gaddrs.get(g))
                            if gone != warned_gone:
                                warned_gone = gone
                                if gone:
                                    self.status.emit(
                                        "EDC15-fast: group%s %s not defined in this "
                                        "ECU's measuring blocks -- logged as N/A"
                                        % ("s" if len(gone) > 1 else "",
                                           ", ".join(str(x) for x in gone)))
                            if not union:
                                # nothing readable selected: no I/O means no pacing,
                                # so this used to spin flat out writing N/A rows
                                # until the UI froze. Keep the session alive and wait.
                                edc15fast.fast_read(link, kwp, [edc15fast.flag_addr(link)], fast_baud)
                                time.sleep(0.5)
                                continue
                            res = self._fast_read(link, kwp, fast_baud, groups,
                                                  gaddrs, union)
                            texts, values = [], []
                            for c in chans:
                                if c.is_derived or c.is_memory:
                                    # derived: filled below; memory: not read in
                                    # fast mode (0x90 reads words, not channels)
                                    texts.append("N/A"); values.append(None)
                                    continue
                                cells = res.get(c.group)
                                if cells and c.field < len(cells):
                                    cell = cells[c.field]
                                    texts.append(cell.text); values.append(cell.value)
                                else:
                                    texts.append("N/A"); values.append(None)
                            _derived.fill(chans, texts, values)
                            stamp = datetime.now()
                            with self._lock:
                                # stopped/restarted mid-row: belongs to no file
                                current = self._logging and self._gen == gen
                                if current and self._writer is not None:
                                    self._writer.row(stamp, texts)
                                    self.rows += 1
                            if current:
                                self.logged.emit(gen, stamp, texts, values)
                            win_rows += 1
                        else:
                            with self._lock:
                                watch = list(self._watch)
                                mgen = self._watch_gen
                            wgroups = sorted({c.group for c in watch
                                              if not c.is_memory
                                              and not c.is_derived} | {group})
                            gaddrs, union = self._fast_union(wgroups)
                            if not union:
                                # a block the ECU does not provide (undefined, or
                                # all four cells empty): nothing to read. Report it
                                # once, and keep the KWP session alive meanwhile --
                                # an idle session times out in a few seconds, and
                                # a loop with no I/O and no pacing spun flat out,
                                # flooding the UI with signals until it froze.
                                if group != last_empty:
                                    last_empty = group
                                    self.browsed.emit(group, [])
                                edc15fast.fast_read(link, kwp, [edc15fast.flag_addr(link)], fast_baud)
                                time.sleep(0.3)
                                continue
                            last_empty = None
                            # the browsed group and every monitored one, as
                            # ONE read (the same union logging makes)
                            res = self._fast_read(link, kwp, fast_baud, wgroups,
                                                  gaddrs, union)
                            cells = res.get(group)
                            if not cells:
                                self.browsed.emit(group, [])   # no reads -> blank, not fake 0s
                            else:
                                self.browsed.emit(group, [(fi, c.text, c.value)
                                                          for fi, c in enumerate(cells)])
                            if watch:
                                texts, values = [], []
                                for c in watch:
                                    got = (None if c.is_derived or c.is_memory
                                           else res.get(c.group))
                                    if got and c.field < len(got):
                                        texts.append(got[c.field].text)
                                        values.append(got[c.field].value)
                                    else:
                                        texts.append("N/A")
                                        values.append(None)
                                _derived.fill(watch, texts, values)
                                self._emit_monitor(mgen, watch, texts, values)
                            win_rows += 1
                        now = time.monotonic()
                        if now - win_t >= 0.5:
                            self.status.emit(
                                "EDC15-fast: %s @ %.1f Hz (%s)"
                                % ("logging %d ch" % len(chans) if logging_
                                   else "group %d" % group,
                                   win_rows / (now - win_t),
                                   edc15fast.fast_stats(link)))
                            win_rows = 0
                            win_t = now
                    except (KLineError, KLineTimeout, OSError) as ex:
                        if self._stop:
                            break
                        self.status.emit("EDC15-fast read error: %s" % ex)
                        time.sleep(0.2)
                edc15fast.fast_stop(link, kwp, fast_baud, self.status.emit)   # back to 10400
                return
            if self._ecu == "ZF6HP-UDS":
                # The 6HP28 does not answer TP 2.0: UDS over ISO-TP 0x7E1 ->
                # 0x7E9, routed by the gateway (the flasher's route). The
                # session opens and owns that route itself.
                self._can = open_j2534(self._port)
                speed, cap = "Low", False
            elif self._transport == "can":
                from ..flash import j2534 as _j
                from ..flash.tp20_transport import CanKLine
                self._can = open_j2534(self._port)
                if isinstance(self._can, _j.BridgePassThru):
                    tp = self._can.open_tp20(dest=self._can_dest, baud=self._can_rate,
                                             params={"block_size": 0x0F},
                                             **self._wire.bridge())
                    link = CanKLine(tp=tp, dest=self._can_dest, log=self.status.emit)
                else:
                    ch = self._can.connect(_j.CAN, self._can_rate)
                    ch.pass_all()
                    ch.clear_rx()
                    link = CanKLine(self._wire.can(ch), dest=self._can_dest,
                                    log=self.status.emit)
                speed, cap = "Low", False        # no elevated K-line baud over CAN
            elif is_j2534(self._port):
                self._can = open_j2534(self._port)
                link = kline_over_j2534(self._can, self._ecu, self._fast_init, self.status.emit,
                                        self._wire.kline())
            else:
                link = KLine(self._port, baud=10400,
                             prefer_fast_init=self._fast_init and self._ecu not in SLOW_INIT_ECUS,
                             on_trace=self._wire.kline())
            self._link = link
            if self._ecu == "ZF6HP-UDS":
                from .zf6hp_uds_live import Zf6hpUdsLiveSession
                sess = Zf6hpUdsLiveSession.over_can(self._can, self._can_rate,
                                                    self.status.emit, self._ecu)
            else:
                sess = _diag.DiagSession(link, self._ecu, self.status.emit)
                sess.fast_kw1281 = True   # KW1281 fast timing, as live data uses
            try:
                sess.connect(speed, cap, is_stop=lambda: self._stop)
            except Exception as ex:
                if not self._stop:      # a Disconnect while connecting is no error
                    self.failed.emit("Could not connect: %s" % ex)
                return
            self._live_timeout(link)
            self.connected.emit(sess.identity, sess.baud)
            # Only when an address-read channel is actually ticked. The AST
            # chain preset that ticked them was removed (2026-10-10, Bear: it
            # never returned anything), and probing on every connect cost a
            # round of requests for nothing.
            self._maybe_probe_memory(sess)
            inflight = None                 # a request_probe being read
            while not self._stop:
                try:
                    with self._lock:
                        logging_ = self._logging
                        paused = self._paused
                        group = self._browse_group
                        chans = list(self._channels)
                        gen = self._gen
                    if paused:
                        sess.keepalive()
                        time.sleep(0.7)
                        continue
                    with self._lock:
                        req, self._probe_req = self._probe_req, None
                    # Also while logging: Start pressed before the first idle
                    # pass would otherwise leave the AST cells N/A all drive.
                    self._maybe_probe_memory(sess)
                    if req is not None and not logging_:
                        inflight = req
                        got = sess.read_groups(req[1], is_stop=lambda: self._stop)
                        inflight = None
                        self.probed.emit(req[0], got)
                        continue
                    if logging_:
                        groups = sorted({c.group for c in chans
                                         if not c.is_memory and not c.is_derived})
                        res = (sess.read_groups(groups, is_stop=lambda: self._stop)
                               if groups else {})
                        texts, values = [], []
                        for c in chans:
                            if c.is_derived:     # worked out below
                                texts.append("N/A")
                                values.append(None)
                                continue
                            if c.is_memory:
                                t, v = self._read_mem(sess, c)
                                texts.append(t)
                                values.append(v)
                                continue
                            cells = res.get(c.group)
                            if cells and c.field < len(cells):
                                cell = cells[c.field]
                                texts.append(cell.text)
                                values.append(cell.value)
                            else:
                                texts.append("N/A")
                                values.append(None)
                        _derived.fill(chans, texts, values)
                        stamp = datetime.now()
                        with self._lock:
                            # Stopped (or restarted) while this row was being
                            # read: it belongs to no file, and must not reach
                            # the chart after Stop either.
                            current = self._logging and self._gen == gen
                            if current and self._writer is not None:
                                self._writer.row(stamp, texts)
                                self.rows += 1
                        if current:
                            self.logged.emit(gen, stamp, texts, values)
                    else:
                        self._browse_read(sess, group)
                except _diag.StopRequested:
                    break
                except (KLineError, OSError, _j2534.J2534Error) as ex:
                    if self._stop:
                        break           # the read was cut short by Disconnect
                    self.status.emit("Lost the ECU (%s) - reconnecting for up to 10 s..." % ex)
                    if not self._reconnect(sess):
                        # Disconnect during the retries is not a failure to report
                        if not self._stop:
                            self.failed.emit("Could not reconnect within 10 seconds.")
                        break
                    self._live_timeout(link)
                    if inflight is not None:
                        # the link dropped in the middle of a probe: ask again
                        # (the pane holds Start until it is answered), unless
                        # a newer one was asked for meanwhile
                        with self._lock:
                            if self._probe_req is None:
                                self._probe_req = inflight
                        inflight = None
        finally:
            self._teardown(sess, link)

    def _fast_union(self, groups):
        """EDC15-fast: ({group: its RAM addresses}, the sorted union of them)
        of ``groups`` -- every group's addresses go out as ONE read (chunked
        at MAX_BURST): a request costs ~180 ms whatever it carries, so two
        groups must not be two requests."""
        from ..edc15 import fastlog15 as _fl
        gaddrs = {g: _fl.read_addrs(self._fast_cells[g])
                  for g in groups if self._fast_cells.get(g)}
        return gaddrs, sorted({a for v in gaddrs.values() for a in v})

    def _fast_read(self, link, kwp, fast_baud, groups, gaddrs, union):
        """EDC15-fast: read ``union`` once and decode each of ``groups``;
        {group: cells} (a group with no reads is left out: N/A, not fake 0s)."""
        from ..flash import diag as _d
        from ..flash import edc15fast
        from ..edc15 import fastlog15 as _fl
        allw = edc15fast.fast_read_group(link, kwp, union, fast_baud) if union else {}
        res = {}
        for g in groups:
            gcells = self._fast_cells.get(g)
            if not gcells:
                continue
            wmap = {a: allw[a] for a in gaddrs.get(g, ()) if a in allw}
            if not wmap:
                continue
            res[g] = _d.parse_cells(_fl.block_body(gcells, wmap), drop_echo=False)
        return res

    def _write_bringup_log(self, res):
        """Write the EDC15-fast bring-up result text to a timestamped .log file.

        Placeholder path: the user's home folder, so the raw capture is kept
        even though this test does not go through the normal logfile writer."""
        import os, tempfile, datetime
        try:
            name = "edc15fast_bringup_%s.log" % datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            path = os.path.join(tempfile.mkdtemp(prefix="ovt-edc15fast-"), name)
            text = res if isinstance(res, str) else res.as_text()
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
            return path
        except Exception:
            return None

    def _live_timeout(self, link):
        """Short reads for live data (see LIVE_READ_TIMEOUT); the connect
        paths put the link back to their own 8 s on every wake-up."""
        try:
            if link is not None and getattr(link, "read_timeout", None) is not None:
                link.read_timeout = LIVE_READ_TIMEOUT
        except Exception:
            pass
        # A J2534 slow-init (ISO9141) channel keeps the 5-baud init's P3_MIN
        # 55 ms / P1_MAX 20 ms on every request: 70 ms on each live read.
        # No-op on any other link.
        try:
            tighten = getattr(link, "set_read_timing", None)
            if tighten is not None:
                tighten()
        except Exception:
            pass

    def _teardown(self, sess, link):
        """Close session, link and device within TEARDOWN_BUDGET. Each step is
        short by itself (DiagSession.close drops the read timeout and skips
        the TP 2.0 stopCommunication; the link close is one channel
        disconnect); the bridge gets what is left of the budget to exit before
        it is killed. A call that hangs inside a DLL anyway is for the GUI's
        Disconnect watchdog (abort_transport)."""
        deadline = time.monotonic() + TEARDOWN_BUDGET
        with self._lock:
            self._close_file()
        try:
            if sess is not None:
                sess.close()
        except Exception:
            pass
        if link is not None:
            try:
                link.close()
            except Exception:
                pass
        if self._can is not None:
            try:
                if isinstance(self._can, _j2534.BridgePassThru):
                    self._can.close(timeout=max(0.5, deadline - time.monotonic()))
                else:
                    self._can.close()
            except Exception:
                pass

    _MEM_PROBE_TRIES = 3

    def _probe_memory(self, sess):
        """Run the probe; True when it reached an answer (works or not),
        False when it failed for a reason that may pass (a link error), in
        which case the caller asks again. Any exception is caught, the
        J2534 driver's included, and reported rather than ending the thread;
        after a few failed tries it gives up and says so."""
        try:
            self._probe_memory_once(sess)
            return True
        except _diag.StopRequested:
            raise
        except Exception as ex:        # noqa: BLE001 -- J2534Error is a plain Exception
            self._mem_probe_fails = getattr(self, "_mem_probe_fails", 0) + 1
            self.mem_bytes = 0
            if self._mem_probe_fails >= self._MEM_PROBE_TRIES:
                self.mem_status = ("The readMemoryByAddress probe failed (%s), so the "
                                   "AST channels cannot be read." % ex)
                self.mem_probed.emit(False, self.mem_status)
                return True
            self.status.emit("Memory probe failed (%s) - trying again." % ex)
            return False

    def _probe_memory_once(self, sess):
        """Settle whether this ECU serves readMemoryByAddress, and at which
        address width, before anything depends on it.

        The decode is proved against a signal a measuring block also reports,
        because an address read that silently returns the wrong thing -- an
        echoed address, a two-byte read of a one-byte signal -- yields numbers
        that look entirely reasonable. Without the control there is no way to
        tell a working read from a plausible one.
        """
        from . import memchan
        self.mem_bytes = 0
        if not getattr(sess, "supports_memory_read", True):
            self.mem_status = "This controller serves no readMemoryByAddress."
            self.mem_probed.emit(False, self.mem_status)
            return
        if not sess.is_kwp2000:
            self.mem_status = "KW1281 has no readMemoryByAddress."
            self.mem_probed.emit(False, self.mem_status)
            return
        name, addr, width, signed, grp, slot = memchan.CONTROLS[0]
        for w in (3, 4, 2):
            try:
                raw = sess.read_memory(addr, width, addr_bytes=w)
            except ValueError:
                continue                     # address will not fit that width
            except (KLineError, OSError):
                raw = None
            if raw is None:
                continue
            by_addr = int.from_bytes(raw, "big", signed=signed)
            cells = None
            try:
                cells = sess.read_group(grp)
            except (KLineError, OSError):
                pass
            by_block = cells[slot].value if cells and len(cells) > slot else None
            if by_block is None:
                continue
            for sc in (1.0, 0.1, 0.01):
                if abs(by_addr * sc - by_block) <= max(2.0, abs(by_block) * 0.02):
                    self.mem_bytes = w
                    self.mem_status = ("Memory reads verified against %s (block %d.%d): "
                                       "%d-byte addressing." % (name, grp, slot + 1, w))
                    self.mem_probed.emit(True, self.mem_status)
                    return
        self.mem_status = ("This ECU does not serve readMemoryByAddress for these "
                           "addresses, so the AST channels cannot be read.")
        self.mem_probed.emit(False, self.mem_status)

    def _read_mem(self, sess, c):
        from . import memchan
        if not getattr(self, "mem_bytes", 0):
            return "N/A", None
        sig = memchan.signal_for(c)
        try:
            raw = sess.read_memory(c.addr, c.width, addr_bytes=self.mem_bytes)
        except (ValueError, KLineError, OSError):
            raw = None
        v = memchan.decode(sig, raw)
        return memchan.text(sig, v), v

    def _reconnect(self, sess):
        deadline = time.time() + 10.0
        while time.time() < deadline and not self._stop:
            try:
                sess.reconnect(is_stop=lambda: self._stop)
                self.status.emit("Reconnected at %d baud." % sess.baud)
                return True
            except Exception:
                time.sleep(0.5)
        return False


# ------------------------------------------------------------------- chart
class StripChart(QtWidgets.QWidget):
    """Time on X, every channel normalised to its own min..max, one colour
    per channel; click sets a cursor (``cursorChanged`` gives the row)."""
    cursorChanged = QtCore.Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(140)
        self.times: List[float] = []
        self.series: List[List[Optional[float]]] = []
        self.names: List[str] = []
        self.units: List[str] = []
        self.window = 0.0            # seconds shown (0 = all)
        self.cursor = -1
        self.hidden = set()
        #: False: rows are still kept, but the strip is not redrawn for them and
        #: shows FROZEN_TEXT instead (the logger's "Live view" switch)
        self.live = True
        self._image = None           # the strip as last drawn (paintEvent copies it)
        self._image_look = None      # what it was drawn for: size, cursor, hidden, ...
        self._image_data = None      # ... and which rows
        self._painted_at = 0.0       # when it was last drawn
        self._row_deadline = None    # see _repaint_soon; None: draw whenever asked
        self.setMouseTracking(False)

    def set_data(self, times, series, names, units=None):
        """``series`` and ``units`` as recorded: each channel is shown in the
        unit chosen for it in Tools > Options > Units (ovtsuite.units)."""
        units = list(units or [""] * len(names))
        self._conv = [_units.conv_for(u) for u in units]
        self.times, self.names = list(times), list(names)
        self.series = [[v if (v is None or c is None) else c.shown(v) for v in s]
                       for s, c in zip(series, self._conv + [None] * len(series))]
        self.units = [c.label if c is not None else u
                      for u, c in zip(units, self._conv)]
        self._row_deadline = None
        self.update()

    def append(self, t, values, age=0.0):
        """Add a row (as recorded; shown in the chosen units).  ``age``:
        seconds since the row was read (the logger's own stamp), so a row
        that reached the window late is not drawn for."""
        self.times.append(t)
        conv = getattr(self, "_conv", ())
        for i, v in enumerate(values):
            if i < len(self.series):
                c = conv[i] if i < len(conv) else None
                self.series[i].append(v if (v is None or c is None)
                                      else c.shown(v))
        if self.window and len(self.times) > 20000:
            self.times = self.times[-10000:]
            self.series = [s[-10000:] for s in self.series]
        self._repaint_soon(age)

    #: the strip is redrawn at most this often while rows arrive: a redraw walks
    #: the visible log in Python, and doing it for every row (5 per second, a
    #: log of thousands of rows) held the GIL against the logging thread -- the
    #: reported rate fell as the graph grew and only recovered when it scrolled.
    REPAINT_MS = 150
    #: a redraw for a row must start within this long of the row being read
    ROW_BUDGET_S = 0.030

    FROZEN_TEXT = "Live view is off: the graph is not drawn. Tick Live view to draw it again."

    def _repaint_soon(self, age=0.0):
        """Ask for a redraw for the row just added -- now, never later.

        A row is read just after the ECU's reply, and the logging thread then
        waits out the gap before its next request (58 ms or more) and sends
        that request a byte at a time from Python.  Drawing holds the
        interpreter; between two of those bytes it stretches the pause, and
        the ECU drops a frame it sees spread out.  So the strip is drawn only
        in that gap: the redraw for a row must start within ROW_BUDGET_S of
        the row being read (``_row_deadline``, checked in paintEvent), a row
        that reached the window later is not drawn for, and any other repaint
        (the window uncovered, say) copies the strip as last drawn.  A later
        row brings the rows skipped here with it; :meth:`flush` draws the last
        of them once rows stop.  (A redraw on a timer 150 ms after the row
        once came while that request went out: with the gap at 150 ms about
        every request after a row was lost, and every retry -- no row, so no
        redraw -- worked.)"""
        if not self.live:
            return
        now = time.monotonic()
        if now - self._painted_at < self.REPAINT_MS / 1000.0:
            return
        if age > self.ROW_BUDGET_S:
            self._row_deadline = 0.0         # nor a redraw still pending for an earlier one
            return
        self._row_deadline = now - max(0.0, age) + self.ROW_BUDGET_S
        self._painted_at = now
        self.update()

    def flush(self):
        """Draw rows a throttled or late redraw skipped (rows have stopped coming)."""
        self._row_deadline = None
        self.update()

    def set_live(self, on):
        """Redraw for every row (True), or keep the rows and show FROZEN_TEXT."""
        on = bool(on)
        if on == self.live:
            return
        self.live = on
        self._row_deadline = None
        self.update()

    def mousePressEvent(self, ev):
        if not self.times:
            return
        x0, x1 = self._xrange()
        w = max(1, self.width() - 12)
        t = x0 + (ev.position().x() - 6) / w * (x1 - x0)
        i = min(range(len(self.times)), key=lambda k: abs(self.times[k] - t))
        self.cursor = i
        self.cursorChanged.emit(i)
        self.update()

    def _xrange(self):
        if not self.times:
            return 0.0, 1.0
        x1 = self.times[-1]
        x0 = self.times[0] if not self.window else max(self.times[0], x1 - self.window)
        if x1 <= x0:
            x1 = x0 + 1.0
        return x0, x1

    def paintEvent(self, _ev):
        dpr = self.devicePixelRatioF()
        look = (self.width(), self.height(), dpr, self.live, self.cursor, self.window,
                tuple(sorted(self.hidden)), id(self.names), self.palette().cacheKey())
        data = (id(self.times), len(self.times))
        if self._image is None or look != self._image_look or (
                data != self._image_data and (self._row_deadline is None
                                              or time.monotonic() <= self._row_deadline)):
            img = QtGui.QImage(max(1, round(self.width() * dpr)),
                               max(1, round(self.height() * dpr)),
                               QtGui.QImage.Format_ARGB32_Premultiplied)
            img.setDevicePixelRatio(dpr)
            ip = QtGui.QPainter(img)
            try:
                self._draw(ip)
            finally:
                ip.end()
            self._image, self._image_look, self._image_data = img, look, data
            self._painted_at = time.monotonic()
        p = QtGui.QPainter(self)
        p.drawImage(0, 0, self._image)
        p.end()

    def _draw(self, p):
        """Draw the strip with ``p`` (on the image paintEvent keeps)."""
        p.setRenderHint(QtGui.QPainter.Antialiasing)
        p.setFont(self.font())
        p.fillRect(self.rect(), self.palette().base())
        W, H = self.width(), self.height()
        if not self.live or not self.times or not self.series:
            p.setPen(self.palette().text().color())
            p.drawText(self.rect(), QtCore.Qt.AlignCenter,
                       "No data" if self.live else self.FROZEN_TEXT)
            return
        x0, x1 = self._xrange()
        left, top, right, bottom = 6, 18, W - 6, H - 16
        gw, gh = right - left, bottom - top
        pen = QtGui.QPen(QtGui.QColor(128, 128, 128, 70))
        p.setPen(pen)
        for k in range(1, 4):
            y = top + gh * k / 4
            p.drawLine(left, y, right, y)
        # first sample on screen; times only grow, so bisect rather than walk
        # from the start on every repaint of a long log
        start = min(bisect.bisect_left(self.times, x0), len(self.times) - 1)
        legend_x = left
        for i, s in enumerate(self.series):
            col = PALETTE[i % len(PALETTE)]
            if i in self.hidden:
                continue
            vals = [v for v in s[start:] if v is not None]
            if not vals:
                continue
            lo, hi = min(vals), max(vals)
            if hi <= lo:
                hi = lo + 1.0
            path = QtGui.QPainterPath()
            started = False
            n_vis = len(self.times) - start
            if n_vis > 2 * max(1, int(gw)):
                # more samples than pixels: one column per pixel (first, lowest,
                # highest, last of its samples), not a segment per sample
                cols = max(1, int(gw))
                step = n_vis / cols
                for b in range(cols):
                    a = start + int(b * step)
                    e = min(len(self.times), start + int((b + 1) * step))
                    seg = [v for v in s[a:e] if v is not None]
                    if not seg:
                        started = False
                        continue
                    x = left + (self.times[a] - x0) / (x1 - x0) * gw
                    for v in (seg[0], min(seg), max(seg), seg[-1]):
                        y = bottom - (v - lo) / (hi - lo) * gh
                        if not started:
                            path.moveTo(x, y)
                            started = True
                        else:
                            path.lineTo(x, y)
            else:
                for k in range(start, len(self.times)):
                    v = s[k] if k < len(s) else None
                    if v is None:
                        started = False
                        continue
                    x = left + (self.times[k] - x0) / (x1 - x0) * gw
                    y = bottom - (v - lo) / (hi - lo) * gh
                    if not started:
                        path.moveTo(x, y)
                        started = True
                    else:
                        path.lineTo(x, y)
            # one device pixel wide: an antialiased line any wider is stroked as
            # an outline, ~45x the time on a near-flat cell at idle, whose jitter
            # the min..max scaling stretches to the full height (about 200 ms
            # against 4 for a 30 s strip of 9 cells)
            line = QtGui.QPen(col, 1)
            line.setCosmetic(True)
            p.setPen(line)
            p.drawPath(path)
            name = self.names[i] if i < len(self.names) else "ch%d" % i
            at = self.cursor if 0 <= self.cursor < len(s) else len(s) - 1
            last = s[at] if s and s[at] is not None else None
            txt = "%s %s" % (name.split(" (")[0], ("%g" % last) if last is not None else "")
            p.setPen(col)
            fm = p.fontMetrics()
            p.drawText(legend_x, 13, txt)
            legend_x += fm.horizontalAdvance(txt) + 14
        if 0 <= self.cursor < len(self.times):
            x = left + (self.times[self.cursor] - x0) / (x1 - x0) * gw
            p.setPen(QtGui.QPen(self.palette().text().color(), 1, QtCore.Qt.DashLine))
            p.drawLine(x, top, x, bottom)
        p.setPen(self.palette().text().color())
        p.drawText(left, H - 3, "%.1f s" % x0)
        t = "%.1f s" % x1
        p.drawText(right - p.fontMetrics().horizontalAdvance(t), H - 3, t)


# ------------------------------------------------------------ connection bar
class ConnectionBar(QtWidgets.QWidget):
    """Port / ECU / speed pickers shared by the logging and DTC dialogs.

    ``scope`` separates one bar's remembered selections from another's. Dual
    logging needs it: with a single flat settings group both panes restored the
    same keys, so the transmission pane came up holding the engine's cable and
    whichever connected last overwrote the other's transport. Each module slot
    gets its own scope, and within a scope the cable is remembered per
    (controller, transport) -- switching K-line to CAN brings back the device
    last used on CAN rather than leaving a serial port selected.
    """

    def __init__(self, window=None, parent=None, scope="a"):
        super().__init__(parent)
        self._scope = str(scope)
        self._restoring = False
        # Nothing may be persisted while __init__ is still assembling the bar.
        # This is what defeated the per-scope keying added on 2026-10-09: the
        # construction-time ``_ecu_changed()`` below runs BEFORE
        # ``restore_settings()`` and used to call ``save_settings()`` with the
        # default transport, default controller and default port -- so every
        # dialog open overwrote the stored selections, and the restore two
        # lines later read back the defaults it had just written. The keys were
        # right; the data was already gone.
        self._ready = False
        h = QtWidgets.QHBoxLayout(self)
        h.setContentsMargins(0, 0, 0, 0)
        self.transport_box = QtWidgets.QComboBox()
        self.transport_box.addItem("K-line", "kline")
        self.transport_box.addItem("CAN-Bus", "can")
        self.transport_box.currentIndexChanged.connect(self._transport_changed)
        h.addWidget(self.transport_box)
        self.port_lbl = QtWidgets.QLabel("Port:")
        h.addWidget(self.port_lbl)
        self.port_box = QtWidgets.QComboBox()
        # a cable's full description ("FTDI:A50285BI -- FT232R USB UART, S/N ...") is
        # long: the box may be narrower than it, never force the dialog wider
        self.port_box.setSizeAdjustPolicy(
            QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.port_box.setMinimumContentsLength(14)
        self._last_port_key = None
        h.addWidget(self.port_box, 1)
        rb = QtWidgets.QPushButton("Refresh")
        rb.clicked.connect(self.refresh_ports)
        h.addWidget(rb)
        self.can_rate = QtWidgets.QComboBox()
        for r in (500000, 250000, 125000):
            self.can_rate.addItem("%d" % r, r)
        self.can_rate.setVisible(False)
        h.addWidget(self.can_rate)
        h.addWidget(QtWidgets.QLabel("  ECU:"))
        self.ecu_box = QtWidgets.QComboBox()
        self.ecu_box.addItems(list(ECUS))
        self.ecu_box.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.ecu_box.setMinimumContentsLength(7)
        h.addWidget(self.ecu_box)
        self.speed_lbl = QtWidgets.QLabel("  Speed:")
        h.addWidget(self.speed_lbl)
        self.speed_box = QtWidgets.QComboBox()
        self.speed_box.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToContents)
        h.addWidget(self.speed_box)
        self.fast_disable_chk = QtWidgets.QCheckBox("Disable Fast Init")
        self.fast_disable_chk.setChecked(False)
        self.fast_disable_chk.setToolTip(
            "By default K-line uses ISO 14230 fast init (break pulse on a serial cable; "
            "hardware on a J2534 device), which the later CAN-init-only EDC16 ECUs need. "
            "Check this to force the 5-baud slow init instead (older ECUs, or a J2534 "
            "device whose fast init gets no answer).")
        h.addWidget(self.fast_disable_chk)
        self.refresh_ports()
        self.port_box.currentIndexChanged.connect(self._port_changed)
        self.ecu_box.currentIndexChanged.connect(self._ecu_changed)
        # Persist on change rather than only on connect. Picking a transport
        # or a cable and then not connecting used to be forgotten entirely.
        self.can_rate.currentIndexChanged.connect(lambda *_: self.save_settings())
        self.speed_box.currentIndexChanged.connect(lambda *_: self.save_settings())
        self._ecu_changed()
        self.restore_settings()                      # last-used selections become defaults
        # ...and then the open calibration overrides them. The tab you are in is
        # a stronger signal than what you last logged: open the logger from a TCU
        # tab and you mean the TCU. This must run AFTER restore_settings, which is
        # what was wrong before -- the EDC15 default this replaces was applied
        # before the restore and so was silently undone by it. restore_settings
        # also deliberately never restores ZF6HP, so without this the TCU could
        # only ever be selected by hand.
        self.default_from_platform(getattr(window, "primary", None))
        # Assembly done: user changes from here on are real choices worth
        # remembering. Everything above was a default being applied.
        self._ready = True

    def set_ecu_quietly(self, name) -> bool:
        """Select a controller WITHOUT persisting it.

        For a choice the dialog makes on the user's behalf -- the second dual
        pane taking the controller the first one is not using. Persisting that
        would let an automatic default overwrite the controller the user picked
        by hand last time.
        """
        i = self.ecu_box.findText(name)
        if i < 0 or i == self.ecu_box.currentIndex():
            return False
        was, self._ready = self._ready, False
        try:
            self.ecu_box.setCurrentIndex(i)
        finally:
            self._ready = was
        return True

    def _remember_port(self, *_):
        from ..flash.gui_flash import _port_key
        self._last_port_key = _port_key(self.port_box.currentData())
        self.save_settings()

    def transport_kind(self):
        tb = getattr(self, "transport_box", None)
        return tb.currentData() if tb is not None else "kline"

    def is_can(self):
        return self.transport_kind() == "can"

    def _transport_changed(self, *_):
        kind = self.transport_kind()
        can = kind == "can"
        self.port_lbl.setText("Device:" if can else "Port:")
        self.can_rate.setVisible(can)
        # Which ECUs this transport can reach. The box used to be forced to
        # EDC16 and disabled on CAN, which is how every CAN log session ended
        # up opening TP2.0 to logical address 0x01 whatever the user wanted.
        allowed = CAN_ECUS if can else KLINE_ECUS
        want = self.ecu_box.currentText()
        self.ecu_box.blockSignals(True)
        self.ecu_box.clear()
        self.ecu_box.addItems(list(allowed))
        self.ecu_box.setCurrentText(want if want in allowed else allowed[0])
        self.ecu_box.blockSignals(False)
        self.ecu_box.setEnabled(True)
        self.fast_disable_chk.setVisible(not can and self.ecu() not in SLOW_INIT_ECUS)  # K-line, fast-init units only
        self.refresh_ports()                         # rebuilds ports -> _port_changed
        if hasattr(self, "speed_box"):
            self._ecu_changed()                      # signals were blocked above
        # The cable is per (controller, transport): switching to CAN should
        # bring back the J2534 device last used there, not leave the serial
        # port that K-line was on.
        self._restore_port_for(self.ecu(), kind)
        self.save_settings()

    def _port_changed(self, *_):
        self._remember_port()
        if not hasattr(self, "fast_disable_chk"):
            return
        self._apply_fast_init_default()
        self._rebuild_speeds()

    def _apply_fast_init_default(self):
        """Fast-init default follows the ECU (and cable): EDC15 uses 5-baud SLOW init
        on any cable; EDC16 uses fast init first, on any cable, and the user may
        switch it off."""
        if not hasattr(self, "fast_disable_chk") or self.is_can():
            return
        # EDC15 is always 5-baud slow init (KW1281 has no fast init, and an
        # EDC15 must not be sent one) -- no option shown, as in the flasher.
        self.fast_disable_chk.setVisible(self.ecu() not in SLOW_INIT_ECUS)
        if self.ecu() in SLOW_INIT_ECUS:
            self.fast_disable_chk.setChecked(True)
            self.fast_disable_chk.setEnabled(False)
        else:
            self.fast_disable_chk.setChecked(False)  # EDC16: fast init default
            self.fast_disable_chk.setEnabled(True)

    def is_tcu(self) -> bool:
        """True when the transmission controller is the logging target.

        Its measuring blocks are fixed by the controller software -- there is
        no block map in a .6hp calibration to read them from -- so the dialog
        names channels and plans presets from msblock6hp instead of from
        whatever file happens to be open."""
        return self.ecu() == "ZF6HP"

    def _ecu_changed(self):
        # A different controller has its own remembered cable, CAN rate and
        # speed -- switching EDC16 to ZF6HP should not keep the engine's.
        if not self._restoring:
            self._recall_module(QtCore.QSettings(*branding.QSETTINGS), self.ecu())
            self.save_settings()
        # The speed picker raises the K-LINE baud, so it does not belong to
        # anything reached over CAN. On an EDC15 it chooses between the stock
        # KW1281 logger (Low) and fast logging (Medium), which engages only for a
        # patched ECU whose matching binary is open (see _fast_gate).
        fixed = self.ecu() in ("ZF6HP", "ZF6HP-UDS", "Aisin TRx")
        self.speed_box.setVisible(not fixed and not self.is_can())
        self.speed_lbl.setVisible(not fixed and not self.is_can())
        self._rebuild_speeds()
        edc15 = self.ecu() == "EDC15"
        tip = ("Low: standard EDC15 logging (KW1281, works on any ECU).\n"
               "Medium: fast logging at 38400 baud.  High: fast logging at 125000 "
               "baud.  Used automatically when the open binary carries the OVT "
               "fast-logging patch and matches the ECU; otherwise the logger "
               "falls back to Low and says why.") if edc15 else ""
        self.speed_box.setToolTip(tip)
        self.speed_lbl.setToolTip(tip)
        self._apply_fast_init_default()              # EDC15 -> slow init default

    def _rebuild_speeds(self):
        """Speed list for the current cable: drop High (244898) on a CH340/CH341 or
        J2534 cable (Medium-capped)."""
        labels, keys = list(SPEED_LABELS), list(SPEED_KEYS)
        if self.ecu() == "EDC15":
            # EDC15 fast logging: Low = standard logger, Medium 38400, High 125000
            # -- rates the ECU's own S0BG reload sets, so no cable cap applies.
            try:
                from ..edc15 import fasthook
                labels = list(fasthook.EDC15_SPEED_LABELS)
            except ImportError:         # EDC15 module not installed: stock list
                pass
        elif not cable_allows_high(self.port_box.currentData()):
            labels, keys = labels[:2], keys[:2]
        prev = self.speed_box.currentData()
        self.speed_box.blockSignals(True)
        self.speed_box.clear()
        for lbl, key in zip(labels, keys):
            self.speed_box.addItem(lbl, key)
        idx = next((i for i in range(self.speed_box.count())
                    if self.speed_box.itemData(i) == prev), 1 if len(keys) > 1 else 0)
        self.speed_box.setCurrentIndex(min(idx, self.speed_box.count() - 1))
        self.speed_box.blockSignals(False)

    def refresh_ports(self):
        from ..flash.gui_flash import _port_key, _can_devices
        prev = getattr(self, "_last_port_key", None) or _port_key(self.port_box.currentData())
        self.port_box.blockSignals(True)
        self.port_box.clear()
        if self.transport_kind() == "can":
            devs, empty = _can_devices(), "(no CAN interface found)"
        else:
            devs, empty = kline_devices(), "(no serial ports or interfaces found)"
        if not devs:
            hint = no_device_hint()
            self.port_box.addItem(empty[:-1] + " -- OpenPort: %s)" % hint if hint else empty, None)
        for data, label in devs:
            self.port_box.addItem(label, data)
        if prev is not None:
            for i in range(self.port_box.count()):
                if _port_key(self.port_box.itemData(i)) == prev:
                    self.port_box.setCurrentIndex(i)
                    break
        self.port_box.blockSignals(False)
        self._last_port_key = _port_key(self.port_box.currentData())
        self._port_changed()

    def port(self):
        return self.port_box.currentData()

    def ecu(self):
        return self.ecu_box.currentText()

    def can_dest(self):
        """TP2.0 logical address for the selected ECU.

        Read from the flash side's ``_CAN_DEST`` rather than copied, so the
        two cannot drift apart. 0x01 stays the fallback: it is the engine ECU
        and what every caller assumed before this existed.
        """
        from ..flash.gui_flash import _CAN_DEST
        return _CAN_DEST.get(self.ecu(), 0x01)

    def speed(self):
        return self.speed_box.currentData() or "Medium"

    def fast_init(self):
        """K-line fast init: on unless the checkbox is ticked (a J2534 device does
        it in hardware, a serial cable with a break pulse).  Meaningless over CAN."""
        if self.is_can() or self.ecu() == "EDC15":
            return False                 # EDC15: always 5-baud slow init
        return not self.fast_disable_chk.isChecked()

    def cap_high(self):
        p = self.port()
        if self.transport_kind() != "kline" or not isinstance(p, str):
            return False                             # these quirks apply to a serial cable
        return bool(p) and (_diag.cable_is_ch34x(p) or _ftdi.is_hex_usb(p))

    def set_enabled_all(self, on):
        for w in (self.port_box, self.ecu_box, self.speed_box, self.transport_box,
                  self.can_rate, self.fast_disable_chk):
            w.setEnabled(on)
        if on:
            self._transport_changed()

    #: calibration platform -> the entry in ecu_box that matches it. "hvac" is
    #: absent on purpose: the Climatronic is not a logging target here, so a
    #: session on one leaves whatever was restored alone.
    PLATFORM_ECU = {"zf6hp": "ZF6HP", "edc15": "EDC15", "edc16": "EDC16"}

    def default_from_platform(self, session) -> bool:
        """Point the ECU box at whatever the open calibration actually is.

        Returns True when it changed the selection. Falls back to the legacy
        ``is_edc15`` flag if ``platform`` is missing, so a restored snapshot
        that predates the attribute still gets the EDC15 default it used to.
        """
        plat = (getattr(session, "platform", None) or "").lower()
        name = self.PLATFORM_ECU.get(plat)
        if name is None and getattr(session, "is_edc15", False):
            name = "EDC15"
        if name is None or name == self.ecu_box.currentText():
            return False
        # (on the transport that controller was last used on -- a ZF6HP is
        # not even in the K-line list, so this used to leave it unselected)
        return self.select_module(name)

    # ---- persisted settings (shared by the logging + DTC dialogs) ----
    def _key(self, *parts):
        return "conn/%s/%s" % (self._scope, "/".join(str(x) for x in parts))

    def save_settings(self):
        """Remember the selections. Called on every change, not only on
        connect: a transport picked and then not connected was forgotten,
        which is most of why it never seemed to stick."""
        if self._restoring or not self._ready:
            return
        from ..flash.gui_flash import _port_key
        s = QtCore.QSettings(*branding.QSETTINGS)
        tr, ecu = self.transport_kind(), self.ecu()
        s.setValue(self._key("transport"), tr)
        s.setValue(self._key("ecu"), ecu)
        # The cable belongs to the (controller, transport) pair, not to the bar.
        key = _port_key(self.port_box.currentData())
        if key is not None:
            s.setValue(self._key("port", ecu, tr), repr(key))
        s.setValue(self._key("speed", ecu), self.speed_box.currentData() or "Medium")
        s.setValue(self._key("can_rate"), self.can_rate.currentData() or 500000)
        # and each controller's own: the engine on K-line and the gearbox on
        # CAN come back as they were, whichever was used last
        s.setValue(self._key("transport_of", ecu), tr)
        if tr == "can":
            s.setValue(self._key("can_rate_of", ecu),
                       self.can_rate.currentData() or 500000)
        s.sync()

    def select_module(self, name) -> bool:
        """Point this bar at controller ``name`` with ITS remembered setup:
        the transport it was last used on (or one that reaches it), its CAN
        rate, cable and K-line speed. True when it is selected."""
        s = QtCore.QSettings(*branding.QSETTINGS)
        reach = [t for t, lst in (("kline", KLINE_ECUS), ("can", CAN_ECUS))
                 if name in lst]
        if not reach:
            return False
        want_tr = s.value(self._key("transport_of", name))
        if want_tr not in reach:
            want_tr = self.transport_kind() if self.transport_kind() in reach \
                else reach[0]
        was = self._restoring
        self._restoring = True
        try:
            if want_tr != self.transport_kind():
                i = self.transport_box.findData(want_tr)
                if i >= 0:
                    self.transport_box.setCurrentIndex(i)   # rebuilds the list
            j = self.ecu_box.findText(name)
            if j < 0:
                return False
            if j != self.ecu_box.currentIndex():
                self.ecu_box.setCurrentIndex(j)
            self._recall_module(s, name)
        finally:
            self._restoring = was
        self.save_settings()
        return True

    def _recall_module(self, s, name):
        cr = s.value(self._key("can_rate_of", name))
        if cr not in (None, ""):
            try:
                j = self.can_rate.findData(int(cr))
            except (TypeError, ValueError):
                j = -1
            if j >= 0:
                self.can_rate.setCurrentIndex(j)
        sp = s.value(self._key("speed", name))
        if sp:
            j = self.speed_box.findData(sp)
            if j >= 0:
                self.speed_box.setCurrentIndex(j)
        self._restore_port_for(name, self.transport_kind())

    def _restore_port_for(self, ecu, transport):
        """Select the cable last used for this controller on this transport."""
        from ..flash.gui_flash import _port_key
        s = QtCore.QSettings(*branding.QSETTINGS)
        want = s.value(self._key("port", ecu, transport))
        if not want:
            return False
        for i in range(self.port_box.count()):
            if repr(_port_key(self.port_box.itemData(i))) == want:
                if i != self.port_box.currentIndex():
                    self.port_box.setCurrentIndex(i)
                self._last_port_key = _port_key(self.port_box.currentData())
                return True
        return False

    def restore_settings(self):
        s = QtCore.QSettings(*branding.QSETTINGS)
        self._migrate_flat_settings(s)
        tr = s.value(self._key("transport"))
        ecu = s.value(self._key("ecu"))
        cr = s.value(self._key("can_rate"))
        self._restoring = True
        try:
            # Transport FIRST: it rebuilds the controller list and the port
            # list, so choosing it afterwards would discard both.
            if tr in ("kline", "can"):
                i = self.transport_box.findData(tr)
                if i >= 0:
                    self.transport_box.setCurrentIndex(i)
            if ecu and self.ecu_box.findText(ecu) >= 0:
                self.ecu_box.setCurrentText(ecu)
            if cr not in (None, ""):
                try:
                    j = self.can_rate.findData(int(cr))
                except (TypeError, ValueError):
                    j = -1
                if j >= 0:
                    self.can_rate.setCurrentIndex(j)
            sp = s.value(self._key("speed", self.ecu()))
            if sp:
                j = self.speed_box.findData(sp)
                if j >= 0:
                    self.speed_box.setCurrentIndex(j)
            self._restore_port_for(self.ecu(), self.transport_kind())
        finally:
            self._restoring = False
        # fast/slow init is derived from the ECU (EDC15 -> slow), not restored

    def _migrate_flat_settings(self, s):
        """Carry the old single flat ``conn/*`` group into this scope once, so
        an upgrade does not lose the cable the user had selected."""
        if s.value(self._key("migrated")):
            return
        s.setValue(self._key("migrated"), True)
        tr = s.value("conn/transport")
        ecu = s.value("conn/ecu")
        port = s.value("conn/port")
        if tr in ("kline", "can") and not s.value(self._key("transport")):
            s.setValue(self._key("transport"), tr)
        if ecu and not s.value(self._key("ecu")):
            s.setValue(self._key("ecu"), ecu)
        if port and ecu and tr and not s.value(self._key("port", ecu, tr)):
            s.setValue(self._key("port", ecu, tr), port)
        for k in ("speed", "can_rate"):
            v = s.value("conn/%s" % k)
            if v in (None, ""):
                continue
            if k == "can_rate":
                if not s.value(self._key("can_rate")):
                    s.setValue(self._key("can_rate"), v)
            elif ecu and not s.value(self._key("speed", ecu)):
                s.setValue(self._key("speed", ecu), v)


# ----------------------------------------------------------------- dialog
# ------------------------------------------------- one controller's own side
class ConnPane(QtWidgets.QWidget):
    """Everything that belongs to ONE controller: its cable and transport, its
    measuring-block map, the cells picked for logging, the worker and the file.

    Two of these run side by side for dual logging. They share nothing: the
    engine on K-line and the transmission on CAN are separate physical layers,
    so neither contends with the other and each keeps its own sample rate. The
    only shared things are the status line and the log viewer, which the dialog
    owns.

    Each pane binds to the workspace tab holding ITS controller's binary rather
    than to whichever tab happens to be in front -- see :meth:`_workspace`.
    """

    #: status text for the dialog's shared line, already labelled
    status_msg = QtCore.Signal(str)
    #: a finished log file, for the viewer tab
    log_finished = QtCore.Signal(str)
    #: connected / logging state changed, so the master buttons can follow
    state_changed = QtCore.Signal()

    #: ConnectionBar's controller names to ``TunerSession.platform``
    PLATFORM_OF_ECU = {"ZF6HP": "zf6hp", "EDC15": "edc15", "EDC16": "edc16"}

    #: every live pane, so default log names never collide between them
    _panes_alive = weakref.WeakSet()

    def __init__(self, window, default_ecu=None, parent=None, scope="a"):
        super().__init__(parent)
        ConnPane._panes_alive.add(self)
        self._window = window
        self._scope = scope
        self._worker: Optional[LogWorker] = None
        self._fast_active = False      # this session runs EDC15 fast logging
        self._channels: List[_lf.Channel] = []
        # The recording in progress: set by Start, cleared the moment it is
        # stopped -- so a session that ends later (Disconnect after Stop)
        # does not hand the same log on a second time.
        self._log_path = ""
        self._rec_gen = 0               # LogWorker generation of that recording
        self._rec_base = None           # (monitor time, row stamp) of the recording's first row
        self._t0 = None
        # The live monitor (before and between recordings): its own clock,
        # started with the first monitored pass of a connection and never
        # reset by Start / Stop, so the strip chart runs on across both.
        self._mon_t0 = None             # time.monotonic() of that first pass
        self._mon_gen = 0               # LogWorker monitor generation in force
        self._chart_sig = None          # what the chart's series are (see _sync_monitor_chart)
        self._live = _lf.DataLog()
        self._hz = RateMeter()          # readings per second, while connected
        self._fast_notes = _fn.SessionNotes()   # EDC15-fast messages, kept as an attachment
        self._last_log_file = ""        # the last log recorded to a file (notes go beside it)
        self._logging = False           # real state, not read back off a button
        self._mem_state = None          # what the 0x23 probe said, once connected
        #: controller -> the identity it reported on its last connect. Kept
        #: after Disconnect so the cells stay named; with no binary open, it
        #: is what the measuring-block catalogue is looked up by.
        self._ecu_ident: dict = {}
        # Optimised logging blocks (Tools > Build logging blocks, see
        # datalog.blockpack): the layout the chosen preset reads, and what the
        # ECU answered when those blocks were read once on this connection.
        self._opt = None                # (preset key, blockpack Optimised) in use
        self._probe_state: dict = {}    # (key, groups) -> (ok, why)
        self._probe_token = 0
        self._probing = None            # (token, state key) awaiting the answer
        self._probe_unserved: set = set()   # groups that failed, this connection

        v = QtWidgets.QVBoxLayout(self)
        v.setContentsMargins(4, 4, 4, 4)
        self.conn = ConnectionBar(window, scope=scope)
        if default_ecu:
            # Quietly: this is the dialog pairing the two panes, not the user
            # choosing, so it must not overwrite the remembered controller.
            self.conn.set_ecu_quietly(default_ecu)
        v.addWidget(self.conn)
        row = QtWidgets.QHBoxLayout()
        self.connect_btn = QtWidgets.QPushButton("Connect")
        self.connect_btn.clicked.connect(self._toggle_connect)
        row.addWidget(self.connect_btn)
        self.ident = QtWidgets.QLabel("Not connected.")
        self.ident.setStyleSheet("color: gray")
        row.addWidget(self.ident, 1)
        v.addLayout(row)

        self._namer = self._namer_for()
        self._namer_sig_cur = self._namer_sig()
        v.addWidget(self._build_body(), 1)
        self.conn.ecu_box.currentIndexChanged.connect(lambda *_: self._sync_namer())
        # EDC16 <-> EDC15 can keep the same namer key, so the presets follow
        # the controller directly.
        self.conn.ecu_box.currentIndexChanged.connect(
            lambda *_: (self._fill_presets(), self._say_presets()))
        self._sync_namer()

    # ---- identity -----------------------------------------------------
    def title(self) -> str:
        """The tab label: the controller selected right now, so the tab says
        what it is without being opened."""
        return self.conn.ecu() or "Controller"

    def is_connected(self) -> bool:
        return self._worker is not None

    def is_logging(self) -> bool:
        """Whether this connection is writing rows.

        Was derived from ``stop_btn.isEnabled()``, which is a view of the
        state and not the state: ``_set_logging_ui`` flips the button before
        the rest of the stop has run, so a master Stop iterating the panes saw
        the first one as already stopped while it still held an open file."""
        return self._worker is not None and self._logging

    def _say(self, msg):
        self.status_msg.emit(msg)

    # ---- which binary names the cells ---------------------------------
    def _workspace(self):
        """The open tab whose binary belongs to THIS pane's controller.

        The old single-connection dialog followed ``window.primary`` -- the tab
        in front -- which was right when there was one connection and wrong as
        soon as there are two: the transmission pane would rename its cells
        from the engine file merely because that tab was selected. Matching on
        ``platform`` binds each pane to its own file instead, and it is also
        what names the log (one file per binary, as asked).
        """
        want = self.PLATFORM_OF_ECU.get(self.conn.ecu())
        try:
            spaces = self._window.workspaces()
        except Exception:
            spaces = []
        for ws in spaces:
            prim = getattr(ws, "primary", None)
            plat = (getattr(prim, "platform", None) or "").lower() if prim is not None else ""
            if want and plat == want:
                return ws
        # No tab holds that controller's file: fall back to the active tab, so
        # hand-picked cells and manual group numbers still work unnamed.
        return getattr(self._window, "current", None)

    def _primary(self):
        ws = self._workspace()
        if ws is not None:
            return getattr(ws, "primary", None)
        return getattr(self._window, "primary", None)

    def _is_tcu(self) -> bool:
        return bool(getattr(self, "conn", None)) and self.conn.is_tcu()

    def _recipes(self):
        """The preset list for the selected controller."""
        from ..logtune.roles import RECIPES, TCU_RECIPES
        ecu = self.conn.ecu()
        if ecu == "ZF6HP":
            return TCU_RECIPES
        if ecu == "EDC16":
            return RECIPES
        if ecu == "EDC15":
            # the engine recipes, where this ECU's blocks carry their needs
            # (message-number keys -- see edc15.msblock15.MESSAGE_KEYS)
            # plus the EDC15 presets (limiters, timing, EGR, glow, ...)
            from ..logtune.roles import recipes_for, EDC15_RECIPES
            return recipes_for(getattr(self, "_namer", None),
                               tuple(RECIPES) + tuple(EDC15_RECIPES))
        return []                        # see _no_presets_why

    def _no_presets_why(self) -> str:
        """Why the selected controller has no presets ("" when it has some).
        Presets are planned from the signal identities the namer resolves; the
        engine recipes are EDC16 A2L signals, which no other controller carries."""
        ecu = self.conn.ecu()
        if ecu == "EDC15":
            if self._recipes():
                return ""
            why = ("none of its named cells carries what the engine presets need "
                   "(engine speed, injected quantity and the like are keyed on the "
                   "ECU's message numbers, so open the car's file or connect to "
                   "name them)")
        elif ecu == "ZF6HP-UDS":
            why = "no preset has been written for the 6HP28 DIDs yet"
        elif ecu == "Aisin TRx":
            why = "its measuring-block map is not known yet, so its cells are unnamed"
        else:
            return ""
        return "No presets for %s: %s. Tick the cells to log by hand." % (ecu, why)

    def _namer_for(self):
        if self._is_tcu():
            from .msblock6hp import Blocks6hp
            return Blocks6hp()
        if self.conn.ecu() == "ZF6HP-UDS":
            from .zf6hp_uds_live import Blocks6hpUds
            return Blocks6hpUds()
        if self.conn.ecu() == "Aisin TRx":
            # No 09D measuring-block map exists in the binary yet (the firmware
            # descriptor table still has to be located), so name columns
            # generically ("Group N / Cell M") rather than off whatever
            # unrelated calibration happens to be open. A ChannelNamer with no
            # session reports available=False, which gives exactly that.
            return ChannelNamer(None)
        self._binary_note = ""
        ecu = self.conn.ecu()
        prim = self._primary()
        plat = _binary_platform(prim)
        n = ChannelNamer(None)       # nothing names the cells: "Group N / Cell M"
        if plat is not None and plat != ecu:
            # an EDC15 file cannot name EDC16 cells, nor the reverse: the
            # group numbers mean different things on the two
            self._binary_note = ("The open file is an %s binary, so it does not name "
                                 "this %s's cells." % (plat, ecu))
        elif plat is not None:
            ident = self._ecu_identity()
            n = ChannelNamer(prim, identity=ident if ecu == "EDC15" else "")
            if n.available:
                self._binary_note = _identity_note(prim, ecu, ident, n)
                return n                 # the binary always wins
        # No binary that can name these blocks: the catalogue -- the entry for
        # the software the ECU reported, else its part number's, else the
        # platform's generic layout (also before connecting)
        cat = _msbcat.namer_for(self.conn.ecu(), self._ecu_identity())
        return cat if cat is not None else n

    def _ecu_identity(self) -> str:
        """What the selected controller reported on its last connect ("")."""
        return self._ecu_ident.get(self.conn.ecu(), "")

    def _namer_sig(self):
        """What the namer depends on, so a change rebuilds it and nothing else
        does. A fixed-catalogue controller (6HP19, 6HP28, Aisin) keys on the
        controller alone; a binary-named one keys on which binary is in front."""
        ecu = self.conn.ecu()
        if ecu in ("ZF6HP", "ZF6HP-UDS", "Aisin TRx"):
            return (ecu,)
        # ...and on the reported identity, which names them when no binary can
        return ("binary", id(self._primary()), ecu, self._ecu_identity())

    def _sync_namer(self):
        """Follow this pane's own controller and binary. Not while logging:
        the running log's columns were named from the binary it started with.
        Connected but not recording is fine -- that is when the identity
        arrives, and the cells are only handed over at Start."""
        if self._logging:
            return False
        want = self._namer_sig()
        prev = getattr(self, "_namer_sig_cur", None)
        if want == prev:
            return False
        self._namer = self._namer_for()
        self._namer_sig_cur = want
        # the two must never disagree -- and EDC15's presets depend on what
        # this namer's cells carry, so refill on every namer change
        self._fill_presets()
        self._fill_groups()
        self._channels = [c if c.is_derived else self._namer.channel(c.group, c.field)
                          for c in self._channels]
        self._refresh_sel()
        self._fill_browse(self._current_group(), None)
        self._set_default_path()
        self.state_changed.emit()        # the tab label follows the controller
        return True

    # ---- the body -----------------------------------------------------
    def _build_body(self):
        w = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)

        # browse
        left = QtWidgets.QWidget()
        lv = QtWidgets.QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        gr = QtWidgets.QHBoxLayout()
        gr.addWidget(QtWidgets.QLabel("Group:"))
        self.group_box = QtWidgets.QComboBox()
        self.group_box.setEditable(False)
        gr.addWidget(self.group_box, 1)
        self.group_spin = QtWidgets.QSpinBox()
        self.group_spin.setRange(1, 255)
        self.group_spin.setToolTip("Any group number, including ones the binary lists as empty")
        gr.addWidget(self.group_spin)
        lv.addLayout(gr)
        # Tick or untick every cell of the group in one go -- a check box
        # above the table, as the app's other table options are. Shows a
        # partial tick while only some of the group's cells are logged.
        self.browse_all = QtWidgets.QCheckBox("Log every cell of this group")
        self.browse_all.setToolTip("Tick every cell of the group shown; untick to "
                                   "take them all out again")
        self.browse_all.clicked.connect(self._browse_all_clicked)
        lv.addWidget(self.browse_all)
        self.browse = QtWidgets.QTableWidget(0, 3)
        self.browse.setHorizontalHeaderLabels(["Log", "Cell", "Value"])
        self.browse.verticalHeader().setVisible(False)
        # the Log column holds only a check box; the others are dragged
        # wider or narrower by their headings, the last takes the rest
        _resizable_columns(self.browse, [_check_col_width(self.browse), 280, None],
                           fill=1, last_min=self._value_col_min(self.browse))
        # never narrower than its columns need: a narrow pane cut the Value column off
        # and gave the table a sideways scroll bar
        fit = self.browse._fit_columns
        self.browse.setMinimumWidth(
            self.browse.horizontalHeader().sectionSize(0) + fit.least // 3 + fit.last_min
            + self.browse.verticalScrollBar().sizeHint().width()
            + 2 * self.browse.frameWidth() + 4)
        self.browse.horizontalHeaderItem(0).setToolTip("Tick a cell to log it")
        self.browse.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        lv.addWidget(self.browse, 1)
        self.src_hint = QtWidgets.QLabel("")
        self.src_hint.setStyleSheet("color: gray")
        self.src_hint.setWordWrap(True)
        lv.addWidget(self.src_hint)
        split.addWidget(left)
        # Every widget the fill touches now exists -- _fill_groups ends in
        # _update_src_hint, which needs src_hint above. Signals are connected
        # only after the fill, so populating the combo does not fire
        # _group_changed into a half-built pane.
        self._fill_groups()
        self.group_spin.setValue(self._current_group())
        self._fill_browse(self._current_group(), None)   # the first group's cells, on open
        self.group_box.currentIndexChanged.connect(self._group_changed)
        self.group_spin.valueChanged.connect(self._group_spun)
        self.browse.itemChanged.connect(self._browse_checked)

        # selection + logging
        right = QtWidgets.QWidget()
        rv = QtWidgets.QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        pr = QtWidgets.QHBoxLayout()
        pr.addWidget(QtWidgets.QLabel("Preset:"))
        self.preset_box = QtWidgets.QComboBox()
        # your own presets' buttons, as Injector setup's (built before the
        # fill, which enables them)
        self.preset_save = QtWidgets.QToolButton()
        self.preset_save.setText("Save as...")
        self.preset_save.setToolTip("Keep the cells selected now as a preset of your own "
                                    "for this controller (also how to change a copy of a "
                                    "built-in preset)")
        self.preset_save.clicked.connect(self._save_user_preset)
        self.preset_edit = QtWidgets.QToolButton()
        self.preset_edit.setText("Edit...")
        self.preset_edit.setToolTip("Change the preset chosen: its name, or its cells to the "
                                    "cells selected now (your own only)")
        self.preset_edit.clicked.connect(self._edit_user_preset)
        self.preset_rename = QtWidgets.QToolButton()
        self.preset_rename.setText("Rename...")
        self.preset_rename.setToolTip("Rename the preset chosen (your own only)")
        self.preset_rename.clicked.connect(self._rename_user_preset)
        self.preset_del = QtWidgets.QToolButton()
        self.preset_del.setText("Delete")
        self.preset_del.setToolTip("Delete the preset chosen (your own only)")
        self.preset_del.clicked.connect(self._delete_user_preset)
        self._fill_presets()
        self.preset_box.setToolTip("Tick the fewest measuring blocks in THIS calibration that "
                                   "carry what Tools > Tune from logs needs for that analysis, "
                                   "or the cells of a preset of your own.")
        self.preset_box.activated.connect(self._apply_preset)
        self.preset_box.currentIndexChanged.connect(lambda *_: self._sync_preset_buttons())
        pr.addWidget(self.preset_box, 1)
        for b in (self.preset_save, self.preset_edit, self.preset_rename, self.preset_del):
            pr.addWidget(b)
        rv.addLayout(pr)
        # optimised logging blocks: a preset reads the blocks built for it in
        # the file (Tools > Build logging blocks) once the ECU is seen to have them
        orow = QtWidgets.QHBoxLayout()
        self.opt_cb = QtWidgets.QCheckBox("Use optimised blocks when the ECU has them")
        self.opt_cb.setToolTip(
            "Read a preset from the blocks Tools > Build logging blocks laid out for it "
            "(fewer blocks, more rows a second). They are read once from the ECU first; "
            "if the ECU does not have them, the preset falls back to its usual blocks.")
        self.opt_cb.setChecked(_use_optimised_setting())
        self.opt_cb.toggled.connect(self._opt_toggled)
        orow.addWidget(self.opt_cb)
        orow.addStretch(1)
        self.opt_btn = QtWidgets.QToolButton()
        self.opt_btn.setText("Optimise...")
        try:
            from ..icons import icon as _icon
            self.opt_btn.setIcon(_icon("logging-blocks"))
            self.opt_btn.setToolButtonStyle(QtCore.Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        except Exception:
            pass
        self.opt_btn.setToolTip("Lay this controller's file out so each preset reads fewer "
                                "blocks (Tools > Build logging blocks)")
        self.opt_btn.clicked.connect(self._open_optimiser)
        orow.addWidget(self.opt_btn)
        rv.addLayout(orow)
        self._sync_opt_btn()
        self.preset_hint = QtWidgets.QLabel("")
        self.preset_hint.setWordWrap(True)
        self.preset_hint.setStyleSheet("color: gray")
        self.preset_hint.setText(self._no_presets_why())
        rv.addWidget(self.preset_hint)
        rv.addWidget(QtWidgets.QLabel("Selected cells:"))
        self.sel = QtWidgets.QTableWidget(0, 3)
        self.sel.setHorizontalHeaderLabels(["Cell", "Signal", "Value"])
        self.sel.verticalHeader().setVisible(False)
        _resizable_columns(self.sel, [
            self.sel.fontMetrics().horizontalAdvance("G255/8") + 20, 280, None],
            fill=1, last_min=self._value_col_min(self.sel))
        self.sel.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.sel.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        rv.addWidget(self.sel, 1)
        sb = QtWidgets.QHBoxLayout()
        rm = QtWidgets.QPushButton("Remove")
        rm.clicked.connect(self._remove_selected)
        sb.addWidget(rm)
        cl = QtWidgets.QPushButton("Clear")
        cl.clicked.connect(self._clear_selected)
        sb.addWidget(cl)
        sb.addStretch(1)
        rv.addLayout(sb)
        # where the log goes: into the project of this pane's binary by
        # default (exported from the Project panel when a file is wanted)
        self.keep_in_project = QtWidgets.QCheckBox()
        self.keep_in_project.setChecked(True)
        self.keep_in_project.setVisible(False)
        self.keep_in_project.toggled.connect(self._dest_changed)
        rv.addWidget(self.keep_in_project)
        fr = QtWidgets.QHBoxLayout()
        self.path_label = QtWidgets.QLabel("Log file:")
        fr.addWidget(self.path_label)
        self.path_edit = QtWidgets.QLineEdit()
        fr.addWidget(self.path_edit, 1)
        br = self.path_btn = QtWidgets.QPushButton("...")
        br.setMaximumWidth(32)
        br.clicked.connect(self._pick_path)
        fr.addWidget(br)
        rv.addLayout(fr)
        cb = QtWidgets.QHBoxLayout()
        self.start_btn = QtWidgets.QPushButton("Start logging")
        # Through slots that take no argument: ``clicked`` sends ``checked``
        # (False) to a slot that accepts one, which landed in ``_stop_logging``
        # as ``finish=False`` -- the master Stop's "hand me (path, rows)" --
        # so the tab's own Stop closed the file and nobody kept the log.
        self.start_btn.clicked.connect(self._start_clicked)
        cb.addWidget(self.start_btn)
        self.pause_btn = QtWidgets.QPushButton("Pause")
        self.pause_btn.setCheckable(True)
        self.pause_btn.toggled.connect(self._pause)
        cb.addWidget(self.pause_btn)
        self.stop_btn = QtWidgets.QPushButton("Stop")
        self.stop_btn.clicked.connect(self._stop_clicked)
        cb.addWidget(self.stop_btn)
        # how long this recording has been going: a label that is set once a second
        # and nothing else (no graph, no table), so it costs the logging nothing
        self._rec_clock = RecordClock()
        self.clock_lbl = QtWidgets.QLabel("")
        self.clock_lbl.setTextFormat(QtCore.Qt.RichText)
        f = self.clock_lbl.font()
        f.setPointSizeF(f.pointSizeF() * 1.3)
        f.setBold(True)
        f.setStyleHint(QtGui.QFont.Monospace)
        self.clock_lbl.setFont(f)
        self.clock_lbl.setMinimumWidth(
            QtGui.QFontMetrics(f).horizontalAdvance("0:00:00 paused") + 6)
        self.clock_lbl.setToolTip("Time recorded since Start logging, not counting a pause.")
        cb.addWidget(self.clock_lbl)
        self._clock_timer = QtCore.QTimer(self)
        self._clock_timer.setInterval(1000)
        self._clock_timer.setTimerType(QtCore.Qt.CoarseTimer)
        self._clock_timer.timeout.connect(self._show_clock)
        cb.addStretch(1)
        self.live_chk = QtWidgets.QCheckBox("Live view")
        self.live_chk.setChecked(_live_view_setting())
        self.live_chk.setToolTip(
            "Draw the graph while the ECU is read, recording or not.\n"
            "Turn it off to leave the computer's time to the logging alone: the\n"
            "recording, the Value column and the row count carry on, and the\n"
            "graph is drawn again when you turn it back on.")
        self.live_chk.toggled.connect(self._live_toggled)
        cb.addWidget(self.live_chk)
        self.rate = QtWidgets.QLabel("")
        cb.addWidget(self.rate)
        rv.addLayout(cb)
        split.addWidget(right)
        split.setStretchFactor(0, 1)
        split.setStretchFactor(1, 1)
        v.addWidget(split, 1)

        self.chart = StripChart()
        self.chart.window = 30.0
        self.chart.set_live(self.live_chk.isChecked())      # the box decides, recording or not
        v.addWidget(self.chart)
        self._set_logging_ui(False)
        self._set_default_path()
        return w

    def _fill_presets(self, select=None):
        """The built-in presets for this controller, then yours under a
        "Your presets" heading; ``select`` (else the one chosen now, if it is
        still there) stays chosen."""
        keep = select if select is not None else self.preset_box.currentData()
        src = self._layout_source()
        self.preset_box.blockSignals(True)
        self.preset_box.clear()
        self.preset_box.addItem("(choose cells by hand)", None)
        try:
            for rec in self._recipes():
                self.preset_box.addItem(self._opt_title(rec.title, rec.key, rec, src), rec.key)
        except Exception:
            pass
        mine = self._user_presets()
        if mine:
            self.preset_box.addItem("Your presets")
            it = self.preset_box.model().item(self.preset_box.count() - 1)
            it.setFlags(QtCore.Qt.ItemFlag.NoItemFlags)       # a heading, not a choice
            f = it.font()
            f.setBold(True)
            it.setFont(f)
            for p in mine:
                self.preset_box.addItem("    " + self._opt_title(p.name, p.data, p, src),
                                        p.data)
                self.preset_box.setItemData(
                    self.preset_box.count() - 1,
                    "Your own preset: %d cell%s" % (len(p.cells), "" if len(p.cells) == 1
                                                    else "s"),
                    QtCore.Qt.ItemDataRole.ToolTipRole)
        idx = next((i for i in range(self.preset_box.count())
                    if keep is not None and self.preset_box.itemData(i) == keep), 0)
        self.preset_box.setCurrentIndex(idx)
        self.preset_box.blockSignals(False)
        self.preset_box.setEnabled(not self._no_presets_why() or bool(mine))
        self._sync_preset_buttons()
        self._sync_opt_btn()

    def _say_presets(self):
        """After a controller change: say why there are no presets, or drop
        a stale hint when nothing is chosen."""
        why = self._no_presets_why()
        tail = " Tick the cells to log by hand."
        if why.endswith(tail) and self._user_presets():
            why = why[:-len(tail)] + " Pick one of your own, or tick the cells by hand."
        if why or self.preset_box.currentIndex() == 0:
            self.preset_hint.setText(why)

    # ---- presets of your own ------------------------------------------
    def _user_presets(self):
        """Your presets for the selected controller (they are kept per
        controller, as the built-in lists are)."""
        from . import userpresets as _up
        try:
            return _up.load(_prefs(), self.conn.ecu())
        except Exception:
            return []

    def _own_preset(self):
        """The preset of yours chosen in the box, or None (a built-in, or
        none)."""
        from . import userpresets as _up
        data = self.preset_box.currentData()
        if not _up.is_user_data(data):
            return None
        name = _up.name_of_data(data)
        return next((p for p in self._user_presets() if p.name == name), None)

    def _cell_count(self) -> int:
        """The block cells selected (not the calculated columns)."""
        return sum(1 for c in self._channels if not c.is_derived)

    def _sync_preset_buttons(self):
        own = self._own_preset() is not None
        builtin = bool(self.preset_box.currentData()) and not own
        for b in (self.preset_edit, self.preset_rename, self.preset_del):
            b.setEnabled(own)
            b.setToolTip(b.toolTip().split("\n")[0] + (
                "\nBuilt-in presets cannot be changed: Save as... keeps a copy of "
                "your own." if builtin else ""))
        self.preset_save.setEnabled(self._cell_count() > 0)

    def _store_user_presets(self, presets, title, select) -> bool:
        from . import userpresets as _up
        try:
            _up.save(_prefs(), self.conn.ecu(), presets)
        except Exception as ex:                                # noqa: BLE001
            QtWidgets.QMessageBox.warning(self, title, str(ex))
            return False
        self._fill_presets(select)
        return True

    def _preset_name_taken(self, title, name, but="") -> bool:
        from . import userpresets as _up
        other = _up.find(self._user_presets(), name, but=but)
        if other is not None:
            QtWidgets.QMessageBox.information(
                self, title, "You already have a %s preset named %s. Choose another name."
                % (self.conn.ecu(), other.name))
            return True
        return False

    def _default_preset_name(self) -> str:
        data = self.preset_box.currentData()
        if data:
            own = self._own_preset()
            base = own.name if own is not None else self.preset_box.currentText().strip()
            base = base.split(" (")[0].strip()   # "  (optimised: ...)" too
            return base + " (mine)" if own is None else base + " (copy)"
        return "My %s cells" % (self.conn.ecu() or "logger")

    def _save_user_preset(self):
        """Save as...: the cells selected now as a preset of yours for this
        controller. Built-ins are never changed: this is also how one is
        copied and then edited."""
        from . import userpresets as _up
        title = "Save as preset"
        if not any(not c.is_derived for c in self._channels):
            QtWidgets.QMessageBox.information(self, title, "Tick the cells to keep first.")
            return
        dlg = UserPresetDialog(self, title, self.conn.ecu(), self._cell_count(),
                               name=self._default_preset_name())
        if not dlg.exec():
            return
        name = dlg.name_text()
        if not name:
            return
        presets = self._user_presets()
        old = _up.find(presets, name)
        if old is not None:
            if QtWidgets.QMessageBox.question(
                    self, title, "You already have a %s preset named %s. Replace it?"
                    % (self.conn.ecu(), old.name),
                    QtWidgets.QMessageBox.StandardButton.Yes
                    | QtWidgets.QMessageBox.StandardButton.No,
                    QtWidgets.QMessageBox.StandardButton.No
            ) != QtWidgets.QMessageBox.StandardButton.Yes:
                return
        new = _up.from_channels(name, self._channels)
        presets = [new if p is old else p for p in presets] if old is not None \
            else presets + [new]
        if self._store_user_presets(presets, title, new.data):
            self.preset_hint.setText("Saved your preset %s: %d cells." % (new.name, len(new.cells)))

    def _edit_user_preset(self):
        """Edit...: the name, and (ticked) the cells -- to the cells selected
        now."""
        from . import userpresets as _up
        p = self._own_preset()
        if p is None:
            return
        title = "Edit preset"
        dlg = UserPresetDialog(self, title, self.conn.ecu(), self._cell_count(), preset=p)
        if not dlg.exec():
            return
        name = dlg.name_text()
        if not name or self._preset_name_taken(title, name, but=p.name):
            return
        retake = dlg.retake_cells()
        if retake and not any(not c.is_derived for c in self._channels):
            QtWidgets.QMessageBox.information(
                self, title, "No cells are selected, so the preset keeps its cells.")
            retake = False
        new = _up.from_channels(name, self._channels) if retake else \
            _up.UserPreset(name, list(p.cells), p.eoi)
        if new.data != p.data:
            self._rename_layout(p.data, new.data, new.name)
        self._store_user_presets([new if u.name == p.name else u for u in self._user_presets()],
                                 title, new.data)

    def _rename_user_preset(self):
        from . import userpresets as _up
        p = self._own_preset()
        if p is None:
            return
        title = "Rename preset"
        name, ok = QtWidgets.QInputDialog.getText(self, title, "Name:", text=p.name)
        if not ok:
            return
        name = (name or "").strip()
        if not name:
            QtWidgets.QMessageBox.information(self, title, "A preset needs a name.")
            return
        if name == p.name or self._preset_name_taken(title, name, but=p.name):
            return
        new = _up.UserPreset(name, list(p.cells), p.eoi)
        self._rename_layout(p.data, new.data, new.name)
        self._store_user_presets([new if u.name == p.name else u for u in self._user_presets()],
                                 title, new.data)

    def _rename_layout(self, old, new, title):
        """Your preset's key is its name: carry the optimised blocks built for
        it (Tools > Build logging blocks) over to the new name, in every open
        project and in your settings."""
        try:
            from .blockpack import manifest as _m, service as _svc
            plat = _svc.PLATFORM_OF_ECU.get(self.conn.ecu())
            if not plat:
                return
            try:
                spaces = list(self._window.workspaces())
            except Exception:
                spaces = []
            sets, seen = [], set()
            for ws in spaces:
                ref = getattr(ws, "project_ref", None)
                st = getattr(ref, "set", None) if ref is not None else None
                if st is None or id(st) in seen:
                    continue
                seen.add(id(st))
                sets.append((ws, ref, st, st.extra.get(_m.EXTRA_KEY)))
            _m.rename_preset(plat, old, new, title, [s[2].extra for s in sets], _prefs())
            for ws, ref, st, before in sets:
                if st.extra.get(_m.EXTRA_KEY) != before:
                    try:
                        from .. import gui_project as _gp
                        _gp.autosave_soon(ws.win, ref.doc)
                    except Exception:
                        pass
        except Exception:
            pass

    def _delete_user_preset(self):
        p = self._own_preset()
        if p is None:
            return
        title = "Delete preset"
        if QtWidgets.QMessageBox.question(
                self, title, "Delete your preset %s? This cannot be undone." % p.name,
                QtWidgets.QMessageBox.StandardButton.Yes
                | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.No
        ) != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        # the cells stay ticked; the box goes back to choosing by hand
        if self._store_user_presets([u for u in self._user_presets() if u.name != p.name],
                                    title, None):
            self.preset_hint.setText("")

    def _apply_user_preset(self, p):
        """Tick a preset of yours: each cell where its signal is now (see
        userpresets.resolve), the ones no served block carries named in the
        hint, as a built-in's missing values are. With optimised blocks built
        for it (and the ECU not known to lack them) its cells come from those."""
        from . import userpresets as _up
        from .served import unserved_for
        self._sync_namer()
        src = self._layout_source()
        stock = self._stock_view(src)
        avoid = sorted(set(unserved_for(stock)) | self._probe_unserved)
        res = _up.resolve(p, stock, avoid=avoid)
        opt = self._opt_choice(p.data, p, src)
        cells = list(res.cells)
        named = stock
        if opt is not None:
            named = opt.namer(self._namer)
            where = {}
            for g in opt.groups:
                for f in named.cell_fields(g):
                    s = named.resolve(g, f)[1]
                    if s:
                        where.setdefault(s, (g, f))
            cells = []
            for c in p.cells:
                at = where.get(c.signal) if c.signal else (c.group, c.field)
                if at is not None and at not in cells:
                    cells.append(at)
        self._channels = [named.channel(g, f) for g, f in cells]
        if p.eoi and _derived.can_add_eoi(self._channels):
            self._channels.append(_derived.eoi_channel())
        self._refresh_sel()
        self._fill_browse(self._current_group(), None)
        stock_groups = sorted({g for g, _f in res.cells})
        if opt is not None:
            text = "Your preset: %d cell%s, optimised blocks %s (instead of %s): %s." % (
                len(cells), "" if len(cells) == 1 else "s",
                ", ".join(map(str, opt.groups)), ", ".join(map(str, stock_groups)) or "-",
                self._opt_note(opt))
        else:
            text = "Your preset: %d cell%s, blocks %s." % (
                len(res.cells), "" if len(res.cells) == 1 else "s",
                ", ".join(map(str, stock_groups)) or "-")
            if res.moved:
                text += (" %d cell%s found in another block: this calibration keeps that "
                         "signal elsewhere." % (res.moved, "" if res.moved == 1 else "s"))
            text = self._opt_failed_note(p.data, p, src) + text
        if not self._namer.available:
            text += " Nothing names this controller's cells, so they are logged by block and cell."
        if res.missing and opt is None:
            text = "Not in any block this ECU serves: %s. " % ", ".join(res.missing) + text
        self.preset_hint.setText(text)
        self._tag_path(p.tag)
        self._opt = (p.data, opt) if opt is not None else None
        self._probe_if_needed()

    def _tag_path(self, tag):
        """Name the log after the preset: swap, don't stack, preset tags."""
        path = self.path_edit.text().strip()
        if not path:
            return
        tags = []
        try:
            tags = [r.key for r in self._recipes()]
        except Exception:
            pass
        tags += [u.tag for u in self._user_presets()]
        d, b = os.path.split(path)
        stem, ext = os.path.splitext(b)
        for t in sorted(set(tags), key=len, reverse=True):
            if stem.endswith("-" + t):
                stem = stem[:-len(t) - 1]
                break
        self.path_edit.setText(os.path.join(d, stem + "-" + tag + (ext or ".csv")))

    def _fill_groups(self):
        """(Re)list the groups this pane's binary knows, keeping the selected
        group when it is still there."""
        keep = self.group_box.currentData() if self.group_box.count() else None
        # EDC16 serves groups 1..127 only (rows above are their cells 5-8)
        top = 128 if self.conn.ecu() == "EDC16" else 256
        groups = self._namer.populated_groups() if self._namer.available else list(range(1, top))
        if not groups:
            groups = list(range(1, top))
        self.group_box.blockSignals(True)
        self.group_box.clear()
        label = getattr(self._namer, "group_label", None) if self._namer.available else None
        for g in groups:
            if label is not None:           # e.g. the 6HP28's hex DIDs
                self.group_box.addItem(label(g), g)
                continue
            summ = self._namer.group_summary(g) if self._namer.available else ""
            self.group_box.addItem(("%d - %s" % (g, summ)) if summ else "Group %d" % g, g)
        i = self.group_box.findData(keep) if keep is not None else -1
        self.group_box.setCurrentIndex(i if i >= 0 else 0)
        self.group_box.blockSignals(False)
        self._update_src_hint()

    def _update_src_hint(self):
        """Say which file is naming the cells. With two panes open, 'the loaded
        binary' is ambiguous and the wrong one is a silent mis-label."""
        prim = self._primary()
        name = getattr(getattr(prim, "binfile", None), "name", "")
        if self._is_tcu():
            self.src_hint.setText("Tick a cell to log it. Transmission cells are named from "
                                  "the 6HP block catalogue.")
        elif self.conn.ecu() == "ZF6HP-UDS":
            self.src_hint.setText("Tick a cell to log it. 6HP28 values are UDS DIDs from the "
                                  "transmission's own DID table: the known signals are "
                                  "listed first; unnamed ones are raw counts.")
        elif isinstance(self._namer, _msbcat.CatalogueNamer):
            n = self._namer
            if n.match == "exact":
                tail = "if this car's measuring blocks were edited, open its file to name them from it"
            else:
                tail = "names can differ on this software, so open the car's file to name them exactly"
            note = getattr(self, "_binary_note", "")
            self.src_hint.setText("Tick a cell to log it. Cells named from %s; %s.%s"
                                  % (n.describe(), tail, (" " + note) if note else ""))
        elif name and getattr(self._namer, "available", False):
            note = getattr(self, "_binary_note", "")
            ds = getattr(self._namer, "dataset", None)
            self.src_hint.setText("Tick a cell to log it. Cells named from %s%s.%s"
                                  % (name, (" (dataset %s)" % ds) if ds else "",
                                     (" " + note) if note else ""))
        else:
            where = ("with Open project or binary..." if getattr(self._window, "standalone", False)
                     else "in a tab")
            if self.conn.ecu() in _msbcat.PLATFORMS:
                # (with the catalogue installed the namer is never this one)
                self.src_hint.setText("Tick a cell to log it. Cells are unnamed: no "
                                      "measuring-block map for this controller is open and "
                                      "the %s module's measuring-block catalogue is not "
                                      "installed. Open the car's file %s to name them."
                                      % (self.conn.ecu(), where))
            else:
                self.src_hint.setText("Tick a cell to log it. No measuring-block map for this "
                                      "controller is open, so cells are unnamed; open the "
                                      "car's file %s to name them." % where)

    # ---- connection ---------------------------------------------------
    def _toggle_connect(self):
        if self._worker is not None:
            self.disconnect_now()
            return
        self.connect_now()

    def connect_now(self, quiet=False):
        """Open the session. ``quiet`` suppresses the pop-up, for the master
        button: with two panes a modal per pane would stack up."""
        if self._worker is not None:
            return True
        port = self.conn.port()
        can = self.conn.is_can()
        if port is None:
            why = ("Select a CAN interface for %s." if can else
                   "Select a K-line cable or CAN interface for %s.") % self.title()
            if quiet:
                self._say(why)
            else:
                QtWidgets.QMessageBox.warning(self, "Data logging", why)
            return False
        self.conn.save_settings()
        run_ecu, run_speed, fast_part = self._choose_logging_mode()
        self._fast_active = run_ecu == "EDC15-fast"
        self._worker = LogWorker(
            port, run_ecu, run_speed, self.conn.cap_high(),
            transport=("can" if can else "kline"),
            can_rate=self.conn.can_rate.currentData() or 500000,
            can_dest=self.conn.can_dest(),
            fast_init=self.conn.fast_init())
        self._worker.connected.connect(self._on_connected)
        self._worker.browsed.connect(self._on_browsed)
        self._worker.watched.connect(self._on_watched)
        self._worker.monitored.connect(self._on_monitored)
        self._worker.logged.connect(self._on_logged)
        self._worker.status.connect(self._say)
        self._worker.status.connect(self._fast_note)
        self._fast_notes.reset(self._fast_notes_header(fast_part, run_speed)
                                if self._fast_active else ())
        self._worker.failed.connect(self._on_failed)
        self._worker.ended.connect(self._on_ended)
        self._worker.bringup_log.connect(self._on_bringup_log)
        self._worker.mem_probed.connect(self._on_mem_probed)
        self._worker.probed.connect(self._on_probed)
        self._worker.set_browse_group(self._current_group())
        self._push_watch()
        if self._fast_active:
            self._worker.set_fast_cells(self._resolve_fast_cells())
            self._worker.set_fast_expect_part(fast_part)
            self._worker.set_fast_build(self._fast_build_of_image())
        self.connect_btn.setText("Connecting...")
        self.connect_btn.setEnabled(False)
        self.conn.set_enabled_all(False)
        self._worker.start()
        self.state_changed.emit()
        return True

    def disconnect_now(self):
        if self._worker is not None:
            w = self._worker
            already = w._stop
            w.stop()
            self.connect_btn.setText("Disconnecting...")
            self.connect_btn.setEnabled(False)
            self.state_changed.emit()
            if not already:
                # The worker winds down by itself within a couple of seconds;
                # a call stuck in the cable's driver is cut after the grace.
                QtCore.QTimer.singleShot(DISCONNECT_GRACE_MS, self,
                                         lambda w=w: self._disconnect_overdue(w))

    def _disconnect_overdue(self, w):
        """Disconnect's watchdog: the worker is still running after the grace
        period, so cut the transport under it (see LogWorker.abort_transport).
        Only Disconnect and closing the window arm this -- never Stop."""
        if not w.isRunning():
            return
        how = w.abort_transport()
        if how == "bridge":
            self._say("The J2534 device did not let go; its bridge was closed.")
        elif how == "serial":
            self._say("The K-line cable did not let go; its read was cancelled.")
        else:
            self._say("Still waiting for the J2534 driver to close the device...")

    def _primary_image(self):
        """The open primary binary's bytes (None when there is none)."""
        prim = self._primary()
        img = getattr(prim, "data", None)
        if img is None:
            img = getattr(getattr(prim, "binfile", None), "data", None)
        return img

    def _fast_build_of_image(self):
        """The fast-logging build the open binary carries (None: none)."""
        from ..edc15 import fasthook
        return fasthook.detect(self._primary_image())

    def _fast_gate(self):
        """May the EDC15 fast path run? ``(ok, why, part)``: ``why`` is the build
        name when ok, else the reason it is not offered; ``part`` is the open
        binary's part number, checked against the ECU's identification at
        connect. All structural: the registered resident-hook build must be in
        the open binary and its measuring blocks must resolve."""
        from ..edc15 import fasthook
        prim = self._primary()
        if prim is None or getattr(prim, "platform", None) != "edc15":
            return False, "no EDC15 binary is open", ""
        img = self._primary_image()
        build = fasthook.detect(img)
        if build is None:
            return False, "the open binary does not carry the fast-logging patch", ""
        if not self._resolve_fast_cells():
            return False, "the open binary's measuring blocks could not be resolved", ""
        part = ""
        try:
            from ..platforms.identify import identify
            part = identify(bytes(img)).facts.get("part", "")
        except Exception:                            # noqa: BLE001 -- advisory
            part = ""
        return True, build.name, part

    def _choose_logging_mode(self):
        """``(worker ecu, speed, expected part)`` for this connect (see
        :func:`fasthook.choose_mode`); the reasons are said once."""
        from ..edc15 import fasthook
        ecu, speed = self.conn.ecu(), self.conn.speed()
        gate = self._fast_gate() if (ecu == "EDC15" and speed in fasthook.FAST_BAUDS) \
            else (False, "", "")
        run_ecu, run_speed, part, msgs = fasthook.choose_mode(ecu, speed, gate)
        for m in msgs:
            self._say(m)
        return run_ecu, run_speed, part

    def _resolve_fast_cells(self):
        """EDC15-fast: {block: fastlog15.FastCell list} resolved from the open
        binary, for the dataset the ECU runs. Empty when no EDC15 binary is
        open -- the worker then reports that it needs one."""
        prim = self._primary()
        if prim is None or getattr(prim, "platform", None) != "edc15":
            return {}
        try:
            from ..edc15.msblock15 import MeasuringBlocks15
            from ..edc15 import fastlog15
            mb = MeasuringBlocks15(prim)
            labels = [d.label for d in getattr(prim, "datasets", [])]
            ds = getattr(self._namer, "dataset", None)
            if ds not in labels:
                ds = labels[0] if labels else None
            if ds is None:
                return {}
            out = {}
            for g in mb._groups:
                if g.group != ds:
                    continue
                cells = fastlog15.resolve_block(mb, ds, g.block)
                if cells is not None:
                    out[g.block] = cells
            return out
        except Exception:          # noqa: BLE001 -- never block connect on this
            return {}

    def _on_connected(self, identity, baud):
        self.ident.setText("%s   (%d baud)" % (identity or "connected", baud))
        self._hz.reset()
        self.rate.setText("")
        self._mon_t0 = None
        self._sync_monitor_chart(force=True)      # a fresh connection, a fresh chart
        if identity:
            self._ecu_ident[self.conn.ecu()] = identity
            self._sync_namer()           # names from the catalogue when no binary can
            self._update_src_hint()
        self.connect_btn.setText("Disconnect")
        self.connect_btn.setEnabled(True)
        self._set_logging_ui(False)
        # a preset with optimised blocks: resolve it again now the ECU's
        # identity is known, which reads those blocks once
        if self.preset_box.currentData() and not self._logging:
            key = self.preset_box.currentData()
            if (self._opt is not None and self._opt[0] == key) or \
                    self._layout_source()[0] is not None:
                self._apply_preset()
        self.state_changed.emit()

    def _on_bringup_log(self, path):
        """Keep the EDC15-fast bring-up log in the open project (Log file tab),
        the same route a normal recording takes; otherwise report its path."""
        import os
        ws = self._workspace()
        if ws is not None and getattr(ws, "project_ref", None) is not None \
                and path and os.path.exists(path):
            self._keep_ref = (ws, path)
            if self._keep_log(path) is not False:
                self._say("Bring-up log kept in the project (Log file tab).")
                return
        if path:
            self._say("Bring-up log: %s" % path)

    def _on_failed(self, msg):
        QtWidgets.QMessageBox.critical(self, "Data logging", "%s: %s" % (self.title(), msg))

    def _fast_notes_header(self, part, speed=""):
        """What the notes of this session are about, for their first lines."""
        out = []
        try:
            prim = self._primary()
            if prim is not None:
                out.append("Binary: %s" % prim.binfile.name)
            if part:
                out.append("Part number: %s" % part)
            b = self._fast_build_of_image()
            if b is not None:
                out.append("Patch: %s, flag 0x%04X, target 0x%04X, list 0x%04X" % (
                    b.name, b.flag, b.target, b.stored))
            if speed:
                out.append("Speed: %s" % speed)
        except Exception:                           # noqa: BLE001 -- the header is a courtesy
            pass
        return out

    def _fast_note(self, msg):
        if self._fast_active:
            self._fast_notes.add(msg)

    def _keep_fast_notes(self):
        """The session's EDC15-fast messages go into the project as an attachment
        (Project panel > Attachments); with no project they are written beside the
        last log that was recorded to a file, else not kept."""
        got = self._fast_notes.take()
        if got is None:
            return
        name, data = got
        ref, ws = self._project_ref()
        if ref is not None:
            def said(kept):
                try:
                    if kept:
                        self._say("Fast-logging session notes kept in the project "
                                  "(Attachments: %s)." % name)
                except RuntimeError:
                    pass                # the window closed while it was kept
            kept = _fn.keep(self._window, ws, name, data, parent=self, done=said)
            if kept is not None:
                said(kept)
            return
        last = getattr(self, "_last_log_file", "")
        if last:
            path = _fn.write_beside(last, name, data)
            if path:
                self._say("Fast-logging session notes written to %s" % path)

    def _on_ended(self):
        self._keep_fast_notes()
        retire_thread(self._worker)     # never destroy a still-running QThread
        self._worker = None
        self._logging = False
        self.chart.set_live(self.live_chk.isChecked())
        self.connect_btn.setText("Connect")
        self.connect_btn.setEnabled(True)
        self.conn.set_enabled_all(True)
        self.ident.setText("Not connected.")
        self._hz.reset()
        self.rate.setText("")
        self.rate.setToolTip("")
        self._mon_groups_note = 0
        self._mon_t0 = None             # the next connection starts a new timeline
        # The old samples belong to the old timeline: a reconnect with the
        # same cells would otherwise draw new ones from t~0 over them.
        self._chart_sig = None
        if getattr(self, "chart", None) is not None:
            self.chart.set_data([], [[] for _ in self._channels],
                                [c.title for c in self._channels],
                                [c.unit for c in self._channels])
        self._clear_sel_values()
        # the next ECU may have other software: ask it again
        self._probe_state.clear()
        self._probe_unserved.clear()
        self._probing = None
        self._set_logging_ui(False, connected=False)
        # Only a recording the session ended in the middle of: one already
        # stopped was handed on then, and _log_path was cleared with it.
        path, self._log_path = self._log_path, ""
        if path and os.path.exists(path):
            self._finish_log(path, self._live.rows, ended=True)
        self.state_changed.emit()

    def request_stop(self):
        """Ask the worker to wind up, without waiting for it."""
        self._logging = False
        if self._worker is not None:
            self._worker.stop()

    def shutdown(self):
        """Stop the worker for good; the dialog is closing (or the dual pane
        is being taken away)."""
        ConnPane.wind_down([self])

    @staticmethod
    def wind_down(panes):
        """Disconnect every pane's worker for good, in bounded time.

        All are asked first, then waited on against ONE shared deadline
        (CLOSE_WAIT_S) -- not five seconds each, one after the other. Whatever
        is still running then has its transport cut (LogWorker.abort_transport)
        and gets ABORT_WAIT_S more; anything left after that (a call inside an
        in-process J2534 DLL) is handed to the reaper and finishes on its own."""
        panes = [p for p in panes if getattr(p, "_worker", None) is not None]
        for p in panes:
            p.request_stop()
        deadline = time.monotonic() + CLOSE_WAIT_S
        for p in panes:
            p._wait_worker(deadline)
        late = [p for p in panes if p._worker.isRunning()]
        for p in late:
            p._abort_worker()
        deadline = time.monotonic() + ABORT_WAIT_S
        for p in late:
            p._wait_worker(deadline)
        for p in panes:
            w = p._worker
            retire_thread(w)            # never destroy a still-running QThread
            p._worker = None
            if not w.isRunning():
                # Its file is closed (the teardown closes it first): keep the
                # recording now rather than on ``ended``, which is queued and
                # may never be delivered once the window (or the standalone
                # logger) is gone. A worker still running hands it on from
                # _on_ended, as before; _log_path keeps it from going twice.
                p._finish_cut_log()
                p._keep_fast_notes()

    def _finish_cut_log(self):
        """Keep a recording its session was taken away in the middle of
        (closing the window, dual logging turned off)."""
        self._logging = False
        path, self._log_path = self._log_path, ""
        if path and os.path.exists(path):
            self._finish_log(path, self._live.rows, ended=True)

    def _wait_worker(self, deadline):
        """Wait for the worker until ``deadline`` (time.monotonic)."""
        w = self._worker
        if w is not None and w.isRunning():
            w.wait(max(0, int((deadline - time.monotonic()) * 1000)))

    def _abort_worker(self):
        w = self._worker
        if w is not None and w.isRunning():
            w.abort_transport()

    # ---- browsing -----------------------------------------------------
    def _current_group(self):
        g = self.group_box.currentData()
        return int(g) if g is not None else self.group_spin.value()

    def _group_changed(self):
        g = self._current_group()
        self.group_spin.blockSignals(True)
        self.group_spin.setValue(g)
        self.group_spin.blockSignals(False)
        self._fill_browse(g, None)
        if self._worker is not None:
            self._worker.set_browse_group(g)
            self._show_monitor_info()

    def _group_spun(self, g):
        i = self.group_box.findData(g)
        self.group_box.blockSignals(True)
        self.group_box.setCurrentIndex(i)
        self.group_box.blockSignals(False)
        self._fill_browse(g, None)
        if self._worker is not None:
            self._worker.set_browse_group(g)
            self._show_monitor_info()

    def _cell_fields(self, group):
        """The cells of ``group`` the binary says carry a signal (0-based):
        an EDC16 group's empty cells (id 255, or a half with no map row) are
        left out of the list and out of a preset. Namers without the notion
        list every position."""
        if not self._namer.available:
            return list(range(4))
        fields = getattr(self._namer, "cell_fields", None)
        if fields is not None:
            try:
                return list(fields(group))
            except Exception:
                pass
        return list(range(self._namer.slots(group)))

    def _fill_browse(self, group, cells):
        """cells: [(field, text, value)] from the ECU, or None (binary only).
        From the binary, only the cells that carry a signal are listed; once
        the ECU answers, the cells it actually sent."""
        self.browse.blockSignals(True)
        fields = (sorted({ff for ff, _t, _v in cells}) if cells
                  else self._cell_fields(group))
        self._browse_fields = fields
        self.browse.setRowCount(len(fields))
        selected = {c.key for c in self._channels}
        for row, f in enumerate(fields):
            ch = self._namer.channel(group, f)
            chk = QtWidgets.QTableWidgetItem()
            chk.setFlags(QtCore.Qt.ItemIsUserCheckable | QtCore.Qt.ItemIsEnabled)
            chk.setCheckState(QtCore.Qt.Checked if ch.key in selected else QtCore.Qt.Unchecked)
            chk.setData(QtCore.Qt.UserRole, (group, f))
            chk.setToolTip("Log this cell")
            self.browse.setItem(row, 0, chk)
            name = QtWidgets.QTableWidgetItem(ch.title)
            name.setToolTip(_name_tip(ch))
            self.browse.setItem(row, 1, name)
            val = ""
            if cells:
                for ff, text, _v in cells:
                    if ff == f:
                        val = text
            self.browse.setItem(row, 2, QtWidgets.QTableWidgetItem(val))
        self.browse.blockSignals(False)
        self._sync_browse_all()

    def _browse_items(self):
        """The check items of the cell table, one per listed cell."""
        out = []
        for r in range(self.browse.rowCount()):
            it = self.browse.item(r, 0)
            if it is not None and it.data(QtCore.Qt.UserRole) is not None:
                out.append(it)
        return out

    def _sync_browse_all(self):
        """The master box follows the cells: ticked when all are, a partial
        tick when some are, empty when none are (or the group lists none)."""
        box = getattr(self, "browse_all", None)
        if box is None:
            return
        items = self._browse_items()
        on = sum(1 for it in items if it.checkState() == QtCore.Qt.Checked)
        state = (QtCore.Qt.Checked if items and on == len(items) else
                 QtCore.Qt.PartiallyChecked if on else QtCore.Qt.Unchecked)
        box.blockSignals(True)
        box.setTristate(state == QtCore.Qt.PartiallyChecked)
        box.setCheckState(state)
        box.setEnabled(bool(items))
        box.blockSignals(False)

    def _browse_all_clicked(self, *_a):
        """Tick every cell of the group, or untick them all when every one
        is ticked already. Each cell goes through the same rules as ticking
        it by hand (_tick_cell), end of injection included."""
        items = self._browse_items()
        if not items:
            self._sync_browse_all()
            return
        on = not all(it.checkState() == QtCore.Qt.Checked for it in items)
        want = QtCore.Qt.Checked if on else QtCore.Qt.Unchecked
        before = len(self._channels)
        self.browse.blockSignals(True)
        try:
            for it in items:
                if it.checkState() != want:
                    it.setCheckState(want)
                    group, f = it.data(QtCore.Qt.UserRole)
                    self._tick_cell(group, f, on)
        finally:
            self.browse.blockSignals(False)
        self._refresh_sel()
        self._sync_browse_all()
        g = self._current_group()
        if on:
            self._say("Group %d: %d cells ticked (%d to log)."
                      % (g, len(items), len(self._channels)))
        else:
            self._say("Group %d: its cells taken out (%d left to log)."
                      % (g, len(self._channels)))
        return len(self._channels) - before

    @staticmethod
    def _value_col_min(table):
        """Room the Value column keeps however narrow the table is: a reading with its
        unit ("35.2 mg/stroke") used to be cut to "35.2 mg/..."."""
        return table.fontMetrics().horizontalAdvance("0000.0 mg/stroke") + 12

    def _on_browsed(self, group, cells):
        if group != self._current_group():
            return
        if cells:
            self._show_rate(self._hz.tick())
        if not cells:
            self._say("Group %d: not available on this ECU." % group)
            return
        if getattr(self, "_browse_fields", None) != sorted({f for f, _t, _v in cells}):
            self._fill_browse(group, cells)
            return
        rows = {f: r for r, f in enumerate(self._browse_fields)}
        for f, text, _v in cells:
            it = self.browse.item(rows[f], 2)
            if it is not None:
                it.setText(text)

    def _browse_checked(self, item):
        if item.column() != 0:
            return
        group, f = item.data(QtCore.Qt.UserRole)
        self._tick_cell(group, f, item.checkState() == QtCore.Qt.Checked)
        self._refresh_sel()
        self._sync_browse_all()

    def _tick_cell(self, group, f, on):
        """Add (``on``) or take out one cell of the log, with the end of
        injection that follows its start and duration cells."""
        if on:
            if not any(c.key == (group, f) for c in self._channels):
                self._channels.append(self._namer.channel(group, f))
                if _derived.can_add_eoi(self._channels):
                    # both start and duration ticked: log the end of injection
                    # too (Remove takes it out again)
                    self._channels.append(_derived.eoi_channel())
        else:
            self._channels = [c for c in self._channels if c.key != (group, f)]
            if None in _derived.sources(self._channels):
                # its start or duration cell went: nothing to work it out from
                self._channels = [c for c in self._channels
                                  if c.derived != _derived.EOI]

    # ---- presets ------------------------------------------------------
    def _apply_preset(self, *_):
        key = self.preset_box.currentData()
        if not key:
            self.preset_hint.setText("")
            return
        own = self._own_preset()
        if own is not None:
            self._apply_user_preset(own)
            return
        from . import userpresets as _up
        if _up.is_user_data(key):                  # gone since the list was filled
            self._fill_presets()
            self._say_presets()
            return
        from ..logtune.roles import recipe_groups
        recipes = self._recipes()
        rec = next(r for r in recipes if r.key == key)
        self._sync_namer()
        if not self._namer.available:
            prim = self._primary()
            why = ("no file is open for %s" % self.title() if prim is None else
                   "%s has no measuring-block map %s can read"
                   % (getattr(getattr(prim, "binfile", None), "name", "the current file"),
                      branding.APP_NAME))
            self.preset_hint.setText("No cells: %s. Presets are resolved from the controller's "
                                     "own calibration, so open that file in a tab and pick the "
                                     "preset again." % why)
            return
        from .served import unserved_for
        # The stock view hides cells built for logging: an ECU without them
        # answers them as empty, so the usual blocks never lean on them.
        src = self._layout_source()
        stock = self._stock_view(src)
        avoid = sorted(set(unserved_for(stock)) | self._probe_unserved)
        groups, missing = recipe_groups(stock, rec, rec.max_groups, avoid=avoid)
        opt = self._opt_choice(key, rec, src)
        if opt is not None:
            named = opt.namer(self._namer)
            self._channels = [named.channel(g, f) for g in opt.groups
                              for f in self._fields(named, g)]
        else:
            self._channels = [stock.channel(g, f) for g in groups
                              for f in self._fields(stock, g)]
        if {"soi", "dur"} <= set(rec.needs) | set(rec.wants) and \
                _derived.can_add_eoi(self._channels):
            # end of injection, worked out from the row's SOI and duration
            self._channels.append(_derived.eoi_channel())
        self._refresh_sel()
        self._fill_browse(self._current_group(), None)
        if opt is not None:
            text = "Optimised blocks %s (instead of %s): %s. %s" % (
                ", ".join(map(str, opt.groups)), ", ".join(map(str, groups)) or "-",
                self._opt_note(opt), rec.how)
        else:
            text = "Blocks %s. %s" % (", ".join(map(str, groups)) or "-", rec.how)
            if missing:
                from ..logtune.roles import ROLE_LABELS
                text = ("Not in any block this ECU serves: %s. "
                        % ", ".join(ROLE_LABELS.get(r, r) for r in missing)) + text
            text = self._opt_failed_note(key, rec, src) + text
        self.preset_hint.setText(text)
        self._tag_path(key)
        self._opt = (key, opt) if opt is not None else None
        self._probe_if_needed()

    # ---- optimised logging blocks (docs/LOGGING_BLOCKS_PLAN.md) --------
    def _use_optimised(self) -> bool:
        cb = getattr(self, "opt_cb", None)
        return cb.isChecked() if cb is not None else _use_optimised_setting()

    def _layout_source(self):
        """(manifest, value_at) of the optimised logging blocks for this
        pane's controller: the open file's own record, checked against the
        file (``value_at``); else the record filed under the identity the ECU
        reported (``value_at`` None -- the probe confirms it). (None, None)
        when there is none."""
        try:
            from .blockpack import manifest as _m, service as _svc
            from .blockpack.provider import provider_for
            ecu = self.conn.ecu()
            plat = _svc.PLATFORM_OF_ECU.get(ecu)
            if not plat:
                return None, None
            prim = self._primary()
            if prim is not None and _binary_platform(prim) == ecu:
                prov = provider_for(prim)
                if prov is not None:
                    ref = getattr(self._workspace(), "project_ref", None)
                    m = _m.load_extra(ref.set.extra) if ref is not None else None
                    if m is None:
                        for k in prov.identity().keys:
                            m = _m.load_for_identity(_prefs(), plat, k)
                            if m is not None:
                                break
                    if m is not None and m.platform == plat:
                        return m, prov.value_at
            ident = self._ecu_identity()
            if ident:
                m = _m.load_for_identity(_prefs(), plat, _svc.report_key(plat, ident))
                if m is not None and m.platform == plat:
                    return m, None
        except Exception:
            pass
        return None, None

    def _stock_view(self, src):
        """This pane's namer with the cells built for logging hidden."""
        m, value_at = src
        if m is None:
            return self._namer
        from .blockpack.namer import StockNamer
        hide = (m.valid_cells(value_at) if value_at is not None
                else {c.where for c in m.cells})
        return StockNamer(self._namer, hide)

    @staticmethod
    def _content(obj) -> str:
        from . import userpresets as _up
        from .blockpack import requirements as _q
        reqs = (_q.from_user_preset(obj) if isinstance(obj, _up.UserPreset)
                else _q.from_recipe(obj))
        return _q.content_key(reqs)

    def _opt_layout(self, key, obj, src):
        """The preset's optimised layout, whether or not the ECU has it."""
        if not self._use_optimised():
            return None
        from .blockpack import service as _svc
        try:
            return _svc.optimised_for(src[0], key, self._content(obj), src[1])
        except Exception:
            return None

    def _opt_choice(self, key, obj, src):
        """The optimised layout to read preset ``key`` from now, or None (none
        built, the option off, or the ECU answered them wrongly)."""
        o = self._opt_layout(key, obj, src)
        if o is None:
            return None
        st = self._probe_state.get((key, tuple(o.groups)))
        return None if st is not None and not st[0] else o

    def _opt_note(self, o) -> str:
        st = self._probe_state.get((o.key, tuple(o.groups)))
        if st is not None:
            return "the ECU has them"
        if self._worker is None:
            return "checked with the ECU when you connect"
        return "checking them with the ECU..."

    def _opt_failed_note(self, key, obj, src) -> str:
        o = self._opt_layout(key, obj, src)
        st = self._probe_state.get((key, tuple(o.groups))) if o is not None else None
        if st is None or st[0]:
            return ""
        return ("The ECU does not have this preset's optimised blocks (%s): write the file "
                "to the ECU to use them. Until then, the usual blocks. " % st[1])

    def _opt_title(self, title, key, obj, src) -> str:
        o = self._opt_layout(key, obj, src)
        if o is None:
            return title
        st = self._probe_state.get((key, tuple(o.groups)))
        if st is not None and not st[0]:
            return title
        n = len(o.groups)
        return "%s  (optimised: %d block%s)" % (title, n, "" if n == 1 else "s")

    def _fields(self, namer, group):
        """``_cell_fields`` on a given namer (the stock view or the optimised one)."""
        if not getattr(namer, "available", False):
            return list(range(4))
        try:
            return list(namer.cell_fields(group))
        except Exception:
            return list(range(namer.slots(group)))

    def _probe_if_needed(self):
        """Read the chosen preset's optimised blocks once (connected, not
        recording, not already answered on this connection)."""
        if self._opt is None or self._worker is None or self._logging:
            self._set_logging_ui(self._logging, connected=self._worker is not None)
            return
        key, o = self._opt
        k = (key, tuple(o.groups))
        if k in self._probe_state or (self._probing is not None and self._probing[1] == k):
            return
        self._probe_token += 1
        self._probing = (self._probe_token, k, o)
        self._worker.request_probe(self._probe_token, o.groups)
        self._set_logging_ui(False)          # Start waits for the answer

    def _on_probed(self, token, read):
        if self._probing is None or self._probing[0] != token:
            return
        _t, k, o = self._probing
        self._probing = None
        from .blockpack import probe as _probe
        empty = tuple(o.manifest.empty) if len(o.manifest.empty) == 2 else (0x25, 0x00)
        read = read or {}
        res = _probe.check(read, _probe.expectations(o.manifest, o.groups), empty)
        self._probe_state[k] = (res.ok, res.describe())
        if not res.ok:
            # not a filled stock group that answered: its own cells are what
            # the usual blocks (of this preset and the others) read
            self._probe_unserved |= set(_probe.unserved(res, read, o.manifest))
            self._say("%s: optimised blocks not in the ECU (%s); using the usual blocks."
                      % (self.title(), res.describe()))
        else:
            self._say("%s: optimised blocks %s confirmed." % (
                self.title(), ", ".join(map(str, o.groups))))
        self._set_logging_ui(self._logging)
        self._fill_presets()
        if not self._logging and self.preset_box.currentData() == k[0]:
            self._apply_preset()             # channels follow the answer

    def _opt_toggled(self, on):
        try:
            _prefs().setValue(OPT_KEY, "true" if on else "false")
        except Exception:
            pass
        self._fill_presets()
        if self.preset_box.currentData() and not self._logging:
            self._apply_preset()

    def _sync_opt_btn(self):
        btn = getattr(self, "opt_btn", None)
        if btn is None:
            return
        try:
            from .. import gui_blockpack as _gbp
            ws = self._workspace()
            prim = getattr(ws, "primary", None)
            ok = (prim is not None and _binary_platform(prim) == self.conn.ecu()
                  and _gbp.availability(ws) is None)
        except Exception:
            ok = False
        btn.setEnabled(ok)

    def _open_optimiser(self):
        from .. import gui_blockpack as _gbp
        ws = self._workspace()
        prim = getattr(ws, "primary", None)
        if prim is None or _binary_platform(prim) != self.conn.ecu():
            QtWidgets.QMessageBox.information(
                self, "Build logging blocks",
                "Open the %s file in a tab first: the blocks are laid out in the file, "
                "which is then written to the ECU." % self.title())
            return
        _gbp.open_for(ws)

    def _on_mem_probed(self, works, why):
        """Say so once, on connect, rather than after a drive of N/A columns."""
        self._mem_state = why
        self._say(why)
        if not works and any(c.is_memory for c in self._channels):
            QtWidgets.QMessageBox.warning(
                self, "Data logging",
                "%s\n\nThe AST channels will log as N/A. Everything else still "
                "works." % why)

    def _refresh_sel(self):
        self.sel.setRowCount(len(self._channels))
        for r, c in enumerate(self._channels):
            self.sel.setItem(r, 0, QtWidgets.QTableWidgetItem(
                "calc" if c.is_derived else "G%d/%d" % (c.group, c.field + 1)))
            name = QtWidgets.QTableWidgetItem(c.title)
            name.setToolTip(_name_tip(c))
            self.sel.setItem(r, 1, name)
            self.sel.setItem(r, 2, QtWidgets.QTableWidgetItem(""))
        # the widths stay as set (or as the user dragged them)
        self._sync_preset_buttons()          # Save as... needs a cell to keep
        self._push_watch()                   # a ticked cell reads at once

    def _push_watch(self, sync_chart=True):
        """Tell the connection which cells are ticked, so each shows its
        live value now rather than when logging starts."""
        w = getattr(self, "_worker", None)
        if w is not None and hasattr(w, "set_watch"):
            gen = w.set_watch(list(self._channels))
            if isinstance(gen, int):
                self._mon_gen = gen
        if sync_chart:
            self._sync_monitor_chart()

    def _monitor_time(self):
        """Seconds on the monitor clock (monotonic, started by the first
        monitored pass of the connection)."""
        now = time.monotonic()
        if self._mon_t0 is None:
            self._mon_t0 = now
        return now - self._mon_t0

    def _sync_monitor_chart(self, force=False):
        """The strip chart shows the ticked cells: when that set changes the
        series are reset (the old ones no longer mean anything). Not while
        recording -- the recording's own cells are on it."""
        if self._logging or getattr(self, "chart", None) is None:
            return
        sig = tuple((c.key, c.title, c.unit) for c in self._channels)
        if not force and sig == self._chart_sig:
            return
        self._chart_sig = sig
        self.chart.set_data([], [[] for _ in self._channels],
                            [c.title for c in self._channels],
                            [c.unit for c in self._channels])
        self._show_monitor_info()

    def _monitor_groups(self):
        # The browsed group is read on every pass too (the worker adds it).
        groups = {c.group for c in self._channels
                  if not c.is_derived and not c.is_memory}
        if getattr(self, "_worker", None) is not None:
            groups.add(self._current_group())
        return len(groups)

    def _show_monitor_info(self):
        """Many groups monitored at once is many requests per pass: say how
        many, and that a slow link (KW1281, the K-line) will show it."""
        n = self._monitor_groups()
        self._mon_groups_note = n
        if getattr(self, "rate", None) is None:
            return
        tip = ""
        if n > 1:
            tip = ("%d measuring blocks are read for every update, so each "
                   "refreshes at 1/%d of the single-block rate." % (n, n))
            if getattr(self, "conn", None) is not None and \
                    self.conn.ecu() == "EDC15" or n > 4:
                tip += (" The K-line (especially KW1281, EDC15) is slow: "
                        "tick fewer groups for a faster display.")
        self.rate.setToolTip(tip)

    def _on_monitored(self, gen, texts, values):
        """One monitor pass of the ticked cells while not recording: the chart
        and the value column run before Start, and between recordings."""
        if self._logging or gen != self._mon_gen:
            return                      # recording fills these; or a stale pass
        if len(texts) != len(self._channels):
            return
        self._sync_monitor_chart()
        self.chart.append(self._monitor_time(), values)

    def _on_watched(self, pairs):
        """Live readings of the ticked cells while not logging."""
        if self._logging:
            return                      # the rows being logged fill them
        rows = {c.key: r for r, c in enumerate(self._channels)}
        for key, text in pairs:
            r = rows.get(key)
            it = self.sel.item(r, 2) if r is not None else None
            if it is not None:
                it.setText(_units.convert_text(text))

    def _clear_sel_values(self):
        for r in range(self.sel.rowCount()):
            it = self.sel.item(r, 2)
            if it is not None:
                it.setText("")

    def _remove_selected(self):
        rows = sorted({i.row() for i in self.sel.selectedItems()}, reverse=True)
        for r in rows:
            if 0 <= r < len(self._channels):
                del self._channels[r]
        self._refresh_sel()
        self._fill_browse(self._current_group(), None)

    def _clear_selected(self):
        self._channels = []
        self._refresh_sel()
        self._fill_browse(self._current_group(), None)

    # ---- logging ------------------------------------------------------
    def _project_ref(self):
        """The project of the tab this pane's binary is open in, if any."""
        ws = self._workspace()
        return getattr(ws, "project_ref", None), ws

    def _sync_destination(self):
        """Offer "Keep in project" when this pane's binary is in a project."""
        ref, _ws = self._project_ref()
        if ref is None:
            self.keep_in_project.setVisible(False)
        else:
            full = ("Keep the log in the project %s (%s) -- export it from the "
                    "Project panel" % (ref.doc.title, ref.set.name))
            # A project and set name can be long, and a check box never wraps: its text
            # made the whole dialog wider than the screen (the cut-off Value columns).
            fm = self.keep_in_project.fontMetrics()
            self.keep_in_project.setText(fm.elidedText(
                "Keep the log in the project %s" % ref.doc.title,
                QtCore.Qt.TextElideMode.ElideMiddle, 420))
            self.keep_in_project.setToolTip(full)
            self.keep_in_project.setVisible(True)
        self._dest_changed()

    def _into_project(self) -> bool:
        # isHidden, not isVisible: this also runs before the dialog is shown
        return not self.keep_in_project.isHidden() and \
            self.keep_in_project.isChecked() and self._project_ref()[0] is not None

    def _dest_changed(self, *_a):
        to_file = not self._into_project()
        for w in (self.path_label, self.path_edit, self.path_btn):
            w.setEnabled(to_file)

    def _set_default_path(self):
        """Name the file after THIS pane's binary, so two concurrent logs never
        land on the same path."""
        from .. import recent as _recent
        ident = ""
        prim = self._primary()
        # Only a binary of THIS controller names the file: _primary() falls
        # back to the tab in front, whose name belongs to another controller.
        want = self.PLATFORM_OF_ECU.get(self.conn.ecu())
        plat = (getattr(prim, "platform", None) or "").lower() if prim is not None else ""
        if prim is not None and want and plat == want:
            ref = self._project_ref()[0]
            if ref is not None:
                # a project's binary: "<project> - <set>" (its label is
                # "<project> ▸ <set> · <branch> (<version>)", not a file name)
                ident = "%s - %s" % (ref.doc.title, ref.set.name)
            else:
                ident = os.path.splitext(prim.binfile.name)[0].replace(
                    " (unsaved)", "")
        if not ident:
            ident = (self.conn.ecu() or "").lower()
        path = os.path.join(_recent.get_last_dir("log"), _lf.default_name(ident))
        # Two panes named in the same second (or the same controller twice)
        # must still get two files.
        taken = {p.path_edit.text() for p in list(ConnPane._panes_alive)
                 if p is not self and hasattr(p, "path_edit")}
        stem, ext = os.path.splitext(path)
        n = 2
        while path in taken or os.path.exists(path):
            path = "%s-%d%s" % (stem, n, ext)
            n += 1
        self.path_edit.setText(path)
        self._sync_destination()

    def _pick_path(self):
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "Log file for %s" % self.title(), self.path_edit.text(),
            "CSV data log (*.csv);;All files (*)")
        if path:
            if not os.path.splitext(path)[1]:
                path += ".csv"
            self.path_edit.setText(path)

    def _set_logging_ui(self, logging_, connected=True):
        self.start_btn.setEnabled(connected and not logging_
                                  and getattr(self, "_probing", None) is None)
        self.pause_btn.setEnabled(logging_)
        self.stop_btn.setEnabled(logging_)
        if not logging_:
            self.pause_btn.setChecked(False)
            self._stop_clock()
        self.state_changed.emit()

    def _start_clock(self):
        self._rec_clock.start()
        self._clock_timer.start()
        self._show_clock()

    def _stop_clock(self):
        self._rec_clock.stop()
        self._clock_timer.stop()
        self.clock_lbl.setText("")

    def _show_clock(self):
        html = self._rec_clock.html()
        if html != getattr(self, "_clock_shown", None):
            self._clock_shown = html
            self.clock_lbl.setText(html)

    def _start_clicked(self):
        """The tab's own Start logging (see the wiring in _build_body)."""
        return self._start()

    def _stop_clicked(self):
        """The tab's own Stop: stop and keep the log, as the master Stop does."""
        self._stop_logging(finish=True)

    def _start(self, quiet=False):
        if self._worker is None:
            return False
        if self._probing is not None:
            self._say("%s: checking the optimised blocks with the ECU -- a moment."
                      % self.title())
            return False
        if not self._channels:
            why = "Tick at least one cell to log for %s." % self.title()
            if quiet:
                self._say(why)
            else:
                QtWidgets.QMessageBox.information(self, "Data logging", why)
            return False
        self._sync_destination()
        self._keep_ref = None
        path = self.path_edit.text().strip()
        if self._into_project():
            # recorded to a working copy; it goes into the project on Stop
            ref, ws = self._project_ref()
            work = os.path.join(ref.doc.tmpdir, "logs-live")
            os.makedirs(work, exist_ok=True)
            path = os.path.join(work, os.path.basename(path)
                                or _lf.default_name(self.title()))
            # The default name is only checked against the log folder, so a
            # second recording in the same second would reuse this working
            # copy -- the one the last Stop may still be putting into the
            # project (OVT Logger does that on a worker thread).
            stem, ext = os.path.splitext(path)
            n = 2
            while os.path.exists(path):
                path = "%s-%d%s" % (stem, n, ext)
                n += 1
            self._keep_ref = (ws, path)
        elif not path:
            self._pick_path()
            path = self.path_edit.text().strip()
            if not path:
                return False
        try:
            self._rec_gen = self._worker.start_logging(self._channels, path)
        except OSError as ex:
            QtWidgets.QMessageBox.critical(self, "Data logging",
                                           "Cannot write %s: %s" % (path, ex))
            return False
        from .. import recent as _recent
        if self._keep_ref is None:
            _recent.set_last_dir(os.path.dirname(path), "log")
        self._log_path = path
        self._last_log_file = "" if self._keep_ref is not None else path
        self._t0 = None
        self._rec_base = None
        self._live = _lf.DataLog(channels=[_lf.Channel(c.group, c.field, c.label, c.unit, c.signal,
                                                       derived=c.derived)
                                           for c in self._channels])
        # The chart keeps running from the monitor (it already shows these
        # cells); only the recording's own clock and rows start here.
        self._sync_monitor_chart()
        self._logging = True
        self._start_clock()
        self.chart.set_live(self.live_chk.isChecked())
        self._set_logging_ui(True)
        self._say("Logging to %s" % path)
        return True

    def _live_toggled(self, on):
        """Live view on/off: remembered, and applied at once -- to the graph of a
        recording and to the one that runs before Start and between logs."""
        _remember_live_view(on)
        self.chart.set_live(on)

    def _keep_log(self, path, done=None):
        """Put a finished log into the project it was recorded for (once).
        True / False when settled here; None when the standalone logger is
        writing it into the .ovt on a worker thread -- ``done(kept)`` follows
        on the GUI thread."""
        keep = getattr(self, "_keep_ref", None)
        if not keep or keep[1] != path:
            return False
        self._keep_ref = None
        ws, path = keep
        try:
            later = getattr(self._window, "keep_log_async", None)
            if later is not None:           # the standalone logger
                got = later(ws, path, self, done)
                return None if got is None else bool(got)
            own = getattr(self._window, "keep_log", None)
            if own is not None:
                return bool(own(ws, path, self))
            from .. import gui_project as _gp
            return _gp.keep_log(ws.win, ws, path)
        except Exception as ex:
            QtWidgets.QMessageBox.warning(
                self, "Data logging", "The log could not be put into the "
                "project (%s); it is at %s" % (ex, path))
            return False

    def _pause(self, on):
        self._rec_clock.pause(on)
        self._show_clock()
        if self._worker is not None:
            self._worker.pause(on)
            self._say("Paused (session kept alive)." if on else "Logging resumed.")

    def _stop_logging(self, finish=True):
        """Stop. Recording ends, the connection stays up and goes back to
        browsing -- nothing here touches the link. The cheap part runs now
        (close the file, flip the buttons); keeping the log and loading it
        into the viewer follow from the event loop, after the buttons have
        repainted. ``finish=False`` returns ``(path, rows)`` instead, for
        the master Stop to finish every pane's log in one go."""
        if not self._logging and not self._log_path:
            return None
        self._logging = False
        self.chart.set_live(self.live_chk.isChecked())
        self.chart.flush()
        if self._worker is not None:
            self._worker.stop_logging()
            # back to monitoring; the chart is kept unless the ticked cells
            # changed meanwhile
            self._push_watch(sync_chart=self._chart_sig is not None)
        self._set_logging_ui(False)
        path, self._log_path = self._log_path, ""
        rows = self._live.rows
        if not path:
            return None
        self._set_default_path()
        self._say("Logging stopped. %d rows." % rows)
        if not finish:
            return path, rows
        QtCore.QTimer.singleShot(0, self, lambda: self._finish_log(path, rows))
        return None

    def _finish_log(self, path, rows, ended=False):
        """Keep a stopped (or cut-off) log and hand it to the viewer."""
        head = "Session ended." if ended else "Logging stopped."

        def said(kept):
            try:
                if kept:
                    self._say("%s %d rows kept in the project (saved with it)." % (head, rows))
                else:
                    self._say("%s %d rows written to %s" % (head, rows, path))
            except RuntimeError:
                pass                    # the window closed while it was kept
        kept = self._keep_log(path, done=said)
        if kept is None:
            self._say("%s %d rows; putting them into the project..." % (head, rows))
        else:
            said(kept)
        self.log_finished.emit(path)

    def _on_logged(self, gen, stamp, texts, values):
        if not self._logging or gen != self._rec_gen:
            return                      # a row from before Stop, still in flight
        if self._t0 is None:
            self._t0 = stamp
        self._live.append(stamp, texts)
        # the row's own stamp, not when the GUI got to it
        if self._rec_base is None:
            self._rec_base = (self._monitor_time(), stamp)
        mt, st = self._rec_base
        # the Value column is Qt's own drawing and a few microseconds of Python: it
        # follows every row, Live view or not (the strip chart is what costs time)
        for r, txt in enumerate(texts):
            it = self.sel.item(r, 2)
            if it is not None:
                it.setText(_units.convert_text(txt))
        self.chart.append(mt + (stamp - st).total_seconds(), values,
                          age=(datetime.now() - stamp).total_seconds())
        self._show_rate(self._hz.tick(), self._live.rows)

    def _show_rate(self, hz, rows=None):
        """The readings per second over the last few seconds (a measuring
        block while browsing, a whole row while logging), with the rows
        recorded so far while logging."""
        if hz is None:
            return
        n = getattr(self, "_mon_groups_note", 0)
        if rows is None:
            # a pass over several monitored groups: say so, so a slow
            # refresh is understood
            self.rate.setText("%.1f Hz" % hz if n <= 1
                              else "%.1f Hz, %d groups" % (hz, n))
        else:
            self.rate.setText("%d rows, %.1f Hz" % (rows, hz))

class RecordClock:
    """How long the current recording has been going: from Start logging, not
    from connecting, and not counting the time spent paused."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self.running = False
        self._t0 = 0.0
        self._lost = 0.0               # seconds spent paused so far
        self._paused_at = None

    def start(self):
        self.running = True
        self._t0 = self._clock()
        self._lost = 0.0
        self._paused_at = None

    def pause(self, on):
        if not self.running:
            return
        now = self._clock()
        if on and self._paused_at is None:
            self._paused_at = now
        elif not on and self._paused_at is not None:
            self._lost += now - self._paused_at
            self._paused_at = None

    def stop(self):
        self.running = False
        self._paused_at = None

    @property
    def paused(self):
        return self.running and self._paused_at is not None

    def elapsed(self) -> float:
        if not self.running:
            return 0.0
        now = self._paused_at if self._paused_at is not None else self._clock()
        return max(0.0, now - self._t0 - self._lost)

    def text(self) -> str:
        """``02:15``; ``1:02:15`` from an hour on; empty when not recording."""
        if not self.running:
            return ""
        s = int(self.elapsed())
        h, m, s = s // 3600, s // 60 % 60, s % 60
        return "%d:%02d:%02d" % (h, m, s) if h else "%02d:%02d" % (m, s)

    def html(self) -> str:
        """The label's text: a red dot while recording, amber 'paused' while paused."""
        if not self.running:
            return ""
        if self.paused:
            return "<span style='color:#ff7f0e'>%s paused</span>" % self.text()
        return "<span style='color:#d62728'>&#9679;</span> %s" % self.text()


class RateMeter:
    """Readings per second over the last :attr:`WINDOW` seconds: steady
    within a second of a change (a group added, the speed raised), where the
    average since Start took the whole recording to show one."""

    WINDOW = 3.0

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._t: List[float] = []

    def reset(self):
        self._t.clear()

    def tick(self) -> Optional[float]:
        """Count a reading; the rate, or None until there are two."""
        now = self._clock()
        self._t.append(now)
        cut = now - self.WINDOW
        while len(self._t) > 2 and self._t[0] < cut:
            self._t.pop(0)
        span = self._t[-1] - self._t[0]
        if len(self._t) < 2 or span <= 0:
            return None
        return (len(self._t) - 1) / span


#: Rows sampled to pick column widths, instead of scanning all of them.
VIEW_WIDTH_SAMPLE = 150



#: QSettings key: the Dual logging box as it was last left
DUAL_KEY = "datalog/dual"
#: QSettings key: the logging window's size and place as it was last left
GEOM_KEY = "datalog/geometry"


def _prefs():
    """Where the logger's own switches are kept (tests point it elsewhere)."""
    return QtCore.QSettings(*branding.QSETTINGS)


#: whether presets read their optimised logging blocks (the pane's check box)
OPT_KEY = "datalog/use_optimised_blocks"


def _use_optimised_setting() -> bool:
    try:
        return str(_prefs().value(OPT_KEY, "true")).lower() != "false"
    except Exception:
        return True


def refresh_optimised() -> None:
    """Tools > Build logging blocks changed a file's layout: every open
    logger relabels its presets and resolves the chosen one again (not one
    that is recording)."""
    for pane in list(ConnPane._panes_alive):
        try:
            pane._fill_presets()
            pane._sync_opt_btn()
            if pane.preset_box.currentData() and not pane._logging:
                pane._apply_preset()
        except Exception:
            continue


#: QSettings key: the pane's Live view box (graph and values updated while recording)
LIVE_KEY = "datalog/live_view"


def _live_view_setting() -> bool:
    try:
        return str(_prefs().value(LIVE_KEY, "true")).lower() != "false"
    except Exception:
        return True


def _remember_live_view(on: bool) -> None:
    try:
        _prefs().setValue(LIVE_KEY, "true" if on else "false")
    except Exception:
        pass


def _remembered_dual() -> bool:
    try:
        return str(_prefs().value(DUAL_KEY, False)).lower() in ("true", "1")
    except Exception:
        return False


def _remember_dual(on: bool) -> None:
    try:
        _prefs().setValue(DUAL_KEY, bool(on))
    except Exception:
        pass

class DataLogDialog(QtWidgets.QDialog):
    """Live logging for one controller, or for two at once.

    Dual logging exists because the interesting questions span both boxes: the
    transmission commands a shift and the engine answers it, and a shift start
    inferred from a TCU ratio change says nothing about what the engine did in
    the same hundred milliseconds. The engine on K-line and the transmission on
    CAN are separate physical layers, so there is no bus contention and each
    side keeps its own full sample rate; both workers stamp from the same clock,
    which is what makes the two files line up afterwards.

    One tab per controller, each with its own cable, blocks, cells and file,
    plus the master row that connects and logs them together.
    """

    def __init__(self, window, parent=None):
        super().__init__(parent or (window if isinstance(window, QtWidgets.QWidget) else None))
        self._window = window
        self._viewed: Optional[_lf.DataLog] = None
        self._pending_view = None        # path waiting for the viewer
        self._view_queued = False
        self.setWindowTitle("Data logging")
        try:
            from ..gui import app_icon
            self.setWindowIcon(app_icon())
        except Exception:
            pass
        # never taller than the screen: 760 did not fit a laptop's
        # (the size it was left at comes back in showEvent)
        from ..gui_fit import fit_to_screen
        fit_to_screen(self, 1020, 760, 0.95, 0.88)
        self._placed = False
        v = QtWidgets.QVBoxLayout(self)

        # The shared status line is built first even though it sits at the
        # bottom: adding a pane connects its status_msg straight away, so the
        # label has to exist before any pane does.
        self.status = QtWidgets.QLabel("")
        self.status.setStyleSheet("color: gray")
        self.status.setWordWrap(True)
        # Two lines are always reserved: the live fast-logging status changes twice a
        # second and a message that wraps on one update and not the next made every
        # widget above it jump.
        self.status.setMinimumHeight(2 * self.status.fontMetrics().lineSpacing() + 2)
        self.status.setAlignment(QtCore.Qt.AlignmentFlag.AlignTop | QtCore.Qt.AlignmentFlag.AlignLeft)

        # -- binaries row (standalone only) --------------------------------
        # With no main window there are no tabs to borrow a binary from, so the
        # files that name the cells are opened here -- the flasher's File row.
        if getattr(window, "standalone", False):
            v.addLayout(self._build_bin_row())

        # -- master row ---------------------------------------------------
        mr = QtWidgets.QHBoxLayout()
        self.dual_chk = QtWidgets.QCheckBox("Dual logging")
        self.dual_chk.setToolTip(
            "Log a second controller at the same time -- engine on K-line and transmission\n"
            "on CAN use different pins, so neither slows the other down. Each writes its own\n"
            "file, named after the binary open in its tab.")
        self.dual_chk.toggled.connect(self._dual_toggled)
        mr.addWidget(self.dual_chk)
        mr.addSpacing(12)
        self.m_connect = QtWidgets.QPushButton("Connect")
        self.m_connect.clicked.connect(self._master_connect)
        mr.addWidget(self.m_connect)
        self.m_start = QtWidgets.QPushButton("Start logging")
        self.m_start.clicked.connect(self._master_start)
        mr.addWidget(self.m_start)
        self.m_pause = QtWidgets.QPushButton("Pause")
        self.m_pause.setCheckable(True)
        self.m_pause.toggled.connect(self._master_pause)
        mr.addWidget(self.m_pause)
        self.m_stop = QtWidgets.QPushButton("Stop")
        self.m_stop.clicked.connect(self._master_stop)
        mr.addWidget(self.m_stop)
        mr.addStretch(1)
        v.addLayout(mr)

        # -- one tab per controller, plus the viewer ----------------------
        self.tabs = QtWidgets.QTabWidget()
        v.addWidget(self.tabs, 1)

        self._panes: List[ConnPane] = []
        first = ConnPane(window, scope="a")
        first.conn.default_from_platform(getattr(window, "primary", None))
        self._add_pane(first)
        # The second pane defaults to the other side of the pair, so turning
        # dual logging on is usually the only click needed.
        second = ConnPane(window, default_ecu=("EDC16" if first.conn.is_tcu() else "ZF6HP"),
                          scope="b")
        self._second = second
        second.status_msg.connect(lambda m, p=second: self._pane_said(p, m))
        second.log_finished.connect(self._load_view)
        second.state_changed.connect(self._refresh_master)

        self.viewer = self._build_viewer()
        self.tabs.addTab(self.viewer, "Log file")

        v.addWidget(self.status)
        self._refresh_master()
        # dual logging as it was left last time (the first pane in front)
        if _remembered_dual():
            self.dual_chk.setChecked(True)
            self.tabs.setCurrentIndex(0)

    # ---- binaries (standalone) ----------------------------------------
    def _build_bin_row(self):
        brow = QtWidgets.QHBoxLayout()
        brow.addWidget(QtWidgets.QLabel("Binaries:"))
        self.bin_lbl = QtWidgets.QLabel()
        self.bin_lbl.setTextInteractionFlags(
            QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        brow.addWidget(self.bin_lbl, 1)
        self.bin_btn = QtWidgets.QPushButton("Open project or binary...")
        self.bin_btn.setToolTip(
            "Open the car's project (.ovt) or its ECU or TCU file so its measuring-block\n"
            "cells are named. A log recorded against a project goes into it.\n"
            "One file per controller: an engine file and a transmission file can both\n"
            "be open for dual logging; opening another for the same controller replaces it.")
        self.bin_btn.clicked.connect(self._pick_binary)
        brow.addWidget(self.bin_btn)
        self._update_bin_label()
        return brow

    def _update_bin_label(self):
        names = self._window.names()
        self.bin_lbl.setText(", ".join(names) if names else
                             "none -- cells are unnamed until a binary is open")

    def _pick_binary(self):
        from .. import recent as _recent
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "Open a binary to name the cells", _recent.get_last_dir(),
            "Projects and binaries (*.ovt *.bin *.ori *.sgo *.dim *.frf *.edc16 "
            "*.edc15 *.6hp *.8hp *.hvac *.vdo);;OVT projects (*.ovt);;"
            "All files (*)")
        if path:
            self.open_binary(path)

    def open_binary(self, path):
        """Standalone: open ``path`` to name cells from, and retarget a pane to
        its controller when none is on it yet. True when it loaded."""
        if not self._window.open_path(path, self):
            return False
        self._update_bin_label()
        prim = self._window.primary
        want = ConnectionBar.PLATFORM_ECU.get((getattr(prim, "platform", None) or "").lower())
        panes = self._panes + ([self._second] if self._second not in self._panes else [])
        # Point the front pane at this file's controller -- unless a pane is
        # already on it (dual logging set up by hand) or the front pane is live.
        if want and not any(p.conn.ecu() == want for p in self._panes) \
                and not self.pane.is_connected():
            self.pane.conn.default_from_platform(prim)
        for p in panes:
            p._sync_namer()
            p._update_src_hint()
        return True

    # ---- panes --------------------------------------------------------
    def _add_pane(self, pane):
        pane.status_msg.connect(lambda m, p=pane: self._pane_said(p, m))
        pane.log_finished.connect(self._load_view)
        pane.state_changed.connect(self._refresh_master)
        self._panes.append(pane)
        self.tabs.insertTab(len(self._panes) - 1, pane, pane.title())
        return pane

    @property
    def panes(self):
        """The connections in use: one, or two with dual logging on."""
        return list(self._panes)

    @property
    def pane(self) -> "ConnPane":
        """The pane in front, or the first one when the viewer tab is up. The
        single-connection attributes below all read through this."""
        w = self.tabs.currentWidget()
        return w if isinstance(w, ConnPane) else self._panes[0]

    # Kept so callers and tests written against the single-connection dialog
    # keep working: they mean "the connection in front".
    @property
    def conn(self):
        return self.pane.conn

    @property
    def preset_box(self):
        return self.pane.preset_box

    @property
    def preset_hint(self):
        return self.pane.preset_hint

    @property
    def path_edit(self):
        return self.pane.path_edit

    @property
    def group_box(self):
        return self.pane.group_box

    @property
    def _namer(self):
        return self.pane._namer

    @property
    def _channels(self):
        return self.pane._channels

    @property
    def _worker(self):
        return self.pane._worker

    def _apply_preset(self, *a):
        return self.pane._apply_preset(*a)

    def _pane_said(self, pane, msg):
        """One shared status line. With two connections an unlabelled message
        is worse than none -- 'Group 213: not available' needs to say which
        box refused."""
        self.status.setText(msg if len(self._panes) < 2 else "%s: %s" % (pane.title(), msg))

    def _dual_toggled(self, on):
        _remember_dual(on)
        if on:
            if self._second not in self._panes:
                self._add_pane(self._second)
            self.tabs.setCurrentWidget(self._second)
        else:
            if self._second in self._panes:
                if self._second.is_connected():
                    self._second.shutdown()
                i = self.tabs.indexOf(self._second)
                if i >= 0:
                    self.tabs.removeTab(i)
                self._second.setParent(None)
                self._panes.remove(self._second)
        self._retitle_tabs()
        self._refresh_master()

    def _retitle_tabs(self):
        for p in self._panes:
            i = self.tabs.indexOf(p)
            if i >= 0 and self.tabs.tabText(i) != p.title():
                self.tabs.setTabText(i, p.title())

    # ---- master controls ----------------------------------------------
    def _refresh_master(self):
        self._retitle_tabs()
        conn = [p for p in self._panes if p.is_connected()]
        logging_ = [p for p in self._panes if p.is_logging()]
        many = len(self._panes) > 1
        self.m_connect.setText(("Disconnect all" if many else "Disconnect") if conn
                               else ("Connect all" if many else "Connect"))
        self.m_start.setEnabled(bool(conn) and not logging_)
        self.m_pause.setEnabled(bool(logging_))
        self.m_stop.setEnabled(bool(logging_))
        if not logging_ and self.m_pause.isChecked():
            self.m_pause.blockSignals(True)
            self.m_pause.setChecked(False)
            self.m_pause.blockSignals(False)

    def _master_connect(self):
        if any(p.is_connected() for p in self._panes):
            for p in self._panes:
                p.disconnect_now()
            return
        for p in self._panes:
            p.connect_now(quiet=len(self._panes) > 1)

    def _master_start(self):
        """Start every connected pane. Each file is its own, so a pane that
        cannot start (no cells ticked) does not stop the other."""
        started = [p for p in self._panes if p.is_connected() and p._start(quiet=len(self._panes) > 1)]
        if not started:
            return
        if len(started) < len([p for p in self._panes if p.is_connected()]):
            self.status.setText("Logging %s only -- the other connection had nothing to log."
                                % ", ".join(p.title() for p in started))

    def _master_pause(self, on):
        for p in self._panes:
            if p.is_logging():
                p.pause_btn.setChecked(on)

    def _master_stop(self):
        """Stop every recording first -- all files closed and all buttons
        flipped before anything slow -- then keep the logs together from one
        deferred call, after the window has repainted."""
        stopped = []
        for p in self._panes:
            if p.is_logging():
                got = p._stop_logging(finish=False)
                if got:
                    stopped.append((p, got))
        if stopped:
            QtCore.QTimer.singleShot(0, self, lambda: self._finish_logs(stopped))

    def _finish_logs(self, stopped):
        for p, (path, rows) in stopped:
            p._finish_log(path, rows)

    # ---- window events ------------------------------------------------
    def showEvent(self, ev):
        super().showEvent(ev)
        if not self._placed:
            self._placed = True
            self._restore_size()
        for p in self._panes:
            p._sync_namer()

    def _restore_size(self):
        """The size and place it was left at, shrunk onto the screen it
        opens on (a window left on a bigger monitor)."""
        from ..gui_fit import available, keep_on_screen
        try:
            geo = _prefs().value(GEOM_KEY)
            if geo is None or not self.restoreGeometry(geo):
                return
        except Exception:
            return
        g = available(self)
        if g is not None and (self.width() > g.width() or self.height() > g.height()):
            self.resize(min(self.width(), g.width()), min(self.height(), int(g.height() * 0.95)))
        keep_on_screen(self)

    def _keep_size(self):
        try:
            _prefs().setValue(GEOM_KEY, self.saveGeometry())
        except Exception:
            pass

    def changeEvent(self, ev):
        super().changeEvent(ev)
        if ev.type() == QtCore.QEvent.Type.ActivationChange and self.isActiveWindow():
            for p in self._panes:
                p._sync_namer()

    def closeEvent(self, ev):
        # Ask every worker to wind up BEFORE waiting on any, and wait against
        # one shared deadline: closing a dual session used to wait 5 s per
        # pane in turn and could sit there for ten seconds looking hung. A CAN
        # teardown is the slow one (TP 2.0 disconnect, J2534 close, often
        # through the 32-bit bridge), and both can do it at once. Past the
        # deadline the transport is cut, then the reaper takes over.
        self._keep_size()
        for p in self._panes:
            p.request_stop()
        ConnPane.wind_down(self._panes)
        super().closeEvent(ev)

    # ---- viewer -------------------------------------------------------
    def _build_viewer(self):
        w = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(w)
        top = QtWidgets.QHBoxLayout()
        ob = self.open_log_btn = QtWidgets.QPushButton("Open log...")
        ob.setToolTip("A log kept in a project, or a CSV file")
        ob.clicked.connect(self._open_log)
        top.addWidget(ob)
        self.export_btn = QtWidgets.QPushButton("Export As...")
        self.export_btn.setToolTip("Write this log in another layout: %s, VCDS " % branding.APP_NAME +
                                   "(advanced measuring blocks or classic)")
        self.export_btn.clicked.connect(self._export_as)
        top.addWidget(self.export_btn)
        top.addStretch(1)
        self.view_info = QtWidgets.QLabel("No log loaded.")
        self.view_info.setStyleSheet("color: gray")
        top.addWidget(self.view_info)
        v.addLayout(top)
        self.view_chart = StripChart()
        self.view_chart.setMinimumHeight(220)
        self.view_chart.cursorChanged.connect(self._cursor_row)
        v.addWidget(self.view_chart, 2)
        # A view over the parsed rows, not one item per cell: every row of a
        # long drive log is shown and nothing is built up front.
        self.view_model = _lv.LogTableModel(self)
        self.view_table = QtWidgets.QTableView()
        self.view_table.setModel(self.view_model)
        self.view_table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.view_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.view_table.verticalHeader().setDefaultSectionSize(
            self.view_table.fontMetrics().height() + 6)
        self.view_table.selectionModel().selectionChanged.connect(self._row_selected)
        v.addWidget(self.view_table, 3)
        self._loader = _lv.LogLoader(self)
        self._loader.loaded.connect(self._view_loaded)
        self._loader.failed.connect(self._view_failed)
        return w

    def _open_log(self):
        """Open log...: the logs kept in the open projects (newest first,
        under each project), or a CSV file. With no project logs it goes
        straight to the file picker."""
        from . import project_logs as _pl
        try:
            kept = _pl.kept_logs(self._window)
        except Exception:
            kept = []
        if not kept:
            return self._open_log_file()
        menu = QtWidgets.QMenu(self)
        last = None
        for k in kept:
            if k.project != last:
                if last is not None:
                    menu.addSeparator()
                head = menu.addAction("Kept in %s" % k.project)
                head.setEnabled(False)
                last = k.project
            act = menu.addAction(k.label + ("  (pinned)" if k.pinned else ""))
            act.triggered.connect(lambda _c=False, k=k: self.view_kept_log(k))
        menu.addSeparator()
        menu.addAction("From a file...", self._open_log_file)
        self._open_log_menu = menu                      # for the tests
        btn = getattr(self, "open_log_btn", None)
        pos = btn.mapToGlobal(btn.rect().bottomLeft()) if btn is not None \
            else QtGui.QCursor.pos()
        menu.popup(pos)

    def _open_log_file(self):
        from .. import recent as _recent
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "Open data log", _recent.get_last_dir("log"),
            "Data logs, %s and VCDS (*.csv *.txt *.log);;All files (*)" % branding.APP_NAME)
        if path:
            _recent.set_last_dir(os.path.dirname(path), "log")
            self.view_file(path)

    def view_kept_log(self, kept):
        """View a log kept in a project (project_logs.KeptLog)."""
        from . import project_logs as _pl
        try:
            path = _pl.working_copy(kept)
        except Exception as ex:
            QtWidgets.QMessageBox.critical(
                self, "Data log", "%s could not be read from %s: %s"
                % (kept.filename, kept.project, ex))
            return
        self.view_file(path)

    def view_file(self, path):
        """Show the log at ``path`` in the Log file tab, and bring the tab
        forward."""
        self._load_view(path)
        self.tabs.setCurrentWidget(self.viewer)

    def _load_view(self, path):
        """Queue the file for the viewer; do not read it here.

        Stop used to land straight in show_log, so the click handler did not
        return until a whole drive log had been turned into table items -- and
        with two connections it did that twice before the buttons even
        repainted. Queuing lets the stop finish, repaint and release the file
        first; coalescing means a dual stop loads the later log once rather
        than both in a row."""
        self._pending_view = path
        if not self._view_queued:
            self._view_queued = True
            QtCore.QTimer.singleShot(0, self._drain_view)

    def _drain_view(self):
        self._view_queued = False
        path, self._pending_view = self._pending_view, None
        if not path:
            return
        # parsed on a worker thread; _view_loaded shows it
        self.view_info.setText("Reading %s..." % os.path.basename(path))
        self._loader.load(path)

    def _view_loaded(self, got):
        self.show_log(got.log, got.secs, got.columns)

    def _view_failed(self, path, msg):
        self.view_info.setText("No log loaded.")
        QtWidgets.QMessageBox.critical(self, "Data log", "Cannot read %s: %s" % (path, msg))

    def show_log(self, log: _lf.DataLog, secs=None, columns=None):
        """Show ``log``: info line, chart and table. ``secs`` / ``columns``
        are the chart series when the loader already worked them out."""
        self._viewed = log
        # re-label channels from the binary where the file only has generic
        # names. With two connections open, the right map is the one whose
        # controller wrote this log, so pick the pane that can name its cells.
        namer = self._namer_for_log(log)
        for c in log.channels:
            if namer is not None and namer.available and not c.is_derived and \
                    (c.label.startswith("Group ") or not c.label):
                c2 = namer.channel(c.group, c.field)
                c.label, c.signal = c2.label, c2.signal
                c.unit = c.unit or c2.unit
        self.view_info.setText("%s - %d channels, %d rows, %.1f s (%s layout)" % (
            os.path.basename(log.path), len(log.channels), log.rows,
            (log.seconds()[-1] if log.rows else 0.0), log.layout))
        if secs is None:
            secs = log.seconds()
        if columns is None:
            columns = [log.column(i) for i in range(len(log.channels))]
        self.view_chart.window = 0.0
        self.view_chart.cursor = -1
        self.view_chart.set_data(secs, columns,
                                 [c.title for c in log.channels], [c.unit for c in log.channels])
        self.view_model.set_log(log, secs)
        self._size_view_columns(log)
        self.export_btn.setEnabled(True)

    def _namer_for_log(self, log):
        """Whichever open pane's map actually covers this log's groups. Naming
        a transmission log from the engine's block map would label every cell
        plausibly and wrongly."""
        want = {c.group for c in log.channels}
        best, best_hits = None, 0
        for p in self._panes:
            n = p._namer
            if not getattr(n, "available", False):
                continue
            hits = len(want & set(n.populated_groups()))
            if hits > best_hits:
                best, best_hits = n, hits
        if best is not None:
            return best
        return self.pane._namer

    def _size_view_columns(self, log):
        """Width each column from the header and a sample of rows.

        ``resizeColumnsToContents`` measures every cell in the table, which on
        a drive log is six figures' worth of text metrics and most of the
        freeze. A sample gives the same widths in practice, because the
        columns are numbers of near-constant length."""
        t, m = self.view_table, self.view_model
        fm = t.fontMetrics()
        rows = m.rowCount()
        step = max(1, rows // VIEW_WIDTH_SAMPLE)
        for c in range(m.columnCount()):
            head = m.headerData(c, QtCore.Qt.Horizontal)
            w = fm.horizontalAdvance(head) if head else 60
            for r in range(0, rows, step):
                w = max(w, fm.horizontalAdvance(m.text(r, c)))
            t.setColumnWidth(c, min(w + 24, 320))

    def _cursor_row(self, row):
        t = self.view_table
        if 0 <= row < self.view_model.rowCount():
            t.selectRow(row)
            t.scrollTo(self.view_model.index(row, 0))

    def _row_selected(self, *_a):
        rows = {i.row() for i in self.view_table.selectionModel().selectedIndexes()}
        if rows:
            self.view_chart.cursor = min(rows)
            self.view_chart.update()

    def _export_as(self):
        """Export As...: the list of formats, their options, then the file."""
        log = self._viewed
        if log is None:
            return
        from . import gui_export as _ge
        base = os.path.splitext(os.path.basename(log.path or "log"))[0]
        raw = None
        if log.layout == "native" and log.path and os.path.isfile(log.path):
            try:
                with open(log.path, "rb") as fh:
                    raw = fh.read()             # the OVT-Suite layout is then a plain copy
            except OSError:
                raw = None
        written = _ge.export_log_as(self, log, base, raw)
        if written:
            self.status.setText("Exported to %s" % written[0] if len(written) == 1 else
                                "Exported %d files, from %s" % (len(written), written[0]))


# ------------------------------------------------------- one-shot ECU tasks
class EcuTask(QtCore.QThread):
    """Connect, run one callable on the session, disconnect."""
    done = QtCore.Signal(object)
    failed = QtCore.Signal(str)
    status = QtCore.Signal(str)

    def __init__(self, port, ecu, speed, cap_high, fn, fast_init=True,
                 transport="kline", can_rate=500000, can_dest=0x01):
        super().__init__()
        self._args = (port, ecu, speed, cap_high)
        self._fn = fn
        self._fast_init = fast_init
        self._transport = transport
        self._can_rate = can_rate
        self._can_dest = can_dest
        self._can = None
        self._wire = _logtrace.Hooks()      # the logging trace (see LogWorker)

    def run(self):
        port, ecu, _speed, _cap = self._args
        with _traced(self, "%s on %s (one-off task)" % (ecu, port)):
            self._run()

    def _run(self):
        port, ecu, speed, cap = self._args
        link = None
        try:
            if self._transport == "can":
                # KWP2000 over TP 2.0, opened exactly as LogWorker opens it.
                from ..flash import j2534 as _j
                from ..flash.tp20_transport import CanKLine
                self._can = open_j2534(port)
                if isinstance(self._can, _j.BridgePassThru):
                    tp = self._can.open_tp20(dest=self._can_dest, baud=self._can_rate,
                                             params={"block_size": 0x0F},
                                             **self._wire.bridge())
                    link = CanKLine(tp=tp, dest=self._can_dest, log=self.status.emit)
                else:
                    ch = self._can.connect(_j.CAN, self._can_rate)
                    ch.pass_all()
                    ch.clear_rx()
                    link = CanKLine(self._wire.can(ch), dest=self._can_dest,
                                    log=self.status.emit)
                speed, cap = "Low", False        # no elevated K-line baud over CAN
            elif is_j2534(port):
                self._can = open_j2534(port)
                link = kline_over_j2534(self._can, ecu, self._fast_init, self.status.emit,
                                        self._wire.kline())
            else:
                link = KLine(port, baud=10400,
                             prefer_fast_init=self._fast_init and ecu not in SLOW_INIT_ECUS,
                             on_trace=self._wire.kline())
            sess = _diag.DiagSession(link, ecu, self.status.emit)
            sess.connect("Low" if ecu == "EDC15" else speed, cap)
            try:
                self.done.emit(self._fn(sess))
            finally:
                sess.close()
        except Exception as ex:
            self.failed.emit(str(ex))
        finally:
            if link is not None:
                try:
                    link.close()
                except Exception:
                    pass
            if self._can is not None:
                try:
                    self._can.close()
                except Exception:
                    pass


class EcuCodesDialog(QtWidgets.QDialog):
    """Read (and clear) fault codes from the ECU; returns the Dtc list.

    Each read ends in the fault code report (``gui_dtc_report``), which keeps
    the read in the project; ``report`` is what the asking window knows (its
    tab and fault-path lookups, ``gui_dtc_report.ReportContext``). After it,
    ``record`` is the read. The report does not block (it stays open beside
    the asking window, and its "Show in fault paths" calls the context's
    ``on_show_paths`` later), so ``show_paths`` is False once a report was
    shown; it stays True only when the report could not be shown, telling the
    caller to switch to its fault-path view itself."""

    def __init__(self, window, parent=None, report=None):
        super().__init__(parent or (window if isinstance(window, QtWidgets.QWidget) else None))
        self.setWindowTitle("Fault codes from ECU")
        self.resize(560, 220)
        self.codes: Optional[List[_diag.Dtc]] = None     # None until a read completed
        self._task = None
        self._what = "read"
        self.report_ctx = report
        self.record = None               # dtc_report.Read of the last read
        self.show_paths = True           # True only if no report could be shown
        self._before = None              # codes stored just before a clear
        self._ident = ""                 # the ECU's ident from the session
        v = QtWidgets.QVBoxLayout(self)
        # Its own scope: sharing "a" with the logger's first pane meant each
        # dialog overwrote the other's cable and transport.
        self.conn = ConnectionBar(window, scope="dtc")
        self.conn.speed_box.setCurrentIndex(0)      # a code read needs no speed raise
        v.addWidget(self.conn)
        self.status = QtWidgets.QLabel("Reads stored fault codes (KWP2000 18 02 FF 00 / KW1281 07).")
        self.status.setWordWrap(True)
        v.addWidget(self.status)
        b = QtWidgets.QHBoxLayout()
        self.read_btn = QtWidgets.QPushButton("Read codes")
        self.read_btn.clicked.connect(lambda: self._run("read"))
        b.addWidget(self.read_btn)
        self.clear_btn = QtWidgets.QPushButton("Clear codes on ECU")
        self.clear_btn.clicked.connect(lambda: self._run("clear"))
        b.addWidget(self.clear_btn)
        b.addStretch(1)
        close = QtWidgets.QPushButton("Close")
        close.clicked.connect(self.accept)
        b.addWidget(close)
        v.addLayout(b)

    def _run(self, what):
        port = self.conn.port()
        can = self.conn.is_can()
        if not port:
            QtWidgets.QMessageBox.warning(
                self, "Fault codes", "Select a CAN interface." if can else
                "Select a K-line cable or CAN interface.")
            return
        if self.conn.ecu() == "ZF6HP-UDS":
            # DiagSession speaks KWP2000/KW1281 only; the 6HP28 is UDS.
            QtWidgets.QMessageBox.warning(
                self, "Fault codes", "Reading fault codes from a 6HP28 (UDS) is not supported here.")
            return
        self.conn.save_settings()
        if what == "clear" and QtWidgets.QMessageBox.question(
                self, "Clear fault codes", "Clear all stored fault codes on the ECU?") \
                != QtWidgets.QMessageBox.StandardButton.Yes:
            return

        self._before, self._ident = None, ""

        def fn(sess):
            if what == "clear":
                # what was stored, so the report can say what came back
                try:
                    self._before = list(sess.read_dtcs())
                except Exception:
                    self._before = None
                sess.clear_dtcs()
            got = sess.read_dtcs()
            self._ident = str(getattr(sess, "identity", "") or "")
            return got
        self._what = what
        self._task = EcuTask(port, self.conn.ecu(), "Low", self.conn.cap_high(), fn,
                             fast_init=self.conn.fast_init(),
                             transport=("can" if can else "kline"),
                             can_rate=self.conn.can_rate.currentData() or 500000,
                             can_dest=self.conn.can_dest())
        self._task.status.connect(self.status.setText)
        self._task.done.connect(self._done)
        self._task.failed.connect(self._failed)
        for w in (self.read_btn, self.clear_btn):
            w.setEnabled(False)
        self._task.start()

    def done(self, r):
        # the task signals its result before it has disconnected; the dialog
        # (and with it self._task) may go away now, the thread must not
        retire_thread(self._task)
        super().done(r)

    def _done(self, codes):
        self.codes = list(codes)
        for w in (self.read_btn, self.clear_btn):
            w.setEnabled(True)
        from .. import dtc_report as _dr
        enc = getattr(self.report_ctx, "encoding", "") or ""
        self.status.setText("%d fault code(s): %s" % (
            len(codes), ", ".join(_dr.dtc_text(c, enc) for c in codes) if codes
            else "none stored"))
        # the report says what was found (an empty read too, or it looks like
        # nothing happened) before the window closes on the result
        self._report(self.codes)
        self.accept()

    def _report(self, codes):
        from .. import dtc_report as _dr
        from .. import gui_dtc_report as _gr
        ctx = self.report_ctx
        conn = self.conn
        header = dict(
            controller=conn.ecu() or "", ecu_ident=getattr(self, "_ident", "") or "",
            cable=conn.port_box.currentText() if hasattr(conn, "port_box") else "",
            transport=(conn.transport_box.currentText()
                       if getattr(conn, "transport_box", None) is not None else ""),
            file=getattr(ctx, "file", "") or "",
            set_name=ctx.set_name() if ctx is not None else "",
            encoding=getattr(ctx, "encoding", "") or "")
        before = getattr(self, "_before", None) if self._what == "clear" else None
        try:
            self.record = _dr.build_read(
                codes, paths_for=getattr(ctx, "paths_for", None),
                describe=getattr(ctx, "describe", None), before=before,
                action=self._what, **header)
            dlg = _gr.show_after_read(self, self.record, ctx)
            # non-modal: False here -- "Show in fault paths" comes later,
            # through the context's on_show_paths
            self.show_paths = bool(dlg.show_paths)
        except Exception as ex:                             # noqa: BLE001
            QtWidgets.QMessageBox.warning(self, "Fault codes",
                                          "%d fault code(s); the report failed: %s"
                                          % (len(codes), ex))

    def _failed(self, msg):
        for w in (self.read_btn, self.clear_btn):
            w.setEnabled(True)
        QtWidgets.QMessageBox.critical(self, "Fault codes", msg)
