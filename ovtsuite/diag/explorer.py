# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The module explorer: read-only probing of a connected KWP2000 module, so that
what a module with no definitions answers can be seen and kept.

**Read services only.** A bare request to ``10`` (session), ``11`` (reset),
``14`` (clear faults), ``27`` (security access), ``2E`` / ``3B`` (write data),
``30`` (input/output control), ``31`` (routine) or ``3D`` (write memory) can reset the
module, clear its faults, switch an output, start a routine or write -- so
nothing here sends one. The explorer's only door to the wire is
:func:`read_probe`, which refuses every service that is not on
:data:`READ_SERVICES` and checks the request's shape, whatever the caller asks.

What it can ask (each a sweep that stops at the user's stop request, or after a
run of silence):

* ``1A <option>`` -- readEcuIdentification options 0x80-0x9F;
* ``21 <id>`` -- readDataByLocalIdentifier 0x00-0xFF (measuring groups, or
  whatever the module serves there);
* ``22 <did>`` -- readDataByIdentifier for the identifiers VAG modules serve;
* the fault requests (``18`` with the statusOfDTC forms, ``13``);
* service support: one benign read of each whitelisted service.

Qt-free; driven from the module's own session thread.
"""
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from ..flash import kwp as _kwp

#: the services the explorer may send, with the request body length each takes
#: (a read request has a fixed shape; anything else is refused)
READ_SERVICES: Dict[int, Tuple[str, Tuple[int, ...]]] = {
    0x1A: ("readEcuIdentification", (1,)),
    0x21: ("readDataByLocalIdentifier", (1,)),
    0x22: ("readDataByIdentifier", (2,)),
    0x18: ("readDiagnosticTroubleCodesByStatus", (3,)),
    0x13: ("readDiagnosticTroubleCodes", (2,)),
    0x17: ("readStatusOfDiagnosticTroubleCodes", (2,)),
    0x3E: ("testerPresent", (0,)),
}
#: what must never be sent without a body the user wrote (named so a reader of the
#: code sees what the whitelist is protecting; the whitelist is what enforces it)
NEVER_SENT = (0x10, 0x11, 0x14, 0x27, 0x2E, 0x30, 0x31, 0x3B, 0x3D)

IDENT_OPTIONS = tuple(range(0x80, 0xA0))
#: data identifiers worth asking: the identification set the C6 modules serve, the VIN and
#: a few neighbours
DID_LIST = (0xF187, 0xF189, 0xF190, 0xF191, 0xF197, 0xF18C, 0xF1A3, 0xF1A5, 0x0600, 0x0601, 0x04A1)
#: NRCs that say "nothing there" rather than "something there I may not read"
ABSENT_NRC = (0x11, 0x12, 0x31)
#: a sweep gives up after this many silent requests in a row
MAX_SILENT = 3


class NotReadOnly(Exception):
    """A request the explorer refuses to send."""


def check_read_only(service: int, body: bytes = b"") -> None:
    """Raise :class:`NotReadOnly` unless ``service`` is a read service and the
    body has the shape of its read request."""
    spec = READ_SERVICES.get(int(service))
    if spec is None:
        raise NotReadOnly("service 0x%02X is not a read service: the explorer does not send it" % service)
    if len(body) not in spec[1]:
        raise NotReadOnly("%s takes a %s-byte request, not %d" % (spec[0], "/".join(map(str, spec[1])), len(body)))


def read_probe(kwp, service: int, body: bytes = b"", timeout: float = 0.6):
    """:meth:`Kwp2000.probe` for a whitelisted read request, and nothing else."""
    check_read_only(service, bytes(body))
    return kwp.probe(service, bytes(body), timeout=timeout)


@dataclass
class Row:
    kind: str                       # "ident" | "local_id" | "did" | "dtc" | "service" | "note"
    key: int = 0
    label: str = ""
    outcome: str = ""               # positive | negative | none | unexpected
    nrc: Optional[int] = None
    data: bytes = b""
    text: str = ""

    @property
    def detail(self) -> str:
        if self.outcome == "positive":
            return self.data.hex(" ").upper() if self.data else "answered"
        if self.outcome == "negative":
            return "refused, NRC 0x%02X" % (self.nrc or 0)
        return {"none": "no answer", "unexpected": "unexpected answer"}.get(self.outcome, "")


def _printable(data: bytes) -> str:
    s = "".join(chr(c) if 0x20 <= c < 0x7F else " " for c in data)
    return " ".join(s.split())


class Explorer:
    """Runs the sweeps on one module's open KWP2000 dialog. ``on_row(row)`` is
    called as each interesting answer arrives; ``is_stop()`` ends a sweep."""

    def __init__(self, kwp, log: Optional[Callable[[str], None]] = None,
                 is_stop: Optional[Callable[[], bool]] = None, on_row: Optional[Callable[[Row], None]] = None,
                 timeout: float = 0.6):
        self.kwp = kwp
        self._log = log or (lambda s: None)
        self._stop = is_stop or (lambda: False)
        self._on_row = on_row or (lambda r: None)
        self.timeout = timeout
        self.rows: List[Row] = []
        self.asked = 0
        self.stopped = False

    # ----------------------------------------------------------- plumbing
    def _emit(self, row: Row) -> Row:
        self.rows.append(row)
        self._on_row(row)
        return row

    def _ask(self, service: int, body: bytes):
        self.asked += 1
        return read_probe(self.kwp, service, body, self.timeout)

    def _sweep(self, kind: str, items: Iterable[int], service: int, make_body, label, text_of=None,
               max_silent: int = MAX_SILENT) -> List[int]:
        """Ask ``service`` for each item; keep the ones that answer (or refuse for a
        reason other than 'nothing there'). Returns the items that answered."""
        hits: List[int] = []
        silent = 0
        for item in items:
            if self._stop():
                self.stopped = True
                self._emit(Row("note", 0, "stopped", text="the sweep was stopped"))
                break
            r = self._ask(service, make_body(item))
            if r.outcome == "none":
                silent += 1
                if silent >= max_silent:
                    self._emit(Row("note", 0, "silence", text="%d requests in a row went unanswered: the sweep "
                                                              "stops here (the module may have ended its session)" % silent))
                    break
                continue
            silent = 0
            if r.outcome == "negative" and r.nrc in ABSENT_NRC:
                continue
            if r.outcome == "unexpected":
                continue
            data = r.data
            hits.append(item)
            self._emit(Row(kind, item, label(item), r.outcome, r.nrc, data,
                           text_of(data) if (text_of and data) else ""))
        return hits

    # ------------------------------------------------------------- sweeps
    def ident_options(self, options: Iterable[int] = IDENT_OPTIONS) -> List[int]:
        """``1A <option>``: which readEcuIdentification options the module serves."""
        return self._sweep("ident", options, 0x1A, lambda o: bytes([o]), lambda o: "1A %02X" % o,
                           lambda d: _printable(d[1:]))

    def local_ids(self, lo: int = 0x00, hi: int = 0xFF) -> List[int]:
        """``21 <id>``: the local identifiers (measuring groups) the module serves."""
        return self._sweep("local_id", range(lo, hi + 1), 0x21, lambda i: bytes([i]), lambda i: "21 %02X" % i)

    def data_ids(self, dids: Iterable[int] = DID_LIST) -> List[int]:
        """``22 <did>``: data identifiers."""
        return self._sweep("did", dids, 0x22, lambda d: bytes([(d >> 8) & 0xFF, d & 0xFF]),
                           lambda d: "22 %04X" % d, lambda d: _printable(d[2:]), max_silent=MAX_SILENT + 2)

    def fault_forms(self) -> List[str]:
        """The fault requests the module takes: ``18`` with each statusOfDTC form,
        and ``13``."""
        got: List[str] = []
        for label, service, body in (("18 02 FF 00", 0x18, b"\x02\xFF\x00"), ("18 00 FF 00", 0x18, b"\x00\xFF\x00"),
                                     ("13 FF 00", 0x13, b"\xFF\x00"), ("17 FF 00", 0x17, b"\xFF\x00")):
            if self._stop():
                self.stopped = True
                break
            r = self._ask(service, body)
            if r.outcome == "positive" or (r.outcome == "negative" and r.nrc not in ABSENT_NRC):
                got.append(label)
            self._emit(Row("dtc", service, label, r.outcome, r.nrc, r.data))
        return got

    def services(self) -> Dict[int, str]:
        """One benign read of each whitelisted service: ``{service: outcome}``; a service
        counts as supported when it answers or refuses for another reason than
        'not supported'."""
        probes = ((0x1A, b"\x9B"), (0x21, b"\x01"), (0x22, b"\xF1\x87"), (0x18, b"\x02\xFF\x00"),
                  (0x13, b"\xFF\x00"), (0x17, b"\xFF\x00"), (0x3E, b""))
        out: Dict[int, str] = {}
        for service, body in probes:
            if self._stop():
                self.stopped = True
                break
            r = self._ask(service, body)
            out[service] = r.outcome if r.outcome != "negative" else ("refused" if r.supported else "not supported")
            self._emit(Row("service", service, "%02X %s" % (service, READ_SERVICES[service][0]),
                           r.outcome, r.nrc, r.data,
                           "supported" if r.supported else ("silent" if r.outcome == "none" else "not supported")))
        return out

    def run_all(self) -> Dict[str, Any]:
        """Every sweep; the result is what :func:`caps_of` keeps."""
        self.services()
        self.ident_options()
        self.data_ids()
        self.fault_forms()
        self.local_ids()
        return caps_of(self.rows)


def caps_of(rows: Iterable[Row]) -> Dict[str, Any]:
    """The compact record of what answered, for the module's learned profile
    (``kwp_profile.caps``): lists of the options / identifiers / forms that did."""
    caps: Dict[str, Any] = {}
    for kind, key in (("ident", "ident_options"), ("local_id", "local_ids"), ("did", "dids")):
        ids = sorted({r.key for r in rows if r.kind == kind and r.outcome == "positive"})
        if ids:
            caps[key] = ids
    forms = [r.label for r in rows if r.kind == "dtc" and (r.outcome == "positive" or
                                                            (r.outcome == "negative" and r.nrc not in ABSENT_NRC))]
    if forms:
        caps["dtc_forms"] = forms
    sup = sorted({r.key for r in rows if r.kind == "service" and r.text == "supported"})
    if sup:
        caps["services"] = sup
    return caps


__all__ = ["READ_SERVICES", "NEVER_SENT", "NotReadOnly", "check_read_only", "read_probe", "Row", "Explorer",
           "caps_of", "IDENT_OPTIONS", "DID_LIST"]
