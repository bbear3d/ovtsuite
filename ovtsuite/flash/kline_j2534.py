# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""K-line (ISO 14230 / KWP2000) over a J2534 device.

A J2534 device (e.g. Scanmatik) performs the K-line init in hardware, then runs
the *exact same* KWP2000 flash/diagnostic routine the serial path uses -- because
it presents the same :class:`KLine` facade (``wake_up``/``read``/``write_*``/
``set_baud`` ...), just carried over a J2534 channel instead of a serial port.

Two init modes (``fast_init``):
  * FAST (default) -- ISO 14230 StartCommunication (service 0x81) over an
    ISO14230 channel; hardware fast-init pulse.
  * SLOW -- 5-baud slow init over an **ISO9141** channel with the KWP byte-timing
    a widely-used vendor tool uses (address 0x01 -> keybytes EF 8F on the P475).
    Confirmed possible over J2534 from a K-line capture of that timing; the
    whole flash then runs on that ISO9141 channel.  Selected by constructing
    with ``fast_init=False`` (or via edc16._connect_slow, which sets ``_fast=False``).

Verified against real third-party-flasher K-line captures (private reference data):
``81 10 F1 81`` -> ``83 F1 10 C1 EF 8F`` (fast init, keyword EF 8F), then idents,
``27 03/04`` security, ``10 86 <speed>`` session with a baud switch, then the
transfer at the higher baud.

The device is driven message-at-a-time: each written KWP frame is one ISO 14230
message out, the ECU's reply is one message in.  A KWP2000 responsePending
(``7F <svc> 78``) is absorbed here (the ECU sends it as its own message, then the
real reply as another) so it never desyncs the caller -- same reason CanKLine
does it over TP 2.0.
"""
import time
from typing import Optional

from . import j2534 as J

try:
    from .transport import KLineError, KLineTimeout, adjust_parity
except Exception:                                   # pragma: no cover
    class KLineError(Exception):
        pass

    class KLineTimeout(KLineError):
        pass

    def adjust_parity(b: int, even_parity: bool) -> int:
        parity = not even_parity
        for i in range(7):
            if (b >> i) & 1:
                parity = not parity
        return (b | 0x80) if parity else (b & 0x7F)

# ISO 14230 StartCommunication request (fmt 0x81, tgt 0x10 engine, src 0xF1
# tester, service 0x81) + checksum -- what other flashers send for fast init.
START_COMM = bytes([0x81, 0x10, 0xF1, 0x81])

#: On a bench EDC16 that has heard another unit's 5-baud init (a VDO cluster on
#: the same K-line) a fast init gets no answer, and the 5-baud init that follows
#: succeeds and makes the ECU take fast inits again. (That state survives a
#: battery disconnect and is the same whichever adapter sent the cluster's init,
#: so it lives in the ECU, not the adapter.)
#:
#: Quiet line between the last unanswered fast init and the 5-baud fallback.
#: Measured on that bench (2 runs each, fresh cluster init before each): 0 s and
#: 0.25 s failed, 0.5 s and 1.0 s answered; 1.0 s leaves a margin.
FAST_TO_SLOW_QUIET_S = 1.0
#: Quiet line before repeating a 5-baud init that got no answer: inits sent a
#: second or two apart kept failing for as long as they were repeated, the same
#: init after 6 s of silence answered first time.
INIT_RETRY_QUIET_S = 6.0

# 5-baud slow-init address for VAG EDC16 K-line (address 0x01 -> EF 8F).
SLOW_INIT_ADDR = 0x01

# KWP byte-timing a widely-used vendor tool sets on the ISO9141 channel before
# FIVE_BAUD_INIT, from a P475 K-line capture (config IDs 0x03, 0x0C, 0x0E-0x11,
# 0x13-0x15, 0x21).
# Names are the J2534-1 v04.04 ones; the logging shim used to print 0x0E-0x26
# one name too early (0x0E as "W0", 0x21 as "DATA_BITS" ...), which is how an
# earlier version came to send DATA_BITS (0x20) = 1 -- one UART data bit, and
# SMSTATUS_INVALID_RESPONSE from the device.
# Best-effort: every set is wrapped in try/except, so a device that rejects one
# still inits.
_SLOW_INIT_CONFIG = {
    "LOOPBACK": 1,
    "P4_MIN": 0x02,
    "W1": 0x1F4,          # 500 ms: max wait for the 0x55 sync after the address
    "W2": 0xE7, "W3": 0xE7,
    "W4": 0x1E,           # 30 ms: KB2 -> inverted KB2
    "TIDLE": 0x4B0,       # 1200 ms bus idle before the address byte
    "TINIL": 0x19,        # 25 ms (spec default)
    "TWUP": 0x32,         # 50 ms (spec default)
    "FIVE_BAUD_MOD": 0x01,  # tester sends inverted KB2, no inverted address back
}

#: P1_MAX (ms of silence that ends a reply) set on a fast-init channel for a
#: read session: past the gaps inside one ECU reply, far below the 20 ms default.
_FAST_CHANNEL_P1_MAX = 5

# A J2534 device clocks the K-line UART from its OWN base clock via an integer/
# fractional divisor, so it can only produce a fixed grid of actual rates.  The
# ECU's High rate (speed byte 0xA7) is ~244898 -- which is 3_000_000/12.25, an
# EXACT FTDI sub-integer divisor, so an FTDI-based interface (as other
# flashers use) hits it dead-on.  A device whose grid has no point inside the ECU's ~2% UART
# window can't talk at High no matter what baud we REQUEST: it snaps the request to
# its nearest divisor.  On a Scanmatik 2 Pro that snap lands just outside the
# window -- 244898/240000/250000 went silent, and a requested 245000 (only 0.04%
# off the ECU) came back BIT-CORRUPT, the signature of the device's actual clock
# sitting at the edge of tolerance.  So this is a per-DEVICE baud-generator limit,
# not a J2534-protocol one; on the SM2 Pro High is effectively unreachable and the
# EDC16 flow falls back to Medium (124800, a clean divisor that works).
#
# The list is therefore a SHORT set of distinct, plausible targets, not a fine
# sweep (fine steps are futile -- a coarse grid snaps 245000 and 245050 to the same
# divisor): the exact FTDI value first, then round rates a different device's grid
# might land on cleanly, widest last.  A device with a finer grid or an FTDI clock
# hits an early one; the SM2 Pro exhausts them fast and drops to Medium.  Discovery
# needs a FRESH fast init per candidate (a wrong rate corrupts a live session);
# edc16._establish_session drives that loop.
J2534_HIGH_BAUD_CANDIDATES = [
    244898,                     # exact FTDI rate (3e6/12.25); FTDI devices hit it
    245000,                     # round; closest the SM2 Pro got (bit-corrupt = tolerance edge)
    244800, 245200,             # near neighbours for a slightly-offset grid
    244000, 246000,             # coarser round targets another device may snap onto cleanly
    240000, 250000,             # far round outliers (~2% off), last resort
]

# discovered high bauds cached for this app run, keyed by the session speed byte
# (so the fresh-init sweep runs once, not on every connect)
_DISCOVERED_HIGH_BAUD = {}


def is_openport(dev) -> bool:
    """Whether ``dev`` (an opened J2534 device) is a Tactrix OpenPort: the
    direct-USB one, or the vendor's DLL, in-process or through the 32-bit
    bridge (``j2534.open_device`` records the product on those)."""
    if type(dev).__name__ == "OpenPort":
        return True
    product = str(getattr(dev, "product", "") or "").lower()
    return "openport" in product or "tactrix" in product


def _cks(frame: bytes) -> int:
    return sum(frame) & 0xFF


#: Length of a complete K-line KWP frame at the front of a buffer, or None
#: (shared with the bridge, which assembles replies the same way).
_complete_frame_len = J.kline_frame_len
kline_split = J.kline_split


def _kwp_payload(frame: bytes) -> bytes:
    """Extract service+data from a K-line frame (addressed 0x8x or address-less
    length-in-fmt / separate-length forms).  Tolerant of a checksum trailer."""
    if not frame:
        return b""
    fmt = frame[0]
    i = 3 if fmt & 0x80 else 1
    n = fmt & 0x3F
    if n == 0 and len(frame) > i:
        n = frame[i]
        i += 1
    return bytes(frame[i:i + n]) if n else bytes(frame[i:-1] or frame[i:])


def _is_response_pending(frame: bytes) -> bool:
    p = _kwp_payload(frame)
    return len(p) >= 3 and p[0] == 0x7F and p[2] == 0x78


def _version_from_keyword(resp: bytes) -> int:
    """KWP protocol version from a StartCommunication reply.  Floors at 0x2000 so
    the EDC16 flow (which only requires >= 2000) proceeds on any successful
    fast init, regardless of how the device surfaces the keyword bytes."""
    kw = b""
    if 0xC1 in resp:                                # ...C1 KW1 KW2...
        idx = resp.index(0xC1)
        kw = resp[idx + 1:idx + 3]
    elif len(resp) >= 2:
        kw = resp[-2:]
    if len(kw) == 2:
        version = ((kw[1] & 0x7F) << 7) + (kw[0] & 0x7F)
        if version >= 2000:
            return version
    return 0x2000


def _version_from_keybytes(resp: bytes) -> int:
    """Protocol version from a 5-baud init's key bytes. They come first (a
    device may pad the buffer after them, or put the 0x55 sync before), and
    KW1281 (01 8A) is reported as itself: it is no KWP2000 controller, and
    flooring it to 2000 sends the caller down the wrong path."""
    kb = bytes(resp)
    first = 1 if len(kb) >= 3 and kb[0] == 0x55 else 0
    if len(kb) - first >= 2:
        version = ((kb[first + 1] & 0x7F) << 7) + (kb[first] & 0x7F)
        if version == 1281 or version >= 2000:
            return version
    return _version_from_keyword(kb)


def _kw2_from_keybytes(resp: bytes) -> Optional[int]:
    """KW2 (the second key byte) from a 5-baud init reply, by the same offset
    rule as :func:`_version_from_keybytes` -- needed to echo its complement
    back (see ``wake_up``)."""
    kb = bytes(resp)
    first = 1 if len(kb) >= 3 and kb[0] == 0x55 else 0
    if len(kb) - first >= 2:
        return kb[first + 1]
    return None


class J2534KLine:
    """K-line look-alike (the subset edc16.py / diag.py use) over a J2534
    ISO 14230 channel, connecting with hardware fast init."""

    is_kline = True
    #: raw key bytes (``kb1, kb2``) of the last init and, after a fast init, the
    #: StartCommunication reply header ``(format, target, source)`` -- additive,
    #: read by nothing in the flash or logger paths (see transport.KLine)
    last_keybytes = None
    last_start_reply = None

    def __init__(self, dev, baud: int = 10400, log=None, fast_init: bool = True,
                 allow_slow_fallback: bool = True, on_trace=None):
        # ``dev`` is an already-opened j2534.PassThru or BridgePassThru.
        self._dev = dev
        self._ch = None
        self._baud0 = baud
        self._log = log or (lambda s: None)
        self._trace = on_trace          # optional (dir, bytes) wire-log hook
        self._fast = fast_init
        self._allow_slow = allow_slow_fallback
        #: the controller StartCommunication is addressed to (0x10 = EDC16)
        self.fast_target = START_COMM[1]
        self.direct = True
        self._timeout = 8.0
        self._tx = bytearray()          # bytes written, not yet a whole frame
        self._rx = bytearray()          # bytes ready to be read back
        self._carry = bytearray()       # received after a reply frame: the next one's
        self.last_sync = 0x55
        self._ch_proto = None           # protocol the current channel is open on
        self.is_stop = None             # optional callable()->bool; init retries give up
        self.init_is_stop = None        # the same, for the init retries only (the flasher)

    # -- channel --------------------------------------------------------------
    def _connect_channel(self):
        """Open the J2534 channel for the CURRENT init mode.

        FAST: ISO14230 (hardware fast-init pulse).  SLOW: ISO9141 with the KWP
        byte-timing the vendor tool uses for 5-baud init -- some stacks only perform
        FIVE_BAUD_INIT on an ISO9141 channel, and the vendor tool ran the whole P475 flash
        on ISO9141."""
        if self._fast:
            proto = J.ISO14230
            flags = J.ISO9141_NO_CHECKSUM | J.ISO9141_K_LINE_ONLY  # our own cks
            self._ch = self._dev.connect(proto, self._baud0, flags)
            try:
                self._ch.pass_all()                             # receive ECU replies
            except Exception:
                pass
            for cfg in ({"P3_MIN": 0}, {"P4_MIN": 0}, {"LOOPBACK": 0}):
                try:
                    self._ch.set_config(**cfg)                  # best-effort timing loosen
                except Exception:
                    pass
        else:
            proto = J.ISO9141
            flags = J.ISO9141_NO_CHECKSUM                       # the vendor tool used flags 0x200
            self._ch = self._dev.connect(proto, self._baud0, flags)
            try:
                self._ch.pass_all()
            except Exception:
                pass
            try:
                self._ch.set_config(DATA_RATE=self._baud0)
            except Exception:
                pass
            # An OpenPort's firmware sits out W2/W3 (0xE7, ~230 ms) before it
            # sends the inverted KB2, so the ECU (which allows ~50 ms) drops the
            # session: key bytes arrive, then no reply to the first request.
            # Left at the device default the inverted KB2 follows in ~30 ms.
            skip = ("W2", "W3") if is_openport(self._dev) else ()
            for name, val in _SLOW_INIT_CONFIG.items():
                if name in skip:
                    continue
                try:
                    self._ch.set_config(**{name: val})          # each best-effort
                except Exception:
                    pass
        self._ch_proto = proto

    # -- lifecycle ------------------------------------------------------------
    def wake_up(self, address: int = 0x01, even_parity: bool = False, tries: int = 3) -> int:
        self._tx.clear()
        self._rx.clear()
        self._carry.clear()
        # five_baud_init sends this byte on the wire as-is -- the device does not
        # compute the address byte's parity bit itself (confirmed on a Scanmatik
        # SM2: raw 0x17 never got a reply from a VDO cluster at any FIVE_BAUD_MOD/
        # timing setting, while the parity-adjusted 0x97 worked first try). An
        # address whose adjusted byte equals the raw value either way (0x01, every
        # engine ECU this path was written for) hid this until the VDO cluster
        # path exercised a different one. Serial KLine does the same adjustment
        # in _bitbang_5baud before it ever reaches the wire.
        kline_address = adjust_parity(address, even_parity)
        # (Re)open the channel on the protocol this init mode needs -- if the mode
        # was toggled (fast<->slow) after an earlier connect, the old channel is on
        # the wrong protocol and must be dropped first.
        want_proto = J.ISO14230 if self._fast else J.ISO9141
        if self._ch is not None and self._ch_proto != want_proto:
            try:
                self._ch.disconnect()
            except Exception:
                pass
            self._ch = None
        if self._ch is None:
            self._connect_channel()
        # StartCommunication targets the KWP controller address 0x10 (as
        # other flashers' 81 10 F1 81 does), NOT the 5-baud init address
        # (0x01) -- using 0x01 here made the ECU never answer (the fast init
        # "failed").
        start = bytes([0x81, self.fast_target, 0xF1, 0x81])     # START_COMM, any target
        req = start + bytes([_cks(start)])
        last = None
        for attempt in range(1, tries + 1):
            if self._init_stopped():
                raise KLineError("J2534 K-line init: stop requested")
            try:
                self._ch.clear_rx()
                if self._fast:
                    if self._trace:
                        self._trace("tx", req)
                    resp = self._ch.fast_init(req)
                    if self._trace and resp:
                        self._trace("rx", bytes(resp))
                    self._log("J2534 K-line fast init -> %s" % (bytes(resp).hex() or "(no data)"))
                else:
                    resp = self._ch.five_baud_init(kline_address)
                    self._log("J2534 K-line 5-baud init -> %s" % (bytes(resp).hex() or "(no data)"))
                    return self._finish_slow_init(bytes(resp))
                self._note_fast_reply(bytes(resp))
                return _version_from_keyword(bytes(resp))
            except Exception as ex:                             # noqa: BLE001
                last = ex
                # one hardware fast init can miss; optionally fall back to 5-baud
                # slow init -- which needs an ISO9141 channel, so switch mode and
                # reopen before trying it.
                if self._fast and self._allow_slow and attempt == tries:
                    # The 5-baud address sent straight after a fast init the ECU
                    # did not answer is ignored (bench EDC16, after a VDO cluster
                    # session had shared its K-line: a fast init got no answer,
                    # the 5-baud init sent 0.1 s later failed, and so did every
                    # repeat; the same 5-baud init on a quiet line answered).
                    self._quiet(FAST_TO_SLOW_QUIET_S)
                    try:
                        self._fast = False
                        try:
                            if self._ch is not None:
                                self._ch.disconnect()
                        except Exception:
                            pass
                        self._ch = None
                        self._connect_channel()
                        resp = self._ch.five_baud_init(kline_address)  # the caller's, not EDC16's
                        self._log("J2534 K-line fast init failed; 5-baud (ISO9141) "
                                  "fallback ok -> %s" % (bytes(resp).hex() or "(no data)"))
                        return self._finish_slow_init(bytes(resp))
                    except Exception as ex2:                   # noqa: BLE001
                        last = ex2
                        self._fast = True                       # restore for retry
                if attempt < tries:
                    # fast inits are pulses and need no rest between them; a missed
                    # 5-baud init is repeated on a quiet line
                    self._quiet(0.4 if self._fast else INIT_RETRY_QUIET_S)
        raise KLineError("J2534 K-line init failed: %s" % last)

    def _init_stopped(self) -> bool:
        return any(f is not None and f() for f in (self.is_stop, self.init_is_stop))

    def _quiet(self, seconds: float):
        """Rest the line for ``seconds`` in short slices, so a stop request is seen
        within ~50 ms instead of after the whole pause (up to 6 s)."""
        end = time.monotonic() + seconds
        while True:
            if self._init_stopped():
                raise KLineError("J2534 K-line init: stop requested")
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(0.05, left))

    def _note_fast_reply(self, resp: bytes):
        """Keep the key bytes and the reply header of a fast init (read only)."""
        self.last_keybytes = self.last_start_reply = None
        try:
            from .transport import parse_start_reply
            if 0xC1 in resp:
                idx = resp.index(0xC1)
                if len(resp) >= idx + 3:
                    self.last_keybytes = bytes(resp[idx + 1:idx + 3])
                self.last_start_reply = parse_start_reply(resp, idx)
            elif len(resp) >= 2:
                self.last_keybytes = bytes(resp[-2:])
        except Exception:                                       # noqa: BLE001
            pass

    def _note_slow_reply(self, resp: bytes):
        self.last_keybytes = self.last_start_reply = None
        first = 1 if len(resp) >= 3 and resp[0] == 0x55 else 0
        if len(resp) - first >= 2:
            self.last_keybytes = bytes(resp[first:first + 2])

    def _finish_slow_init(self, resp: bytes) -> int:
        """Pick up the cluster's first ident-block byte for a KW1281 reply
        (version 1281).

        Vendors disagree on what their FIVE_BAUD_MOD setting actually does
        here: a Scanmatik SM2 sends KW2's complement itself as part of the
        ioctl ("tester sends inverted KB2" is literally what FIVE_BAUD_MOD=1
        means) -- confirmed on the bench, and confirmed the hard way that
        sending it AGAIN ourselves puts a stray duplicate on the wire that
        desyncs every ack after it. A Tactrix OpenPort returns only the raw
        sync+keywords and does nothing further -- nobody sends the
        complement unless this does it. So: poll briefly first (covers the
        SM2 case); if nothing shows up, this device didn't send it, so send
        it now (covers OpenPort).

        Ignore a stray echo of ``resp`` throughout the probe: an OpenPort
        leaves the sync+keyword bytes five_baud_init() already returned
        sitting in its own receive queue too (re-delivered any time within
        the probe window, not necessarily right away), and that stale
        re-delivery looks exactly like a genuine post-complement reply --
        taking the first one found without checking never fell through to
        send the complement at all. A blind clear_rx() instead risks the
        opposite mistake on a device like the SM2, which can have the real
        reply already queued by the time this runs: only a byte-for-byte
        echo of what five_baud_init() already handed back is discarded, for
        the whole probe, not just its first poll -- anything else found
        stays and ends the probe."""
        self._note_slow_reply(bytes(resp))
        version = _version_from_keybytes(resp)
        if version == 1281:
            kw2 = _kw2_from_keybytes(resp)
            if not self._poll_into_rx(0.03, ignore=bytes(resp)) and kw2 is not None:
                self.write_before_read(bytes([(~kw2) & 0xFF]))
        return version

    def _poll_into_rx(self, timeout_s: Optional[float] = None,
                      ignore: Optional[bytes] = None) -> bool:
        """Pull one already-earned reply byte off the channel into self._rx,
        same capture logic as write_before_read but with no write of its own
        -- see _finish_slow_init. ``ignore``: a message exactly equal to this
        is a stale re-delivery, not a real answer -- skip it and keep
        polling instead of taking it. Returns whether a byte was captured."""
        deadline = time.monotonic() + (self._timeout if timeout_s is None else timeout_s)
        got = bytearray(self._carry)
        self._carry.clear()
        while not got and time.monotonic() < deadline:
            left_ms = int(max(1, (deadline - time.monotonic()) * 1000))
            for m in self._ch.read(16, min(left_ms, 50)):
                if getattr(m, "is_tx_echo", False):
                    continue
                d = bytes(m.payload)
                # a stale re-delivery may carry the sync byte five_baud_init()
                # itself already stripped off (OpenPort's "018a" vs. the raw
                # "55 01 8a" still sitting in its queue) -- compare by suffix
                if d and ignore and d.endswith(ignore):
                    continue
                if d:
                    got += d
        if self._trace and got:
            self._trace("rx", bytes(got))
        if got:
            self._rx.append(got[0])
            self._carry += got[1:]
            return True
        return False

    def close(self):
        if self._ch is not None:
            try:
                self._ch.disconnect()
            except Exception:
                pass
            self._ch = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # -- port knobs -----------------------------------------------------------
    @property
    def read_timeout(self) -> float:
        return self._timeout

    @read_timeout.setter
    def read_timeout(self, seconds: float):
        self._timeout = seconds

    def set_baud(self, baud: int):
        if self._ch is not None:
            try:
                self._ch.set_baud(baud)                        # device switches K-line baud
            except J.J2534Error as ex:
                # a device that cannot make this rate (an OpenPort's firmware stops near 125 kbaud)
                # is "no clean rate", which the High-speed discovery steps past -- not a crash
                raise KLineError("this device cannot run the K-line at %d baud: %s" % (baud, ex))
        else:
            self._baud0 = int(baud)                            # the next channel opens at it

    def set_tx_interbyte(self, p4_min: int):
        """Set the tester TX inter-byte time (P4_MIN). The 5-baud slow-init config
        uses P4_MIN=2, which spaces every transmitted byte ~2 ms apart -- fine for
        small frames but it makes a 253-byte TransferData take ~0.5 s (a full write
        ~1 h). Dropping to 0 after the session is up transmits back-to-back at the
        negotiated baud (the fast-init read channel already uses P4_MIN=0), cutting
        the write time by ~an order of magnitude. Best-effort."""
        if self._ch is None:
            return
        try:
            self._ch.set_config(P4_MIN=int(p4_min))
        except Exception:
            pass

    def set_session_timing(self):
        """Once the session is up: no inter-byte gap on sends (P4_MIN 0), no
        wait after the ECU's reply before the next send (P3_MIN 0 -- the
        ISO9141 default 55 ms held every TransferData that long), and a reply
        ends after 1 ms of silence (P1_MAX 2 -- ISO9141 does not frame by
        length, so the 20 ms default delayed every ack by 20 ms). A reply the
        short P1_MAX splits is put back together in :meth:`_recv_message`.
        Each setting is best-effort."""
        if self._ch is None:
            return
        for cfg in ({"P4_MIN": 0}, {"P3_MIN": 0}, {"P1_MAX": 2}):
            try:
                self._ch.set_config(**cfg)
            except Exception:
                pass

    def set_read_timing(self):
        """:meth:`set_session_timing` for a read session. A slow-init (ISO9141)
        channel keeps the 5-baud init's P3_MIN 55 ms before each send and
        P1_MAX 20 ms to end each reply, which put 75 ms on every 256-byte
        upload block (an EDC16 calibration read took 259 s against 103 s on a
        fast-init channel of the same cable). A fast-init (ISO14230) channel
        is already set up without the P3 wait, but a device that ends a reply
        on P1_MAX silence rather than on its length (the OpenPort) still waits
        20 ms after every reply: 60 ms against 40 ms for a measuring-block
        read, and a slower calibration read at the lower link speeds. So it
        gets the shorter P1_MAX as well; a reply it splits is put back
        together in :meth:`_recv_message`."""
        if self._ch is None:
            return
        if self._ch_proto == J.ISO9141:
            self.set_session_timing()
            return
        try:
            self._ch.set_config(P1_MAX=_FAST_CHANNEL_P1_MAX)
        except Exception:
            pass

    # -- high-baud discovery support (driven by edc16._find_high_baud) --------
    def high_baud_candidates(self):
        return list(J2534_HIGH_BAUD_CANDIDATES)

    def cached_high_baud(self, speed_byte):
        return _DISCOVERED_HIGH_BAUD.get(speed_byte)

    def set_cached_high_baud(self, speed_byte, baud):
        _DISCOVERED_HIGH_BAUD[speed_byte] = baud

    def reset_link(self):
        """Drop the ISO 14230 channel and reopen it fresh at 10400, so the next
        wake_up() is a clean fast init -- required between high-baud discovery
        attempts (a wrong rate leaves the ECU/channel out of sync; the fast-init
        pulse then re-initialises the ECU regardless of the rate it was at)."""
        if self._ch is not None:
            try:
                self._ch.set_baud(10400)
            except Exception:
                pass
            try:
                self._ch.disconnect()
            except Exception:
                pass
            self._ch = None
        self._tx.clear()
        self._rx.clear()
        self._carry.clear()

    def set_break(self, on: bool):
        pass                                                   # init pulse is the device's job

    def clear_rx(self):
        self._rx.clear()
        self._carry.clear()
        if self._ch is not None:
            try:
                self._ch.clear_rx()
            except Exception:
                pass

    # -- writes: buffer, flush whole frames as ISO 14230 messages -------------
    def write_raw(self, data: bytes):
        # raw write: leave the (synthesized) echo readable, as the serial K-line
        # would -- edc16 reads it back after write_raw
        self._feed(bytes(data), echo=True)

    def write_bytes(self, data: bytes):
        self._feed(bytes(data), echo=False)

    def write_byte(self, b: int):
        self._feed(bytes([b & 0xFF]), echo=False)

    def write_before_read(self, data: bytes):
        """kwp.py's ``_write_then_read`` extension point: send ``data`` (one
        byte -- KW1281's per-byte ack) as its own message right now, and pull
        the ECU's reply straight into self._rx for the read_byte() the caller
        makes immediately after.

        KW1281's byte-at-a-time ack dialog has no "frame" for _feed()'s
        kline_frame_len to recognise -- most ack bytes just sit in self._tx
        unsent, since that heuristic is built for ISO14230's addressed,
        length-prefixed frames (what the EDC15/16 KWP2000 dialog actually
        sends). And routing a lone ack byte through _exchange()/_recv_message
        instead -- which call kline_split, built for the same ISO14230 framing
        -- would make it wait out the full read timeout for a 'frame' a single
        raw byte never forms, once per ack byte: fatal for a 2 KB EEPROM read's
        thousands of individual byte acks. So this neither frame-buffers nor
        frame-parses: it treats whatever the channel hands back next as the
        answer, exactly as the single-byte stream it is."""
        # KW1281's per-byte ack is strict one-for-one: this write earns exactly
        # one reply byte, never more -- a read can hand back more than one in
        # the same poll (two block bytes sent close together), and grabbing
        # all of it here would let read_byte() see the second one before its
        # own ack ever went out, desyncing the dialog a byte early. See
        # _poll_into_rx, which only keeps the first and holds the rest in
        # self._carry for the next call.
        if len(data) != 1:
            # a whole KWP2000 frame (kwp.py's fast send asks for this too):
            # one framed exchange, the reply frame landing whole in self._rx.
            # The one-byte capture below would keep only its first byte, and
            # kwp.py's body read(n) would then come up short.
            self._feed(bytes(data), echo=False)
            return
        if self._trace:
            self._trace("tx", bytes(data))
        self._ch.write(bytes(data), timeout_ms=max(100, len(data) * 4))
        self._poll_into_rx()

    def _feed(self, data: bytes, echo: bool):
        self._tx += data
        while True:
            n = _complete_frame_len(self._tx)
            if n is None:
                return
            frame = bytes(self._tx[:n])
            del self._tx[:n]
            self._exchange(frame, echo)

    def _exchange(self, frame: bytes, echo: bool):
        if self._trace:
            self._trace("tx", frame)
        # PassThruWriteMsgs blocks up to this timeout for the frame to clock out.
        # A slow-init K-line session can effectively stay at 10400 baud (the SM2
        # ISO9141 channel ignores the Medium switch, as the vendor tool's own flash did), so a
        # full 253-byte TransferData frame needs ~250 ms -- far past the old fixed
        # 100 ms, which timed out with sent=0 and aborted the write. Scale the
        # timeout to the frame size (~1 ms/byte at 10400) with generous headroom.
        write_to = max(1000, len(frame) * 4)
        if echo:
            self._rx += frame                                  # half-duplex echo (synthesized)
        resp = self._recv_message(frame, write_to)             # device sends on K-line
        if self._trace:
            self._trace("rx", resp)
        self._rx += resp

    def _recv_message(self, frame: bytes = None, write_to: int = 1000) -> bytes:
        """Send ``frame`` (if any) and return one ECU reply frame, absorbing
        responsePending (7F <svc> 78) and any TX echo the device reflects. A
        channel with ``kline_exchange`` (the 32-bit bridge's, or the direct
        one) sends and collects the reply in one call: through the bridge that
        is one round trip per frame instead of one per read.

        The reply is found as :func:`j2534.kline_split` finds it: an unflagged
        echo of ``frame`` and stray bytes ahead of the reply are dropped, and
        bytes after it (a second frame in the same buffer) are kept for the
        next call, as a serial port would keep them, until :meth:`clear_rx`."""
        deadline = time.monotonic() + self._timeout
        pending = 0
        buf = bytearray(self._carry)
        self._carry.clear()
        xchg = getattr(self._ch, "kline_exchange", None)
        tx = frame                                             # sent once, on the first pass
        req = frame                                            # what the reply answers
        while True:
            if tx is not None or kline_split(buf, req) is None:
                left = int(max(1, (deadline - time.monotonic()) * 1000))
                if xchg is not None:
                    msgs = xchg(tx, write_to, left, expect=req)
                else:
                    if tx is not None:
                        self._ch.write(tx, timeout_ms=write_to)
                    msgs = self._ch.read(1, left)
                tx = None
                for m in msgs:
                    if getattr(m, "is_tx_echo", False):
                        continue                               # device's own TX reflection
                    data = bytes(m.payload)
                    if data:                                   # not a zero-length indication
                        buf += data
            # a short P1_MAX can hand one frame over in pieces: wait for all of it
            at = kline_split(buf, req, final=time.monotonic() >= deadline)
            if at is None:
                if time.monotonic() >= deadline:
                    if buf:
                        return bytes(buf)                      # what came, as before
                    raise KLineTimeout("J2534 K-line: no response")
                continue
            got = bytes(buf[at[0]:at[1]])
            del buf[:at[1]]                                    # the rest: the next frame
            if _is_response_pending(got):
                if self._trace:
                    self._trace("rx", got)                     # log absorbed responsePending frames
                pending += 1
                if pending > 64:
                    raise KLineTimeout("J2534 K-line: stuck in responsePending")
                deadline = time.monotonic() + self._timeout    # 0x78 extends the wait
                continue
            self._carry += buf
            return got

    # -- reads: serve from the reassembled byte stream ------------------------
    def read_byte(self) -> int:
        if not self._rx and self._carry:
            # bytes _poll_into_rx already pulled off the wire alongside the
            # one it served, held back so write_before_read()'s next ack
            # earns exactly one more -- but some callers (kwp.py's KW1281
            # resync branch) read several bytes straight with no ack between
            # them, genuinely expecting more than one already-arrived byte
            # at once. It already arrived; nothing is skipped by handing it
            # over now instead of making the caller wait for it twice.
            self._rx.append(self._carry.pop(0))
        if not self._rx:
            raise KLineTimeout("J2534 K-line: no data")
        return self._rx.pop(0)

    def read(self, n: int) -> bytes:
        if len(self._rx) < n:
            out = bytes(self._rx)
            self._rx.clear()
            raise KLineTimeout("J2534 K-line: short read (%d/%d)" % (len(out), n))
        out = bytes(self._rx[:n])
        del self._rx[:n]
        return out

    def read_complement(self, b: int):
        actual = self.read_byte()
        if actual != ((~b) & 0xFF):
            raise KLineError("J2534 K-line: complement mismatch")


__all__ = ["J2534KLine", "START_COMM"]
