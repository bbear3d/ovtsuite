# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The flasher's BDM jobs: what Read / Write (calibration or full) do through a BDM-100.

No Qt here. The flasher dialog (``gui_bdm``) opens a :class:`Session`, asks which
blocks, and a worker thread runs :func:`read_blocks` or :func:`plan_write` then
:func:`apply_write`; all of it can be driven against a simulated target.

Blocks, as the block picker names them, and where they live:

=========  ==========================================================
boot       external flash 0x000000-0x03FFFF
program    external flash 0x040000-0x17FFFF
cal        external flash 0x180000-0x1FFFFF
mpc        the internal flash (512 KB; the U31 only)
config     the internal flash's configuration (shadow) row, 512 bytes
eeprom     the serial EEPROM, 4 KB
=========  ==========================================================

Unlike the diagnostic-line writes, a boot write here does not erase the program
and calibration with it: every block is erased and written on its own.
"""
import time
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from .. import mpc
from . import bdm100 as B
from . import bdm100_write as W
from .bdm100 import BdmError, BdmStopped

#: the picker's blocks in the order they are listed (and written)
ORDER = ("boot", "program", "cal", "mpc", "config", "eeprom")
LABELS = {"boot": "Boot", "program": "Program", "cal": "Calibration", "mpc": "MPC",
          "config": "Config block", "eeprom": "EEPROM"}
#: the external-flash blocks and the offsets they cover
EXT_SPANS = {"boot": (0x000000, 0x040000), "program": (0x040000, 0x180000), "cal": (0x180000, 0x200000)}
CAL_KEYS = ("cal",)

#: time cost of reading a byte of each memory relative to a byte of external flash
#: (measured on a U34: 2 MB of flash 110 s, the 4 KB EEPROM 10 s; the internal flash
#: goes through the same pipe; the configuration row is a guess), for a read's bar
WEIGHT = {"ext": 1.0, "int": 1.0, "cfg": 20.0, "eeprom": 48.0}
#: seconds a write spends per work item and per byte of it, for a write's bar:
#: (fixed, per byte). Measured on a U34 and a U31 with forced full writes (the external
#: flash differs a little between the two: 8 KB blocks 1.6 / 2.0 s, 64 KB blocks 4.7 /
#: 6.9 s, so these are the middle; an internal-flash block of 64 KB 15.7 s; a 32-byte
#: EEPROM page 0.135 / 0.156 s). The configuration row, forced, takes 0.3 s.
COST = {"ext": (1.2, 70e-6), "int": (2.0, 209e-6), "cfg": (0.3, 0.0), "eeprom": (0.15, 0.0)}
#: seconds a part spends once after its writes (the EEPROM is read back to check it)
AFTER = {"ext": 0.0, "int": 0.0, "cfg": 0.0, "eeprom": 10.3}
#: the share of a write's bar that checking what differs takes
CHECK_SHARE = 8


def available(target: "B.Target") -> Dict[str, bool]:
    """Which blocks the ECU has."""
    return {"boot": True, "program": True, "cal": True, "mpc": bool(target.internal_flash),
            "config": bool(target.internal_flash), "eeprom": bool(target.eeprom)}


def spans_for(keys: Iterable[str]) -> List[Tuple[int, int]]:
    """The external-flash ranges ``keys`` cover, neighbours joined."""
    spans = sorted(EXT_SPANS[k] for k in keys if k in EXT_SPANS)
    out: List[Tuple[int, int]] = []
    for a, b in spans:
        if out and out[-1][1] == a:
            out[-1] = (out[-1][0], b)
        else:
            out.append((a, b))
    return out


# ================================================================== the session

class Session:
    """One connection to the interface and the ECU behind it: opened (which puts the
    ECU into debug mode, about five seconds), identified, held while the user picks,
    and closed (which lets the ECU run again)."""

    def __init__(self, link_factory: Optional[Callable[[], object]] = None, settle: float = 4.0):
        self._factory = link_factory or (lambda: B.UsbLink(self.trace))
        self.settle = settle
        #: ``trace(kind, data)`` for every byte over the wire (the flasher's trace file),
        #: ``note(text)`` for a status line, and what to run when the session closes
        self.trace: Optional[Callable[[str, bytes], None]] = None
        self.note: Callable[[str], None] = lambda text: None
        self.closers: List[Callable[[], None]] = []
        self.bdm: Optional[B.Bdm] = None
        self.target: Optional[B.Target] = None

    @property
    def is_open(self) -> bool:
        return self.bdm is not None

    def open(self, stage: Callable[[str], None] = None) -> "B.Target":
        """Connect, take the ECU into debug mode and say which ECU it is. Raises
        :class:`BdmError` with a message for the user when nothing answers or the
        ECU is not one this knows."""
        self._release()                                 # (the trace of this job stays open)
        if stage:
            stage("Opening the BDM-100...")
        link = self._factory()
        link.open()
        bdm = B.Bdm(link, trace=self.trace)
        try:
            if stage:
                stage("Taking the ECU into debug mode...")
            bdm.start(settle=self.settle)
            try:
                target = bdm.detect()
            except BdmError as ex:
                raise BdmError("%s (Is the ECU powered, and the BDM cable on its connector?)" % ex)
            bdm.disable_watchdog()
            if bdm.target_flash_id(target) != target.id_code:
                raise BdmError("The external flash did not answer as a %s's does; nothing was changed." % target.name)
        except BaseException:
            bdm.close()
            raise
        self.bdm, self.target = bdm, target
        if stage:
            stage("Connected to an %s." % target.name)
        return target

    def check(self, stage: Callable[[str], None] = None) -> "B.Target":
        """Make sure the session still answers (the user may have left the picker open
        for a long time); open it again when it does not."""
        if self.bdm is not None:
            try:
                _version, part = self.bdm.identify()
                if part == self.target.part:
                    return self.target
            except BdmError:
                pass
            if stage:
                stage("The connection was lost; connecting again...")
        return self.open(stage)

    def _release(self):
        bdm, self.bdm, self.target = self.bdm, None, None
        if bdm is not None:
            bdm.close()

    def close(self):
        """Let the ECU go (it starts running) and give the interface back."""
        self._release()
        closers, self.closers = self.closers, []
        for fn in closers:
            try:
                fn()
            except Exception:                           # noqa: BLE001 - never fail a job over a trace
                pass


# ====================================================================== reading

def _stop_check(stop):
    if stop is not None and stop():
        raise BdmStopped("stopped")


def read_blocks(bdm, target: "B.Target", keys: Iterable[str], progress: Callable[[int], None] = None,
                stop: Callable[[], bool] = None, stage: Callable[[str], None] = None) -> Dict[str, object]:
    """Read ``keys`` from the ECU. Returns ``external`` (the 2 MB image, 0xFF outside what
    was read), ``internal`` (the 0x81000 internal image: flash and configuration row),
    ``eeprom``, and ``read`` (the keys that were read)."""
    keys = [k for k in ORDER if k in set(keys) and available(target)[k]]
    spans = spans_for(keys)
    parts = []                                          # (name, weight*bytes)
    parts += [("ext", sum(b - a for a, b in spans) * WEIGHT["ext"])]
    parts += [("int", 0x80000 * WEIGHT["int"])] if "mpc" in keys else []
    parts += [("cfg", 0x200 * WEIGHT["cfg"])] if "config" in keys else []
    parts += [("eeprom", 4096 * WEIGHT["eeprom"])] if "eeprom" in keys else []
    total = sum(w for _n, w in parts) or 1.0
    state = {"done": 0.0}

    def report(extra: float = 0.0):
        if progress:
            progress(min(99, int(100 * (state["done"] + extra) / total)))

    # what was actually read: the images below are padded out to the whole memory
    out: Dict[str, object] = {"read": keys, "moved": (
        sum(b - a for a, b in spans) + (0x80000 if "mpc" in keys else 0)
        + (0x200 if "config" in keys else 0) + (W.EE_SIZE if "eeprom" in keys else 0))}
    if spans:
        image = bytearray(bytes([0xFF]) * W.EXT_SIZE)
        for a, b in spans:
            for off in range(a, b, 0x10000):
                _stop_check(stop)
                if stage:
                    stage("Reading external flash 0x%06X..." % off)
                size = min(0x10000, b - off)
                image[off:off + size] = bdm.read_flash(target.ext_base + off, size, target.ext_base)
                state["done"] += size * WEIGHT["ext"]
                report()
        out["external"] = bytes(image)
    flash = None
    if "mpc" in keys:
        bdm.enable_internal_flash()
        buf = bytearray()
        for off in range(0, 0x80000, 0x10000):
            _stop_check(stop)
            if stage:
                stage("Reading internal flash 0x%05X..." % off)
            buf += W._read_internal(bdm, off, 0x10000)
            state["done"] += 0x10000 * WEIGHT["int"]
            report()
        flash = bytes(buf)
    cfg = None
    if "config" in keys:
        _stop_check(stop)
        if stage:
            stage("Reading the configuration row...")
        cfg = W.read_config(bdm)
        state["done"] += 0x200 * WEIGHT["cfg"]
        report()
    if flash is not None or cfg is not None:
        out["internal"] = mpc.join(flash if flash is not None else bytes([0xFF]) * mpc.FLASH_SIZE,
                                   cfg if cfg is not None else b"")
        out["config"] = cfg
        out["has_flash"] = flash is not None
    if "eeprom" in keys:
        _stop_check(stop)
        if stage:
            stage("Reading the EEPROM...")
        out["eeprom"] = bdm.read_eeprom(W.EE_SIZE)
        state["done"] += 4096 * WEIGHT["eeprom"]
        report()
    return out


# ====================================================================== writing

def _keep_head(bdm, flash: bytes, events) -> bytes:
    """The internal flash's first 16 KB is not on the diagnostic line's menu (the ECU
    refuses it), so an image from there carries it erased. Written as it is, that
    would erase the ECU's start-up code: when the source's head is blank and the
    ECU's is not, the ECU's own is kept."""
    head = 0x4000
    blank = bytes([0xFF]) * head
    if flash[:head] != blank:
        return flash
    bdm.enable_internal_flash()
    cur = W._read_internal(bdm, 0, head)
    if cur == blank:
        return flash
    W._emit(events, "head_kept")
    return cur + flash[head:]


def plan_write(bdm, target: "B.Target", keys: Iterable[str], src: Dict[str, Optional[bytes]],
               events=None, stop=None, force: bool = False) -> Dict[str, object]:
    """Find what differs between the ECU and the sources, for ``keys``. ``src`` holds
    ``external`` (2 MB), ``internal`` (the 0x80000 flash), ``config`` (512 bytes) and
    ``eeprom`` (4 KB), whichever the keys need. Nothing is changed."""
    keys = [k for k in ORDER if k in set(keys)]
    have = available(target)
    for k in keys:
        if not have[k]:
            raise BdmError("An %s has no %s." % (target.name, LABELS[k].lower()))
    plans: Dict[str, object] = {"keys": keys}
    spans = spans_for(keys)
    if spans:
        plans["ext"] = W.ext_plan(bdm, src["external"], target.ext_base, events, 0, force, spans, stop)
    cfg = W.config_image(src["config"]) if "config" in keys else None
    if "mpc" in keys:
        flash = _keep_head(bdm, bytes(src["internal"]), events)
        plans["int_image"] = flash
        plans["int"] = W.internal_plan(bdm, flash, events, force, cfg, stop)
    elif "config" in keys:
        needed = force or W.config_differs(bdm, cfg)
        W._emit(events, "plan", part="cfg", work=[(0, W.CONFIG_SIZE)] if needed else [])
        plans["cfg"] = {"needed": needed, "config": cfg}
    if "eeprom" in keys:
        plans["eeprom"] = W.eeprom_plan(bdm, src["eeprom"], force, events, stop)
    return plans


def apply_write(bdm, target: "B.Target", plans: Dict[str, object], src: Dict[str, Optional[bytes]],
                events=None, stop=None, force: bool = False) -> Dict[str, object]:
    """Carry out :func:`plan_write`'s plan, block by block, each checked afterwards.
    Returns what was rewritten, per memory."""
    res: Dict[str, object] = {}
    if "ext" in plans:
        res["external"] = W.ext_apply(bdm, src["external"], plans["ext"], target.ext_base, events,
                                      cmds=W.cmds_for(target), force=force, stop=stop)
    if "int" in plans:
        res["internal"] = W.internal_apply(bdm, plans["int_image"], plans["int"], events, force=force, stop=stop)
    elif "cfg" in plans:
        if plans["cfg"]["needed"]:
            _stop_check(stop)
            W._emit(events, "write", part="cfg", count=1)
            res["config"] = W.config_write(bdm, plans["cfg"]["config"], events, force=force)
            W._emit(events, "done", part="cfg", offset=0, size=W.CONFIG_SIZE)
        else:
            res["config"] = {"changed": False}
    if "eeprom" in plans:
        res["eeprom"] = W.eeprom_apply(bdm, src["eeprom"], plans["eeprom"], events, stop=stop)
    return res


class Tracker:
    """Events from the writers -> a percentage. Checking what differs takes the first
    :data:`CHECK_SHARE` per cent, the writing the rest, shared by the seconds each block
    will take (:data:`COST`). ``parts`` is how many memories will report a plan."""

    def __init__(self, parts: int, progress: Callable[[int], None]):
        self.parts, self.progress = max(parts, 1), progress
        self.planned = 0
        self.total = 0.0
        self.done = 0.0
        self.last = -1

    def __call__(self, kind: str, **info):
        if kind == "test":
            frac = (self.planned + (info["index"] + 1) / max(info["count"], 1)) / self.parts
            self._emit(CHECK_SHARE * frac)
        elif kind == "plan":
            self.planned += 1
            fixed, rate = COST[info["part"]]
            work = info["work"]
            self.total += sum(fixed + size * rate for _off, size in work) \
                + (AFTER[info["part"]] if work else 0.0)
            self._emit(CHECK_SHARE * self.planned / self.parts)
        elif kind == "done":
            fixed, rate = COST[info["part"]]
            self.done += fixed + info["size"] * rate
            share = self.done / self.total if self.total else 1.0
            self._emit(CHECK_SHARE + (100 - CHECK_SHARE) * share)

    def _emit(self, pct: float):
        pct = min(99, int(pct))
        if pct != self.last:
            self.last = pct
            self.progress(pct)


def describe(res: Dict[str, object]) -> str:
    """A line about what a write changed."""
    parts = []
    if "external" in res:
        parts.append("external flash: %d block(s)" % len(res["external"]["changed"]))
    if "internal" in res:
        parts.append("internal flash: %d block(s)%s" % (len(res["internal"]["changed"]),
                                                       ", config row" if res["internal"]["config"] else ""))
    if "config" in res and res["config"].get("changed"):
        parts.append("config row")
    if "eeprom" in res:
        parts.append("EEPROM: %d page(s)" % len(res["eeprom"]["changed"]))
    return "; ".join(parts) or "nothing needed changing"
