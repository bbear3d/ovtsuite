# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The K-line links keep what an init returns beyond the keyword integer: the
raw key bytes (``last_keybytes``) and, after a fast init, the header of the
StartCommunication reply (``last_start_reply`` = ``(format, target, source)``,
the source being the module's own address). The capture is additive: every
return value -- including the 0x2000 floor of an undecodable keyword -- is
what it was."""
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

from ovtsuite.flash import kline_j2534 as KJ  # noqa: E402
from ovtsuite.flash import kline_j2534_raw as KR  # noqa: E402
from ovtsuite.flash import remote as R  # noqa: E402
from ovtsuite.flash import transport as T  # noqa: E402

# a serial fast init's burst: our echo (81 10 F1 81 03) then the module's reply
EDC16_BURST = bytes.fromhex("81 10 F1 81 03   83 F1 10 C1 EF 8F C3")
ECHO = bytes.fromhex("81 10 F1 81 03")


# ------------------------------------------------------------------ helper
def test_parse_start_reply_forms():
    f = T.parse_start_reply
    buf = EDC16_BURST
    assert f(buf, buf.index(0xC1)) == (0x83, 0xF1, 0x10)
    # the form with no address bytes: format byte 03, then C1
    assert f(bytes.fromhex("03 C1 EF 8F AB"), 1) == (0x03, None, None)
    assert f(bytes.fromhex("C1 EF 8F"), 0) is None               # clipped: no header before it
    assert f(bytes.fromhex("10 F1 C1 EF 8F"), 2) is None


# ------------------------------------------------------------ the serial KLine
def _serial(monkeypatch):
    k = T.KLine.__new__(T.KLine)
    k._timeout = 8.0
    k._trace = None
    k.port = types.SimpleNamespace(timeout=8.0, baudrate=10400)
    k.last_sync = -1
    k.last_init = None
    k.fast_target = 0x10
    k.last_keybytes = None
    k.last_start_reply = None
    for name in ("set_break", "clear_rx", "write_raw", "set_baud"):
        setattr(k, name, lambda *a, **kw: None)
    k._tinit_low_pulse = lambda: __import__("time").perf_counter() - 1.0     # Twup already passed
    monkeypatch.setattr(T.time, "sleep", lambda s: None)
    return k


def test_class_defaults_are_none():
    for cls in (T.KLine, KJ.J2534KLine, KR.J2534RawKLine, R.RemoteKLine):
        assert cls.last_keybytes is None and cls.last_start_reply is None


def test_serial_fast_init_keeps_keybytes_and_reply_header(monkeypatch):
    k = _serial(monkeypatch)
    k._read_burst = lambda *a, **kw: EDC16_BURST
    assert k._fast_init(0x01) == 2031                        # the return value is as before
    assert k.last_keybytes == bytes([0xEF, 0x8F])
    assert k.last_start_reply == (0x83, 0xF1, 0x10)          # the source is the EDC16's 0x10


def test_serial_fast_init_floor_and_failure_are_unchanged(monkeypatch):
    k = _serial(monkeypatch)
    # KW 1281 (01 8A) in a fast-init reply: below 2000, so the floor 0x2000 as before
    k._read_burst = lambda *a, **kw: ECHO + bytes.fromhex("83 F1 10 C1 01 8A 00")
    assert k._fast_init(0x01) == 0x2000
    assert k.last_keybytes == bytes([0x01, 0x8A])            # but the real key bytes are kept
    # no C1: raises as before and keeps nothing new
    k = _serial(monkeypatch)
    k._read_burst = lambda *a, **kw: ECHO
    with pytest.raises(T.KLineError):
        k._fast_init(0x01)
    assert k.last_keybytes is None and k.last_start_reply is None


def test_serial_5baud_init_keeps_keybytes(monkeypatch):
    k = _serial(monkeypatch)
    seq = iter([0x55, 0xEF, 0x8F])
    k.read_byte = lambda: next(seq)
    k._bitbang_5baud = lambda *a, **kw: None
    written = []
    k.write_byte = written.append
    k.read_complement = lambda b: None
    assert k._wake_up_once(0x01, False) == 2031
    assert k.last_keybytes == bytes([0xEF, 0x8F]) and k.last_start_reply is None
    assert written == [(~0x8F) & 0xFF]                        # the complement of key byte 2, as before


# ------------------------------------------------------------- J2534 links
def test_j2534_fast_reply_keeps_keybytes_and_header():
    k = KJ.J2534KLine(None)
    k._note_fast_reply(EDC16_BURST)
    assert k.last_keybytes == bytes([0xEF, 0x8F])
    assert k.last_start_reply == (0x83, 0xF1, 0x10)
    k._note_fast_reply(bytes.fromhex("EF 8F"))                # a device that hands over just the key bytes
    assert k.last_keybytes == bytes([0xEF, 0x8F]) and k.last_start_reply is None
    k._note_fast_reply(b"")
    assert k.last_keybytes is None


def test_j2534_slow_reply_keeps_keybytes_with_or_without_sync():
    k = KJ.J2534KLine(None)
    k._note_slow_reply(bytes([0x6B, 0x8F]))
    assert k.last_keybytes == bytes([0x6B, 0x8F])
    k._note_slow_reply(bytes([0x55, 0xEF, 0x8F]))
    assert k.last_keybytes == bytes([0xEF, 0x8F])
    k._note_slow_reply(bytes([0x55]))
    assert k.last_keybytes is None
    # and the version helpers it sits beside are untouched
    assert KJ._version_from_keybytes(bytes([0x55, 0xEF, 0x8F])) == 2031
    assert KJ._version_from_keyword(bytes.fromhex("81 10 F1 81 03 83 F1 10 C1 EF 8F C3")) == 2031
    assert KJ._version_from_keyword(b"\x00") == 0x2000        # the floor


def test_j2534_raw_5baud_init_keeps_keybytes():
    class Ch:
        def clear_rx(self):
            pass

        def five_baud_init(self, addr):
            return bytes([0x01, 0x8A])                         # KW 1281: no complement read

    k = KR.J2534RawKLine.__new__(KR.J2534RawKLine)          # no device: only the init path runs
    k._ch = Ch()
    k._rx = bytearray()
    k._held = None
    k._trace = None
    k._log = lambda s: None
    k.five_baud_mod_ok = True
    import time as _t
    orig = _t.sleep
    _t.sleep = lambda s: None
    try:
        assert k._wake_up_once(0x17) == 1281
    finally:
        _t.sleep = orig
    assert k.last_keybytes == bytes([0x01, 0x8A]) and k.last_start_reply is None


def test_remote_keeps_the_keybytes_and_returns_the_keyword():
    class Client:
        def call(self, op, **kw):
            return {"keyword": "ef8f"}

    k = R.RemoteKLine(Client(), prefer_fast_init=True)
    assert k.wake_up() == 2031
    assert k.last_keybytes == bytes([0xEF, 0x8F])

    class Silent:
        def call(self, op, **kw):
            return {}

    k = R.RemoteKLine(Silent(), prefer_fast_init=False)
    assert k.wake_up() == 0 and k.last_keybytes is None        # as before: no keyword is 0
