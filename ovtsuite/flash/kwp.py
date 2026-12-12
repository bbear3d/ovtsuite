# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""KWP2000 (ISO 14230) and KW1281 dialogs over a :class:`KLine`.

The parts of the KWP2000 and KW1281 dialogs the EDC15 flash/EEPROM paths need (Connect = receive the
ECU's identification blocks, acknowledging each; EndCommunication).

KWP2000 frame: ``[fmt][dest][src][len?][service][body...][cks]`` where
``fmt = 0x80 | (1+len(body))`` for addressed messages (dest 0x01, src 0xF1) or
just ``1+len(body)`` address-less; a length byte follows when the count is
over 63. The checksum is the 8-bit sum of everything before it.
"""
import time
from dataclasses import dataclass, field
from typing import List, Optional

from .transport import KLineError, KLineTimeout, LinkStopped, check_stop

TESTER = 0xF1
STALL_S = 0.035            # a gap this long between the bytes of a frame loses it
STALL_RETRIES = 3


def _pause(seconds):
    """``time.sleep``, skipped for nothing to wait (a zero R6)."""
    if seconds > 0:
        time.sleep(seconds)


_REAL_SLEEP = time.sleep


def _gap(seconds):
    """The wait between two bytes of a frame, spun rather than slept.

    ``time.sleep`` can oversleep by tens of milliseconds -- macOS coalesces
    the timers of a process it considers idle.  Between the bytes of a frame
    that is fatal: a 5 ms gap that came out at 42 ms made an EDC15 drop the
    frame in the middle of its loader upload, and the ECU then answered
    nothing until it was power-cycled.  (A ``time.sleep`` that has been
    replaced, as a test does to skip the waits, is still honoured.)"""
    if seconds <= 0:
        return
    if time.sleep is not _REAL_SLEEP:
        time.sleep(seconds)
        return
    end = time.perf_counter() + seconds
    while time.perf_counter() < end:
        pass


def _write_then_read(link):
    """The link's write for a byte the caller reads straight after: one
    device call with that read where the link can (the J2534 byte-stream
    link's ``write_before_read``); otherwise its ``write_byte`` for one byte
    and ``write_bytes`` for a frame, as before."""
    w = getattr(link, "write_before_read", None)
    if w is not None:
        return w
    return lambda data: (link.write_byte(data[0]) if len(data) == 1
                         else link.write_bytes(data))


# service ids
SVC_START_DIAG = 0x10
SVC_SECURITY = 0x27
SVC_REQ_DOWNLOAD = 0x34
SVC_TRANSFER = 0x36
SVC_START_ROUTINE_LID = 0x31
NRC_PENDING = 0x78
#: responsePending frames one request may draw before it is given up on -- the
#: same bound the CAN transports use, so a stuck ECU cannot loop forever.
MAX_PENDING = 64


def header_candidates(*addresses):
    """The header forms worth trying on a module woken by 5-baud init at
    ``addresses`` (its init and table addresses): no address bytes first (the
    09D TCU answered it), then each address times 16 (the EDC16 is woken at
    0x01 and asked at 0x10), the address itself, and the engine ECU's 0x10."""
    out = [None]
    for a in addresses:
        if a is None:
            continue
        out += [(a << 4) & 0xFF, a & 0xFF]
    out.append(0x10)
    seen, res = set(), []
    for c in out:
        if c in seen or c == 0:
            continue
        seen.add(c)
        res.append(c)
    return res


class NegativeResponse(KLineError):
    def __init__(self, service, nrc):
        self.service = service
        self.nrc = nrc
        super().__init__("KWP2000 NAK for service 0x%02X: NRC 0x%02X" % (service, nrc))


class Message:
    __slots__ = ("fmt", "dest", "src", "length", "service", "body")

    def __init__(self, fmt, dest, src, length, service, body):
        self.fmt = fmt
        self.dest = dest
        self.src = src
        self.length = length
        self.service = service
        self.body = bytes(body)

    def is_positive(self, service):
        return (service | 0x40) == self.service

    def __repr__(self):
        return "Message(svc=0x%02X body=%s)" % (self.service, self.body.hex())


def build_frame(service, body, exclude_addresses=False, dest=0x01, src=TESTER):
    body = bytes(body)
    n = len(body) + 1
    fmt = 0 if n > 63 else n
    out = bytearray()
    if exclude_addresses:
        out.append(fmt)
    else:
        out.append(fmt | 0x80)
        out.append(dest)
        out.append(src)
    if n > 63:
        out.append(n & 0xFF)
    out.append(service)
    out += body
    out.append(sum(out) & 0xFF)
    return bytes(out)


@dataclass
class HeaderSearch:
    """What :meth:`Kwp2000.search_header` found and how far it got.

    ``found`` is True when a candidate drew a reply; ``candidate`` is then the
    form that did (None = a header with no address bytes) and ``message`` the
    reply, whose ``src`` (when the reply had address bytes) is the module's own
    physical address. ``remaining`` are the candidates not yet tried when the
    time budget ran out, so a caller can wake the module again and carry on."""
    found: bool = False
    candidate: Optional[int] = None
    message: Optional["Message"] = None
    tried: List[Optional[int]] = field(default_factory=list)
    remaining: List[Optional[int]] = field(default_factory=list)
    noise: int = 0                  # replies that arrived but were not an answer to the probe
    elapsed: float = 0.0

    @property
    def source(self) -> Optional[int]:
        return None if self.message is None else self.message.src


@dataclass
class ProbeResult:
    """One request sent and classified without raising (:meth:`Kwp2000.probe`):
    ``positive`` (service | 0x40 came back), ``negative`` (a 0x7F with ``nrc``),
    ``none`` (nothing within the timeout) or ``unexpected`` (something framed
    came back that is not an answer to this request)."""
    outcome: str
    service: int
    request: bytes = b""
    response: Optional["Message"] = None
    nrc: Optional[int] = None

    @property
    def supported(self) -> bool:
        """The service exists on the module: a positive answer, or a refusal
        that is not serviceNotSupported (0x11)."""
        return self.outcome == "positive" or (self.outcome == "negative" and self.nrc != 0x11)

    @property
    def data(self) -> bytes:
        return b"" if self.response is None else bytes(self.response.body)


class Kwp2000:
    """Minimal KW2000Dialog: send_receive with responsePending handling."""

    P3 = 0.055          # inter-message gap
    P4 = 0.005          # inter-byte gap
    #: stale bytes seen while waiting P3 stop the listen after this many
    DRAIN_MAX = 512
    #: listen during the P3 wait and drop what the module left on the line (a
    #: second reply frame, a late answer) instead of reading it as the start of
    #: the next reply -- kw1281test's DrainForP3 (PR 226). Off: the flasher and
    #: the logger keep the plain wait.
    drain_p3 = False

    def __init__(self, link, controller=0x01, log=None):
        self.k = link
        self.controller = controller
        self._log = log or (lambda s: None)
        # fast timing (live data): the whole frame in one write, echoes
        # drained together (a "batched send")
        self.fast = False
        #: optional callable()->bool; a responsePending wait gives up when true
        self.is_stop = None
        #: frame every request with no address bytes (``02 1A 9B ck``): some
        #: modules (the Aisin 09D TCU) answer only that, or only their own
        #: address, and not the engine ECU's 0x10 the others are asked at
        #: (see :meth:`detect_header`)
        self.addressless = False
        #: resend a request whose bytes went out with a stall in between, but
        #: only once the ECU's own answer shows it dropped the frame (garbage,
        #: or an NRC 0x13): a stalled frame the ECU did take is never sent
        #: again, so an erase or a routine start cannot run twice
        self.stall_retry = False
        #: (frame, service) of the last request that went out with a stall, until
        #: its answer has been read; see :meth:`receive`
        self._stalled = None

    def detect_header(self, candidates, probe=(0x1A, b"\x9B"), timeout=1.5):
        """Find the header form the module answers, once it is awake.

        ``candidates`` are tried in order: ``None`` is a header with no
        address bytes, an int is a request addressed to that address. The
        first form that draws ANY reply -- a negative one too -- wins; the
        dialog is left framing that way (:attr:`addressless` /
        :attr:`controller`) and ``(candidate, reply)`` is returned. If none
        answers the dialog is left as it was and None is returned. The
        ``probe`` request is a read (ident ``1A 9B``), so trying forms is
        harmless. A wrong form is silent, so each costs ``timeout`` seconds.
        """
        link = self.k
        saved = None
        try:
            saved = link.read_timeout
            link.read_timeout = timeout
        except Exception:
            saved = None
        keep = (self.controller, self.addressless)
        try:
            for cand in candidates:
                self.addressless = cand is None
                if cand is not None:
                    self.controller = cand
                try:
                    self.send(probe[0], probe[1])
                    msg = self.receive()
                except LinkStopped:
                    raise
                except KLineError:
                    continue
                return cand, msg
            self.controller, self.addressless = keep
            return None
        finally:
            if saved is not None:
                try:
                    link.read_timeout = saved
                except Exception:
                    pass

    def search_header(self, candidates, probe=(0x3E, b""), first_timeout=1.0, next_timeout=0.3,
                      budget_s=4.0, clock=None):
        """Find the header form a woken module answers, within a time budget.

        Unlike :meth:`detect_header` (whose behaviour the flasher relies on and
        which is left as it was) this is bounded: a module ends its session when
        the tester is silent for P3max (5 s by default), so one initialisation
        affords only a few seconds of probing. The first candidate waits
        ``first_timeout`` (the module may still be settling); the rest wait
        ``next_timeout`` -- the standard's P2max is 50 ms, so 0.3 s is generous.
        When ``budget_s`` has run out the search stops and says what is left
        (``HeaderSearch.remaining``); the caller wakes the module again and
        continues with those.

        ``candidates``: ``None`` = no address bytes, an int = request addressed
        to it. The probe is a read (tester present by default) and any framed
        answer to it -- a negative response counts -- accepts the candidate; a
        frame that is not an answer to the probe (a late reply to an earlier
        one, another module) is counted as noise and does not. The receive
        buffer is cleared before each candidate, so a late answer to a wrong
        form cannot be mistaken for the next one's.

        On success the dialog is left framing that way. Otherwise it is left as
        it was. ``clock`` is ``time.monotonic`` unless a test injects one.

        The probe (tester present, a negative response counting as an answer,
        the receive buffer cleared after a silent candidate) follows kw1281test's
        header probe (``CreateKwp2000Dialog``, PR 225; MIT, Copyright (c) 2021
        Greg Menounos and the kw1281test contributors).
        """
        clock = clock or time.monotonic
        link = self.k
        res = HeaderSearch()
        cands = list(candidates)
        keep = (self.controller, self.addressless)
        saved = None
        try:
            saved = link.read_timeout
        except Exception:
            saved = None
        start = clock()
        want_pos = (probe[0] | 0x40) & 0xFF
        queue = list(cands)
        retried = set()
        try:
            while queue:
                if res.tried and clock() - start >= budget_s:
                    break
                cand = queue.pop(0)
                try:
                    link.read_timeout = first_timeout if not res.tried else next_timeout
                except Exception:
                    pass
                self.addressless = cand is None
                if cand is not None:
                    self.controller = cand
                clear = getattr(link, "clear_rx", None)
                if clear is not None:
                    try:
                        clear()
                    except Exception:
                        pass
                res.tried.append(cand)
                try:
                    self.send(probe[0], probe[1], _then_read=True)
                    msg = self.receive()
                except LinkStopped:
                    raise
                except KLineTimeout:
                    continue
                except KLineError:
                    res.noise += 1
                    continue
                answers = (msg.service == want_pos
                           or (msg.service == 0x7F and msg.body[:1] == bytes([probe[0]])))
                if msg.src is not None and msg.dest not in (None, TESTER):
                    answers = False
                if answers and cand is not None and msg.src is not None and msg.src != cand:
                    # A reply from another address than the one asked: a late
                    # answer to an earlier candidate. The source byte is the
                    # module's own address, so ask there next (once each).
                    res.noise += 1
                    if msg.src not in retried and 0 < msg.src < 0xF0:
                        retried.add(msg.src)
                        queue.insert(0, msg.src)
                    continue
                if not answers:
                    res.noise += 1
                    continue
                res.found, res.candidate, res.message = True, cand, msg
                break
            if not res.found:
                self.controller, self.addressless = keep
            res.remaining = list(queue)
            res.elapsed = clock() - start
            return res
        finally:
            if saved is not None:
                try:
                    link.read_timeout = saved
                except Exception:
                    pass

    def _drain_for_p3(self):
        """The P3 wait with the line open: bytes that arrive are dropped (and
        logged) and P3 restarts after each, because it counts from the module's
        last byte; the listen ends after :attr:`DRAIN_MAX` bytes so a line that
        never goes quiet cannot hang the tester. A link whose read timeout cannot
        be set falls back to the plain wait and a buffer clear."""
        link = self.k
        try:
            saved = link.read_timeout
        except Exception:
            saved = None
        if saved is None:
            time.sleep(self.P3)
            clear = getattr(link, "clear_rx", None)
            if clear is not None:
                clear()
            return
        stale = []
        try:
            deadline = time.monotonic() + self.P3
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                link.read_timeout = left
                try:
                    stale.append(link.read_byte())
                except LinkStopped:
                    raise
                except KLineTimeout:
                    continue
                deadline = time.monotonic() + self.P3
                if len(stale) >= self.DRAIN_MAX:
                    break
        finally:
            try:
                link.read_timeout = saved
            except Exception:
                pass
        if stale:
            self._log("Dropped before request: %s" % " ".join("%02X" % b for b in stale))

    def probe(self, service, body=b"", timeout=1.0):
        """Send one request and say what came back, without raising for a
        refusal or silence (kw1281test's ``Probe``). ``responsePending`` is
        followed as usual. Reads only what the caller asks: this method sends
        whatever service it is given, so a caller that probes a module it does
        not own must restrict the services itself (OVT Diag's explorer does)."""
        link = self.k
        request = bytes([service]) + bytes(body)
        saved = None
        try:
            saved = link.read_timeout
            link.read_timeout = timeout
        except Exception:
            saved = None
        try:
            msg = self.send_receive(service, body)
            return ProbeResult("positive", service, request, msg, None)
        except NegativeResponse as ex:
            return ProbeResult("negative", service, request, None, ex.nrc)
        except LinkStopped:
            raise
        except KLineTimeout:
            self._clear(link)
            return ProbeResult("none", service, request)
        except KLineError:
            self._clear(link)
            return ProbeResult("unexpected", service, request)
        finally:
            if saved is not None:
                try:
                    link.read_timeout = saved
                except Exception:
                    pass

    @staticmethod
    def _clear(link):
        clear = getattr(link, "clear_rx", None)
        if clear is not None:
            try:
                clear()
            except Exception:
                pass

    def send(self, service, body=b"", exclude_addresses=False, _then_read=False):
        frame = build_frame(service, body, exclude_addresses or self.addressless,
                            dest=self.controller)
        if self.drain_p3:
            self._drain_for_p3()
        else:
            time.sleep(self.P3)
        if self.fast:
            (_write_then_read(self.k) if _then_read else self.k.write_bytes)(frame)
            return
        self._stalled = None
        if self._emit(frame) and self.stall_retry:
            self._stalled = (frame, service)

    def _emit(self, frame):
        """Write one frame byte by byte with the P4 gaps; True when the host
        stalled between two of its bytes (the ECU may have dropped it).
        ``last_byte_gap`` keeps the longest time between two of its bytes
        going out, for diagnostics."""
        last = time.perf_counter()
        longest = 0.0
        for b in frame[:-1]:
            self.k.write_byte(b)
            _gap(self.P4)
            now = time.perf_counter()
            longest = max(longest, now - last)
            last = now
        # the last byte's own echo wait is not a gap in the frame: the ECU
        # already has all of it (and may have acted on it) -- only the gap
        # BEFORE that byte counts
        longest = max(longest, time.perf_counter() - last)
        self.last_byte_gap = longest
        self.k.write_byte(frame[-1])
        return longest > STALL_S

    def _dropped(self, msg, service):
        """Does this answer to a request sent with a stall show the ECU did
        not take it: addressing that is not the module's, or an NRC 0x13
        (incorrect length) to this service? (Any other answer, a positive
        one included, is taken as genuine: the EEPROM loader answers a
        request with another service's positive code.)"""
        if msg.src is not None and (msg.dest != TESTER or (
                not self.addressless and msg.src != self.controller)):
            return True
        return (msg.service == 0x7F and len(msg.body) >= 2
                and msg.body[0] == service and msg.body[1] == 0x13)

    def receive(self):
        """Read one message. After a request that went out with a host stall
        (``stall_retry``) the answer decides whether the ECU took it: only an
        answer that shows a dropped frame sends it again; silence, a positive
        answer or any other NRC means the ECU has it, and it is not resent."""
        pending, self._stalled = self._stalled, None
        if pending is None:
            return self._receive_message()
        frame, service = pending
        for attempt in range(STALL_RETRIES):
            msg = self._receive_message(partial_is_garbage=True)
            if msg is not None and not self._dropped(msg, service):
                return msg
            if attempt + 1 >= STALL_RETRIES:
                break
            # the ECU's receiver timed out on the broken frame; let it settle,
            # drop what it answered, and send the request again
            time.sleep(0.3)
            self.k.clear_rx()
            if not self._emit(frame):
                # this time it went out whole: whatever it answers is genuine
                return self._receive_message()
        if msg is None:
            raise KLineError("ECU kept answering garbage to service 0x%02X" % service)
        return msg

    def _receive_message(self, partial_is_garbage=False):
        """One message off the line. ``partial_is_garbage``: a frame that
        starts but does not complete is reported as None, not as a timeout."""
        fmt = self.k.read_byte()
        try:
            return self._receive_rest(fmt)
        except (KLineTimeout, KLineError):
            if partial_is_garbage:
                return None
            raise

    def _receive_rest(self, fmt):
        dest = src = length = None
        if fmt & 0x80:
            dest = self.k.read_byte()
            src = self.k.read_byte()
        if (fmt & 63) == 0:
            length = self.k.read_byte()
        body_len = (length if length is not None else (fmt & 63)) - 1
        service = self.k.read_byte()
        body = self.k.read(body_len) if body_len > 0 else b""
        self.k.read_byte()                              # checksum (not enforced)
        return Message(fmt, dest, src, length, service, body)

    def send_receive(self, service, body=b"", exclude_addresses=False,
                     accept_echo_reply=False):
        """Send a request and read the answer.  ``accept_echo_reply``: a
        positive answer to an addressless request that the echo drain of the
        write already swallowed (the cable dropped some echoed bytes, so the
        drain read the answer as echo) counts as the answer; returns None."""
        self.send(service, body, exclude_addresses, _then_read=True)
        if accept_echo_reply:
            echo = getattr(self.k, "last_echo", b"")
            pos = (service + 0x40) & 0xFF
            if (len(echo) < getattr(self.k, "last_sent", 0) and
                    echo.endswith(bytes([1, pos, (1 + pos) & 0xFF]))):
                return None
        msg = self.receive()
        pending = 0
        while True:
            if msg.src is not None:
                # asked with no address, the module still answers from its own
                if not self.addressless and msg.src != self.controller:
                    raise KLineError("Unexpected SrcAddress 0x%02X" % msg.src)
                if msg.dest != TESTER:
                    raise KLineError("Unexpected DestAddress 0x%02X" % msg.dest)
            if msg.service == 0x7F:
                if len(msg.body) >= 2 and msg.body[0] == service and msg.body[1] == NRC_PENDING:
                    pending += 1
                    if pending > MAX_PENDING:
                        raise KLineTimeout("KWP2000: ECU stayed in responsePending "
                                           "to service 0x%02X" % service)
                    check_stop(getattr(self, "is_stop", None))
                    msg = self.receive()
                    continue
                raise NegativeResponse(service, msg.body[1] if len(msg.body) > 1 else 0)
            if not msg.is_positive(service):
                raise KLineError("Unexpected response 0x%02X to service 0x%02X"
                                 % (msg.service, service))
            return msg


# ---------------------------------------------------------------- KW1281
BT_ACK = 0x09
BT_NAK = 0x0A
BT_END = 0x06

R6 = 0.002              # inter-byte delay
BLOCK_LEAD = 0.025
#: The KW1281 "fast timing" (live data): R6 at the 1 ms spec minimum
#: (SAE J2818 allows 1-50 ms) and no block lead-in -- the 25 ms lead is for
#: one picky cluster (4D0919035AJ); engine ECUs do not need it.
R6_FAST = 0.001
#: how many times one block may be read again from where the module started it over
RESTARTS_MAX = 3
#: a byte sent this many times later than the session's usual pace (and not
#: less than LATE_MIN_S) is taken as a stall that made the module drop the block
LATE_FACTOR = 4.0
LATE_MIN_S = 0.04
#: how many times a block is sent again, after the line has been quiet that long.
#: Short on purpose: a VDO cluster ends its session after about a second without
#: a block, and the wait for the complement that never came counts too.
LATE_RESENDS = 2
LATE_QUIET_S = 0.2
#: the wait for a complement while a block is sent with the late-byte guard on
#: (a module answers a byte within a few milliseconds)
COMPLEMENT_WAIT_S = 0.25


class KLineFraming(KLineError):
    """A KW1281 block that does not frame: a wrong counter or block end."""


def _restart_index(hist, start, expected):
    """Where in ``hist`` (``[byte, answered]`` pairs, ``start`` being where the
    block was taken to begin) the module started its block again: the last
    place the length byte shows up once more, followed by the counter the
    block carries or not yet read (a byte the module resent that is the last
    one read). None when it does not look like a restart."""
    if len(hist) - start < 2:
        return None
    first = hist[start][0]
    counter = expected
    if counter is None:
        counter = hist[start + 1][0]
    for j in range(len(hist) - 1, start, -1):
        if hist[j][0] == first and (j == len(hist) - 1 or hist[j + 1][0] == counter):
            return j
    return None


class Kw1281:
    """The KW1281 block dialog: connect (receive the identification blocks),
    blocks both ways, and a clean end (which flips an EDC15 into its KWP2000
    boot stub on the next slow-init)."""

    def __init__(self, link, log=None, fast=False, r6=None):
        self.k = link
        self._log = log or (lambda s: None)
        self._counter = None
        self._connected = False
        #: with ``fast``: the wait before answering a byte, instead of the
        #: R6_FAST formula (the VDO cluster's High speed answers at once: a
        #: genuine tool's whole exchange is faster than R6_FAST allows)
        self._r6_fixed = r6
        #: trims the inter-byte and block lead-in delays
        #: (always on for live data)
        self.fast = bool(fast)
        #: blocks the module started over because a complement came late
        #: (see :meth:`receive_block`)
        self.restarts = 0
        #: blocks sent again because a byte went out late (see :meth:`send_block`)
        self.late_sends = 0
        self._cycle = None              # the usual time between two bytes sent

    def _note(self, msg):
        try:
            self._log(msg)
        except Exception:
            pass

    @property
    def _r6(self):
        """The wait before answering a byte. Fast timing: R6 at its 1 ms
        minimum, less the line silence the link already waited before
        handing the byte over (its ``rx_settle_s``: the J2534 byte-stream
        link's P1_MAX), so it is not waited twice. Otherwise R6 as always."""
        if not self.fast:
            return R6
        if self._r6_fixed is not None:
            return self._r6_fixed
        return max(0.0, R6_FAST - float(getattr(self.k, "rx_settle_s", 0.0) or 0.0))

    def connect(self):
        """Receive the ECU's identification blocks (ACKing each) until it
        sends an ACK/NAK. Returns the list of raw blocks."""
        self._connected = True
        return self._receive_blocks()

    def end_communication(self):
        if self._connected:
            self.send_block([BT_END])
            self._connected = False

    # ---- blocks ----
    def send_block(self, payload):
        """Send one block, each byte answered by the module with its
        complement.

        A byte that goes out late (a stall of the host or its USB path; the
        module gives a byte about 50 ms more than its normal pace) makes the
        module drop the block: what follows it reads as the start of another,
        and the answer is nothing, a wrong block or, worse, the answer to a
        different request. Every byte's gap to the one before is therefore
        held against this session's own pace (:attr:`_cycle`); one that is
        several times it ends the block here, the line goes quiet for the
        module to give up what it has, and the whole block is sent again
        with the same counter -- safe because a block the module did not
        receive to its end is never carried out. A complement that does
        not match, the same thing seen from the other side, is treated
        likewise. :attr:`late_sends` counts them."""
        payload = bytearray(payload)
        if not self.fast:
            time.sleep(BLOCK_LEAD)
        counter = self._counter
        for attempt in range(LATE_RESENDS + 1):
            guard = attempt < LATE_RESENDS
            block = bytearray([len(payload) + 2, counter & 0xFF]) + payload
            why = self._send_once(block, guard)
            if why is None:
                break
            self.late_sends += 1
            self._note("KW1281: block 0x%02X did not go out in step (%s); sending it again"
                       % (payload[0] if payload else 0, why))
            time.sleep(LATE_QUIET_S)
            self.k.clear_rx()
        self._counter = (counter + 1) & 0xFF

    def _send_once(self, block, guard):
        """The bytes of ``block``, then its end. With ``guard``, why the block
        was given up (a byte late, a complement missing or wrong) -- its end is
        then not sent -- and None when it went out."""
        r6 = self._r6
        _pause(r6)
        put = _write_then_read(self.k)
        last = time.monotonic()
        first = True
        # a module that dropped the block does not answer its next byte: with the
        # link's own wait (8 s) that would be a long time to find out
        wait = getattr(self.k, "read_timeout", None) if guard else None
        if isinstance(wait, (int, float)) and wait > COMPLEMENT_WAIT_S:
            self.k.read_timeout = COMPLEMENT_WAIT_S
        else:
            wait = None
        try:
            for b in block:
                put(bytes([b]))                         # with its complement's read
                self.k.read_complement(b)
                now = time.monotonic()
                if not first and guard and self._is_late(now - last):
                    return "a byte went out late"
                if not first:
                    self._learn_cycle(now - last)
                first = False
                last = now
                _pause(r6)
            if guard and self._is_late(time.monotonic() - last - r6):
                return "a byte went out late"
        except LinkStopped:
            raise
        except KLineError as ex:
            if not guard:
                raise
            return str(ex)
        finally:
            if wait is not None:
                self.k.read_timeout = wait
        self.k.write_byte(0x03)                         # block end, not ACKed
        return None

    def _is_late(self, gap):
        c = self._cycle
        return c is not None and gap > max(LATE_MIN_S, LATE_FACTOR * c)

    def _learn_cycle(self, gap):
        """The pace of this session's bytes: a running average, one gap
        counting for at most twice it, so a stall cannot move it far."""
        c = self._cycle
        self._cycle = gap if c is None else 0.9 * c + 0.1 * min(gap, 2 * c)

    def _receive_blocks(self):
        blocks = []
        while True:
            blk = self.receive_block()
            blocks.append(blk)
            if blk[2] in (BT_ACK, BT_NAK):
                break
            self.send_block([BT_ACK])
        return blocks

    def _read_and_ack(self):
        b = self.k.read_byte()
        _pause(self._r6)
        _write_then_read(self.k)(bytes([(~b) & 0xFF]))  # a read always follows
        return b

    def _read_and_ack_first(self, count=0):
        if count > 5:
            raise KLineError("KW1281: cannot sync (repeated 0x55)")
        b = self.k.read_byte()
        if b == 0x55:                                   # sync repeated: re-do keyword ack
            self.k.read_byte()
            msb = self.k.read_byte()
            time.sleep(0.025)
            _write_then_read(self.k)(bytes([(~msb) & 0xFF]))
            return self._read_and_ack_first(count + 1)
        _pause(self._r6)
        _write_then_read(self.k)(bytes([(~b) & 0xFF]))
        return b

    def receive_block(self):
        """One block from the module, each byte but the last answered with its
        complement.

        A complement that reaches the module late (about 50 ms: a stall of
        the host or its USB path, which a K-line interface behind a busy
        USB stack does have now and then) makes the module drop the byte it
        was on and send the block again from its length byte, waiting for the
        complement of each in turn. Read as one block, the bytes then fail the
        framing checks (a block end that is not 0x03, a wrong counter) and the
        session used to end there. The bytes read so far are therefore kept;
        when the block does not frame, the last place a block starts again
        (the length byte followed by this block's counter) is looked for and
        the block read from there, the bytes already read standing for what
        the module resent -- the one it was waiting on gets its complement at
        once. :attr:`restarts` counts these."""
        expected = self._counter
        hist: List[list] = []                  # [byte, answered] in the order read
        start = 0
        for _ in range(RESTARTS_MAX + 1):
            try:
                return self._read_block(hist, start, expected)
            except KLineFraming as ex:
                self._counter = expected
                j = _restart_index(hist, start, expected)
                if j is None or j == start:
                    raise
                self.restarts += 1
                self._note("KW1281: the module started its block again at byte %d of %d read "
                           "(%s); reading it from there" % (j, len(hist), ex))
                start = j
        raise KLineFraming("KW1281: the module kept restarting its block")

    def _read_block(self, hist, start, expected):
        pos = start

        def take(answer=True):
            nonlocal pos
            if pos < len(hist):                  # read before, in the attempt that did not frame
                item = hist[pos]
                pos += 1
                if answer and not item[1]:       # taken for the end of the block then: it was not answered
                    _pause(self._r6)
                    _write_then_read(self.k)(bytes([(~item[0]) & 0xFF]))
                    item[1] = True
                return item[0]
            if answer and not hist:              # the first byte of a block: the sync-aware read
                b = self._read_and_ack_first()
            elif answer:
                b = self._read_and_ack()
            else:
                b = self.k.read_byte()
            hist.append([b, answer])
            pos += 1
            return b

        self._counter = expected
        length = take()
        counter = take()
        if self._counter is None:
            self._counter = counter
        elif counter != self._counter:
            raise KLineFraming("KW1281: block counter 0x%02X, expected 0x%02X"
                               % (counter, self._counter))
        self._counter = (self._counter + 1) & 0xFF
        title = take()
        data = bytearray()
        for _ in range(max(0, length - 3)):
            data.append(take())
        end = take(False)
        if end != 0x03:
            raise KLineFraming("KW1281: block end 0x%02X, expected 0x03" % end)
        return bytes([length, counter, title]) + bytes(data)
