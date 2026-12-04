# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""A request that went out with a host stall in it is sent again only when the
ECU's answer shows it dropped the frame -- never when it took it, so an erase
or a routine start cannot run twice."""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from ovtsuite.flash import kwp as K
from ovtsuite.flash.transport import KLineTimeout

_REAL_SLEEP = time.sleep


def _reply(service, *body):
    return bytes([len(body) + 1, service, *body, 0])


def _nrc(service, nrc):
    return _reply(0x7F, service, nrc)


class _Link:
    """Scripted ECU: one canned answer per complete transmission of a request
    (addressless frames: ``fmt service body... ck``). With ``stall_first`` the
    first transmission (every one with ``stall_all``) has a 50 ms hole in it,
    the host's stall."""
    read_timeout = 0.1

    def __init__(self, answers, stall_first=True, stall_all=False):
        self.answers = list(answers)
        self.stall_first, self.stall_all = stall_first, stall_all
        self.sent = []
        self._cur = bytearray()
        self._rx = bytearray()

    def write_byte(self, b):
        if ((self.stall_first and not self.sent) or self.stall_all) and len(self._cur) == 1:
            _REAL_SLEEP(0.05)
        self._cur.append(b)
        if len(self._cur) == (self._cur[0] & 63) + 2:
            self.sent.append(bytes(self._cur))
            self._cur = bytearray()
            self._rx += self.answers.pop(0) if self.answers else b""

    def clear_rx(self):
        self._rx.clear()

    def read_byte(self):
        if not self._rx:
            raise KLineTimeout("no answer")
        return self._rx.pop(0)

    def read(self, n):
        return bytes(self.read_byte() for _ in range(n))


@pytest.fixture(autouse=True)
def _no_waits(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)


def _kwp(link, retry=True):
    k = K.Kwp2000(link)
    k.P3 = k.P4 = 0
    k.stall_retry = retry
    return k


def _go(link, retry=True, service=0x31):
    return _kwp(link, retry).send_receive(service, b"\x02", exclude_addresses=True)


def test_a_stalled_request_the_ecu_took_is_not_sent_again():
    link = _Link([_reply(0x71, 0x02)])
    assert _go(link).is_positive(0x31)
    assert len(link.sent) == 1


def test_a_stalled_request_the_ecu_never_answers_is_not_sent_again():
    link = _Link([b""])
    with pytest.raises(KLineTimeout):
        _go(link)
    assert len(link.sent) == 1


def test_a_stalled_request_answered_with_another_nrc_is_not_sent_again():
    link = _Link([_nrc(0x31, 0x22)])
    with pytest.raises(K.NegativeResponse):
        _go(link)
    assert len(link.sent) == 1


def test_a_stalled_request_answered_incorrect_length_is_sent_again():
    link = _Link([_nrc(0x31, 0x13), _reply(0x71, 0x02)])
    assert _go(link).is_positive(0x31)
    assert len(link.sent) == 2


def test_a_stalled_request_answered_with_half_a_frame_is_sent_again():
    link = _Link([bytes([0x05, 0x7F]), _reply(0x71, 0x02)])
    assert _go(link).is_positive(0x31)
    assert len(link.sent) == 2


def test_the_resend_gives_up_after_the_retries():
    link = _Link([_nrc(0x31, 0x13)] * 3, stall_all=True)
    with pytest.raises(K.NegativeResponse):
        _go(link)
    assert len(link.sent) == K.STALL_RETRIES


def test_an_nrc_to_a_request_without_a_stall_is_an_answer():
    link = _Link([_nrc(0x31, 0x13)], stall_first=False)
    with pytest.raises(K.NegativeResponse):
        _go(link)
    assert len(link.sent) == 1


def test_without_stall_retry_nothing_is_sent_again():
    link = _Link([_nrc(0x31, 0x13)])
    with pytest.raises(K.NegativeResponse):
        _go(link, retry=False)
    assert len(link.sent) == 1


def test_a_caller_that_reads_the_answer_itself_gets_the_same_rule():
    link = _Link([_nrc(0xA9, 0x13), _reply(0x76)])
    k = _kwp(link)
    k.send(0xA9, b"\x02", exclude_addresses=True)
    assert k.receive().service == 0x76
    assert len(link.sent) == 2
