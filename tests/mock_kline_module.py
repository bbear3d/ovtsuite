# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""A data-driven simulated K-line KWP2000 module with a fake clock.

A module is a dict (a *personality*), not a class: the 5-baud address it wakes
at, the parity and baud it accepts, the keyword it reports, which header forms
it answers (an address, or no address bytes), how fast, what it does with the
services OVT Diag uses, and a few quirks (a slow first reply, a late duplicate
frame, a session that ends after P3max). The tester end, :class:`SimLink`,
presents the K-line facade the session layer drives (``wake_up`` / ``read_byte``
/ ``write_bytes`` / ``clear_rx`` / ``set_baud``) and runs the module *in the
same thread*: every byte written is parsed at once and the reply is queued with
a ready time. Time is a :class:`FakeClock` -- a read that finds nothing ready
advances it by the read timeout and raises, ``sleep`` advances it -- so a
header search that costs seconds of a real wire is asserted without waiting.

Each personality carries an ``evidence`` tag: ``verified`` (a source in
``docs/KW2K_MULTIMODULE_PLAN.md`` states it), ``bench`` (a bench capture in
this repository) or ``synthetic`` (invented to exercise the algorithm; says
nothing about a real VAG module).

The functional-initialisation experiment (a ``C1`` StartCommunication to a
functional address answered from the module's physical address) lives only
here (:meth:`SimLink.functional_init`); no application code does it.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from ovtsuite.flash.transport import KLineError, KLineTimeout  # noqa: E402

TESTER = 0xF1

IDENT = bytes.fromhex(
    "5A 9B 30 33 48 39 30 36 30 33 32 45 44 20 37 38 37 34 03 00 04 97 00 00 0E 2C "
    "7A B6 54 2D 47 50 20 4C 45 56 32 20 20 20 20 20 20 20 47 20 20 20")


# ------------------------------------------------------------------ fake time
class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def sleep(self, s):
        self.now += max(0.0, float(s))

    def monotonic(self):
        return self.now


class FakeTime:
    """A stand-in for the ``time`` module inside ovtsuite.flash.kwp and
    ovtsuite.diag.session (patched with ``monkeypatch.setattr(module, "time",
    FakeTime(clock))``)."""

    def __init__(self, clock):
        self._c = clock

    def sleep(self, s):
        self._c.sleep(s)

    def monotonic(self):
        return self._c.now

    perf_counter = monotonic

    def time(self):
        return self._c.now


# ----------------------------------------------------------------- personalities
def _odd(b):
    """``b`` with an odd-parity bit 7 (7-bit values only)."""
    ones = bin(b & 0x7F).count("1")
    return (b & 0x7F) | (0x80 if ones % 2 == 0 else 0)


def key_bytes(keyword):
    """The two raw key bytes (parity included) of a keyword."""
    return bytes([_odd(keyword & 0x7F), _odd((keyword >> 7) & 0x7F)])


DEFAULTS = dict(
    name="module",
    evidence="synthetic",
    wake=0x01,                  # the 5-baud address it wakes at
    parity="odd",               # "odd" | "even" | "both"
    baud=10400,
    keyword=2031,               # what its key bytes report (1281 = KW1281, no KWP2000)
    accept=[0x10],              # header forms it answers: addresses, and/or None (no address bytes)
    reply_src=None,             # the source byte of its replies (default: the address asked)
    addressless_reply=None,     # None: answer an address-less request address-less; an int: answer with an addressed frame from it
    p2=0.02,                    # seconds from the end of a request to the first reply byte
    p3max=5.0,                  # it ends its session after this much silence
    sessions=(0x89,),
    needs_session=False,        # 21 / 18 are refused until a session is open
    ident={0x9B: IDENT},
    dtc_forms=(0x02, 0x00),     # statusOfDTC bytes 18 accepts; () = no 18 at all (NRC 0x11)
    dtc13=True,                 # answers 13 (readDiagnosticTroubleCodes)
    local_ids=None,             # 21 identifiers it serves (None: all)
    dids=None,                  # 22 identifiers -> bytes (None: no 22)
    clear_forms=(b"\xFF\x00",),   # 14 groups it accepts
    fast_init=True,             # answers a fast init at its header address
    slow_init=True,             # answers the 5-baud init
    quirks=(),                  # "pending_ident", "late_duplicate", "slow_first_reply"
    functional_init=False,      # answers a functional StartCommunication (simulator experiment)
    wake_cost=2.4,              # seconds a 5-baud init takes on a real wire
)


def personality(**kw):
    p = dict(DEFAULTS)
    p.update(kw)
    p["accept"] = list(p["accept"])
    return p


def _p(**kw):
    return personality(**kw)


# the module personalities; each one says where its facts come from
PERSONALITIES = {
    # woken at 0x01, KW 2031, framed at 0x10 (kw1281test Kwp2000Addressing; this suite's captures)
    "edc16": _p(name="edc16", evidence="verified", wake=0x01, keyword=2031, accept=[0x10]),
    # EDC15 in its KWP2000 mode: KW 2027, framed at its own 5-baud address (kw1281test)
    "edc15_kwp": _p(name="edc15_kwp", evidence="verified", wake=0x01, keyword=2027, accept=[0x01]),
    # MK60 ABS: woken at 0x03, KW 2027, silent at 0x03, answers 0x28 (kw1281test PR 225 / issue 232)
    "mk60_abs": _p(name="mk60_abs", evidence="verified", wake=0x03, keyword=2027, accept=[0x28],
                   needs_session=True),
    # Bosch RB4/RB8 cluster: even-parity wake at 0x17, framed at 0x17 (kw1281test BoschRBxCluster)
    "bosch_rb_cluster": _p(name="bosch_rb_cluster", evidence="verified", wake=0x17, parity="even",
                           keyword=2027, accept=[0x17], ident={0x94: b"4B0920900J  KOMBI+WEGFAHRS. RB4"}),
    # Aisin 09D: answers a header with no address bytes, replying from 0x1A; 0x1A addressed works too;
    # 0x02, 0x10 and 0x20 do not (bench capture noted in flash/aisin09d.py). Its keyword was not
    # recorded; 2027 here is the K-line simulator's value, so the keyword filter has to be tolerant.
    "aisin09d": _p(name="aisin09d", evidence="bench", wake=0x02, keyword=2027, accept=[None, 0x1A],
                   addressless_reply=0x1A, sessions=(0x86,)),    # the TCU document's session byte
    # --- synthetic
    "address_less_only": _p(name="address_less_only", wake=0x07, keyword=2023, accept=[None]),
    "late_duplicate": _p(name="late_duplicate", evidence="verified", wake=0x03, keyword=2027,
                         accept=[0x28], quirks=("late_duplicate",)),   # kw1281test PR 226: a second frame / late answer
    "pending_ident": _p(name="pending_ident", wake=0x08, keyword=2031, accept=[0x98],
                        quirks=("pending_ident",)),
    "session_81": _p(name="session_81", wake=0x15, keyword=2027, accept=[0x15], sessions=(0x81,)),
    "extended_timing": _p(name="extended_timing", wake=0x35, keyword=2011, accept=[0xA5], p2=0.2),
}


def class_member(address, wake=0x5C, keyword=2031, **kw):
    """A synthetic module that is asked at ``address`` and nowhere else."""
    return personality(name="member_%02X" % address, wake=wake, keyword=keyword, accept=[address], **kw)


# ----------------------------------------------------------------------- module
class SimModule:
    def __init__(self, p, clock):
        self.p = p
        self.clock = clock
        self.buf = bytearray()
        self.awake = False
        self.last_activity = 0.0
        self.in_session = False
        self.seen = []                   # every frame it parsed: (accepted, dest, src, service, data)
        self.seen_at = []                # the fake time each frame was complete
        self.woke_at = None
        self._pending_done = False

    # ---- called by the link
    def wake(self):
        self.awake = True
        self.in_session = False
        self.woke_at = self.clock.now
        self.last_activity = self.clock.now
        self._pending_done = False
        self.buf.clear()

    def accepted_addresses(self):
        return [a for a in self.p["accept"] if a is not None]

    def on_byte(self, b, link):
        self.buf.append(b)
        frame = self._complete()
        if frame is None:
            return
        self.buf.clear()
        fmt, dest, src, service, data = frame
        p = self.p
        ok = False
        if self.awake and self.clock.now - self.last_activity > p["p3max"]:
            self.awake = False
        if self.awake:
            if dest is None:
                ok = None in p["accept"]
            else:
                ok = dest in self.accepted_addresses()
        self.seen.append((ok, dest, src, service, data))
        self.seen_at.append(self.clock.now)
        if not ok:
            return                        # a form it does not answer: silence
        self.last_activity = self.clock.now
        for ready, payload in self._respond(service, data, link):
            self._queue(link, dest, src, payload, ready)

    # ---- framing
    def _complete(self):
        b = self.buf
        fmt = b[0]
        addressed = bool(fmt & 0x80)
        n = fmt & 0x3F
        head = 1 + (2 if addressed else 0)
        if n == 0:
            if len(b) < head + 1:
                return None
            n = b[head]
            head += 1
        total = head + n + 1
        if len(b) < total:
            return None
        if len(b) > total:                # garbage after a frame: resync on the first byte
            del b[total:]
        if sum(b[:-1]) & 0xFF != b[-1]:
            b.clear()
            return None
        dest = b[1] if addressed else None
        src = b[2] if addressed else None
        service = b[head]
        data = bytes(b[head + 1:total - 1])
        return fmt, dest, src, service, data

    def _queue(self, link, dest, src, payload, ready):
        p = self.p
        n = len(payload)
        if dest is None:
            if p["addressless_reply"] is None:
                head = bytes([n]) if n < 64 else bytes([0, n])
            else:
                head = bytes([0x80 | n, TESTER, p["addressless_reply"]])
        else:
            rs = p["reply_src"] if p["reply_src"] is not None else dest
            head = bytes([0x80 | n, TESTER, rs])
        frame = head + payload
        frame += bytes([sum(frame) & 0xFF])
        link._put(frame, ready)
        if "late_duplicate" in p["quirks"]:
            link._put(frame, ready + 0.03)

    # ---- service behaviour
    def _nrc(self, service, code):
        return bytes([0x7F, service, code])

    def _respond(self, service, data, link):
        """Yield ``(ready_time, payload)``."""
        p = self.p
        now = self.clock.now
        ready = now + p["p2"]
        if "slow_first_reply" in p["quirks"] and not getattr(self, "_slow_done", False):
            self._slow_done = True
            ready = now + 0.5
        if service == 0x3E:
            yield ready, b"\x7E"
        elif service == 0x10:
            sub = data[0] if data else 0
            if sub in p["sessions"]:
                self.in_session = True
                yield ready, bytes([0x50, sub])
            else:
                yield ready, self._nrc(service, 0x12)
        elif service == 0x1A:
            opt = data[0] if data else 0
            if "pending_ident" in p["quirks"] and not self._pending_done:
                self._pending_done = True
                yield ready, self._nrc(service, 0x78)
                ready += 0.1
            rec = p["ident"].get(opt)
            if rec is None:
                yield ready, self._nrc(service, 0x12)
            else:
                yield ready, bytes([0x5A]) + rec[1:] if rec[:1] == b"\x5A" else bytes([0x5A, opt]) + rec
        elif service == 0x18:
            if not p["dtc_forms"]:
                yield ready, self._nrc(service, 0x11)
            elif p["needs_session"] and not self.in_session:
                yield ready, self._nrc(service, 0x22)
            elif data and data[0] in p["dtc_forms"]:
                yield ready, bytes([0x58, 0x00])
            else:
                yield ready, self._nrc(service, 0x12)
        elif service == 0x13:
            yield ready, (bytes([0x53, 0x00]) if p["dtc13"] else self._nrc(service, 0x11))
        elif service == 0x14:
            if bytes(data) in p["clear_forms"]:
                yield ready, bytes([0x54]) + data[:2]
            else:
                yield ready, self._nrc(service, 0x12)
        elif service == 0x21:
            if p["needs_session"] and not self.in_session:
                yield ready, self._nrc(service, 0x22)
            elif p["local_ids"] is not None and (data[0] if data else -1) not in p["local_ids"]:
                yield ready, self._nrc(service, 0x31)
            else:
                yield ready, bytes([0x61]) + data[:1] + bytes([0x25, 0, 0] * 8)
        elif service == 0x22:
            did = int.from_bytes(data[:2], "big")
            if p["dids"] is None:
                yield ready, self._nrc(service, 0x11)
            elif did in p["dids"]:
                yield ready, bytes([0x62]) + data[:2] + p["dids"][did]
            else:
                yield ready, self._nrc(service, 0x31)
        elif service in (0x2E, 0x3B, 0x11, 0x27, 0x30, 0x31, 0x3D):
            self.forbidden_seen = getattr(self, "forbidden_seen", []) + [service]    # a test asserts none arrive
            yield ready, self._nrc(service, 0x33)
        elif service == 0x82:
            self.awake = False
            yield ready, b"\xC2"
        else:
            yield ready, self._nrc(service, 0x11)


# --------------------------------------------------------------------- tester end
class SimLink:
    """The tester end of the wire, in the shape of ovtsuite.flash.transport.KLine."""

    is_kline = True
    prefer_fast_init = False

    def __init__(self, module, clock, baud=10400):
        self.module = module
        self.clock = clock
        self.baud = baud
        self._timeout = 8.0
        self.rx = []                       # [(ready_time, byte)], ascending
        self.wakes = []                    # (address, even_parity, baud) of every wake_up
        self.fast_inits = []               # the target of every answered fast init
        self.last_keybytes = None
        self.last_start_reply = None
        self.last_sync = -1
        self.fast_target = 0x10
        self.closed = False

    # -- timing / buffers
    @property
    def read_timeout(self):
        return self._timeout

    @read_timeout.setter
    def read_timeout(self, s):
        self._timeout = float(s)

    def set_baud(self, baud):
        self.baud = baud

    def clear_rx(self):
        # what has already arrived goes; a byte still on its way (a late reply)
        # arrives afterwards, as on a real wire
        self.rx = [t for t in self.rx if t[0] > self.clock.now]

    def _put(self, frame, ready):
        for i, b in enumerate(frame):
            self.rx.append((ready + i * 0.0005, b))
        self.rx.sort(key=lambda t: t[0])

    # -- byte I/O
    def read_byte(self):
        deadline = self.clock.now + self._timeout
        if self.rx and self.rx[0][0] <= deadline:
            ready, b = self.rx.pop(0)
            self.clock.now = max(self.clock.now, ready)
            return b
        self.clock.now = deadline
        raise KLineTimeout("simulated K-line read timed out")

    def read(self, n):
        return bytes(self.read_byte() for _ in range(n))

    def write_byte(self, b):
        self.clock.now += 0.001
        self.module.on_byte(b & 0xFF, self)

    def write_bytes(self, data):
        for b in bytes(data):
            self.write_byte(b)

    def close(self):
        self.closed = True

    # -- the init (what the real links do on the wire)
    def wake_up(self, address=0x01, even_parity=False, tries=3):
        p = self.module.p
        self.wakes.append((address, bool(even_parity), self.baud))
        self.last_keybytes = None
        self.last_start_reply = None
        if address != p["wake"] or not p["slow_init"]:
            self.clock.now += 0.3 + 2.0 + self.read_timeout_for_init()
            raise KLineTimeout("no sync byte (nothing answers the 5-baud address 0x%02X)" % address)
        want = p["parity"]
        if (want == "odd" and even_parity) or (want == "even" and not even_parity):
            self.clock.now += 0.3 + 2.0 + self.read_timeout_for_init()
            raise KLineTimeout("no sync byte (the address byte's parity is wrong)")
        if self.baud != p["baud"]:
            self.clock.now += p["wake_cost"]
            raise KLineError("Unexpected sync byte at %d baud" % self.baud)
        self.clock.now += p["wake_cost"]
        self.module.wake()
        self.last_sync = 0x55
        self.last_keybytes = key_bytes(p["keyword"])
        self.rx.clear()
        return p["keyword"]

    @staticmethod
    def read_timeout_for_init():
        return 2.0

    # -- simulator-only experiments
    def fast_init(self, target):
        """A fast init to ``target`` (what a link's ``_fast_init`` does): the module answers
        only at its own header address; sets last_keybytes / last_start_reply like the real
        links. Returns the keyword, or raises."""
        p = self.module.p
        addrs = self.module.accepted_addresses()
        self.clock.now += 0.4
        if target not in addrs or not p["fast_init"]:
            raise KLineError("fast init: no StartCommunication response (silent)")
        self.module.wake()
        self.fast_inits.append(target)
        src = p["reply_src"] if p["reply_src"] is not None else target
        self.last_keybytes = key_bytes(p["keyword"])
        self.last_start_reply = (0x83, TESTER, src)
        return p["keyword"]

    def functional_init(self, functional_target=0xFE):
        """The functional-initialisation experiment (simulator only): a ``C1``
        StartCommunication to a functional address; a module that supports it
        answers from its physical address. Returns the reply header or None."""
        p = self.module.p
        self.clock.now += 0.4
        if not p["functional_init"]:
            return None
        addrs = self.module.accepted_addresses()
        if not addrs:
            return None
        self.module.wake()
        return (0x83, TESTER, p["reply_src"] if p["reply_src"] is not None else addrs[0])


def make_link(p, clock=None):
    clock = clock or FakeClock()
    mod = SimModule(p, clock)
    return SimLink(mod, clock), mod, clock
