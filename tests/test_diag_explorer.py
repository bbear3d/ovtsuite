# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The module explorer: read-only probing. The whitelist is what protects a module
the explorer does not know -- nothing but a read service is ever sent, whatever
the caller asks -- and the sweeps are checked against simulated modules."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import pytest  # noqa: E402

import mock_kline_module as M  # noqa: E402
from ovtsuite.diag import defs as D  # noqa: E402
from ovtsuite.diag import explorer as E  # noqa: E402
from ovtsuite.diag import link as L  # noqa: E402
from ovtsuite.diag import session as S  # noqa: E402
from ovtsuite.flash import kwp as K  # noqa: E402

RES = D.Resolver(D.load_packs([D.bundled_dir()], "bundled"))


@pytest.fixture
def clock(monkeypatch):
    c = M.FakeClock()
    ft = M.FakeTime(c)
    monkeypatch.setattr(K, "time", ft)
    monkeypatch.setattr(S, "time", ft)
    return c


def _module(clock, **kw):
    p = dict(M.PERSONALITIES["mk60_abs"], needs_session=False, **kw)
    link, mod, _ = M.make_link(p, clock)
    sess = S.ModuleSession(L.Link(link, [], "kline"), RES.module_address("03"), resolver=RES)
    sess.connect()
    return sess, link, mod


# ---------------------------------------------------------------- the whitelist
def test_only_read_services_pass_the_check():
    for service, (_name, lens) in E.READ_SERVICES.items():
        E.check_read_only(service, bytes(lens[0]))               # the right shape passes
        with pytest.raises(E.NotReadOnly):
            E.check_read_only(service, bytes(lens[0] + 5))        # a wrong shape does not
    assert set(E.READ_SERVICES) == {0x1A, 0x21, 0x22, 0x18, 0x13, 0x17, 0x3E}
    for service in range(0x100):
        if service not in E.READ_SERVICES:
            with pytest.raises(E.NotReadOnly):
                E.check_read_only(service, b"\x00")


def test_the_services_that_can_reset_clear_actuate_or_write_are_refused():
    for service in (0x10, 0x11, 0x14, 0x27, 0x2E, 0x30, 0x31, 0x3B, 0x3D):
        assert service in E.NEVER_SENT
        with pytest.raises(E.NotReadOnly):
            E.check_read_only(service, b"")
        with pytest.raises(E.NotReadOnly):
            E.check_read_only(service, b"\x01\x02\x03")
    # also the other writes and transfers
    for service in (0x34, 0x35, 0x36, 0x37, 0x38, 0x39, 0x3A, 0x2C, 0x2A, 0x20, 0x82, 0x83):
        with pytest.raises(E.NotReadOnly):
            E.check_read_only(service, b"\x00")


def test_nothing_reaches_the_wire_for_a_refused_request(clock):
    sess, link, mod, = _module(clock)
    n = len(mod.seen)
    for service in (0x2E, 0x11, 0x14, 0x27, 0x30, 0x31, 0x3B, 0x3D):
        with pytest.raises(E.NotReadOnly):
            E.read_probe(sess.kwp, service, b"\x01")
    assert len(mod.seen) == n and not hasattr(mod, "forbidden_seen")


def test_a_full_exploration_sends_read_services_only(clock):
    sess, link, mod = _module(clock, local_ids={1, 2, 3, 0x10}, dids={0xF187: b"1K0907379", 0xF190: b"WVWZZZ1KZ6W000000"},
                              ident={0x9B: M.IDENT, 0x94: b"4D0920900"})
    start = len(mod.seen)
    sess.explorer().run_all()
    sent = {s[3] for s in mod.seen[start:]}
    assert sent <= set(E.READ_SERVICES)
    assert not hasattr(mod, "forbidden_seen")
    assert not (sent & set(E.NEVER_SENT))


# ------------------------------------------------------------------- the sweeps
def test_ident_options_find_what_the_module_serves(clock):
    sess, link, mod = _module(clock, ident={0x9B: M.IDENT, 0x94: b"4D0920900A  KOMBI"})
    rows = []
    ex = sess.explorer(on_row=rows.append)
    assert ex.ident_options() == [0x94, 0x9B]
    assert [r.label for r in rows] == ["1A 94", "1A 9B"]
    assert "KOMBI" in rows[0].text and rows[1].outcome == "positive"
    assert ex.asked == 32                                   # 0x80..0x9F, once each


def test_local_ids_sweep_lists_the_groups_it_serves_and_hides_the_absent(clock):
    sess, link, mod = _module(clock, local_ids={1, 2, 3, 0x10, 0xFE})
    ex = sess.explorer()
    assert ex.local_ids() == [1, 2, 3, 0x10, 0xFE]
    assert ex.asked == 256
    assert all(r.kind == "local_id" for r in ex.rows)


def test_data_ids_read_text_identifiers(clock):
    sess, link, mod = _module(clock, dids={0xF187: b"1K0907379X", 0xF190: b"WVWZZZ1KZ6W000000"})
    ex = sess.explorer()
    assert ex.data_ids() == [0xF187, 0xF190]
    assert [r.text for r in ex.rows] == ["1K0907379X", "WVWZZZ1KZ6W000000"]


def test_fault_forms_and_service_support(clock):
    sess, link, mod = _module(clock, dtc_forms=(0x02,))
    ex = sess.explorer()
    forms = ex.fault_forms()
    assert "18 02 FF 00" in forms and "18 00 FF 00" not in forms and "13 FF 00" in forms
    sup = ex.services()
    assert sup[0x3E] == "positive" and sup[0x1A] == "positive"
    assert sup[0x22] == "not supported"                     # this module has no 22
    assert {r.key for r in ex.rows if r.kind == "service" and r.text == "supported"} >= {0x3E, 0x1A, 0x21}


def test_a_session_required_module_shows_what_it_refuses_rather_than_hiding_it(clock):
    p = dict(M.PERSONALITIES["mk60_abs"], sessions=(), needs_session=True, local_ids={1})
    link, mod, _ = M.make_link(p, clock)
    sess = S.ModuleSession(L.Link(link, [], "kline"), RES.module_address("03"), resolver=RES)
    sess.connect()                                          # refuses every session: stays in the default one
    ex = sess.explorer()
    ex.local_ids(0, 3)
    refused = [r for r in ex.rows if r.kind == "local_id"]
    assert refused and all(r.outcome == "negative" and r.nrc == 0x22 and "NRC 0x22" in r.detail for r in refused)


def test_a_silent_module_ends_the_sweep_after_three_requests(clock):
    sess, link, mod = _module(clock)
    sess.kwp.controller = 0x29                              # nobody answers there
    ex = sess.explorer()
    assert ex.local_ids() == [] and ex.asked == E.MAX_SILENT
    assert ex.rows[-1].kind == "note" and "unanswered" in ex.rows[-1].text


def test_a_stop_request_ends_a_sweep(clock):
    sess, link, mod = _module(clock)
    calls = {"n": 0}

    def stop():
        calls["n"] += 1
        return calls["n"] > 5

    ex = sess.explorer(is_stop=stop)
    ex.local_ids()
    assert ex.stopped and ex.asked == 5
    assert ex.rows[-1].text == "the sweep was stopped"


def test_the_explorer_needs_a_kwp2000_session():
    link, mod, _ = M.make_link(M.PERSONALITIES["mk60_abs"], M.FakeClock())
    sess = S.ModuleSession(L.Link(link, [], "kline"), RES.module_address("03"))
    with pytest.raises(S.NotSupported):
        sess.explorer()


# ------------------------------------------------------------- what is kept
def test_caps_go_to_the_profile(clock):
    sess, link, mod = _module(clock, local_ids={1, 2}, dids={0xF187: b"X"})
    ex = sess.explorer()
    caps = ex.run_all()
    assert caps["local_ids"] == [1, 2] and caps["dids"] == [0xF187] and caps["ident_options"] == [0x9B]
    assert "18 02 FF 00" in caps["dtc_forms"] and 0x3E in caps["services"]
    assert sess.keep_caps(ex.rows) == caps
    assert sess.profile()["caps"] == caps
    from ovtsuite.diag import learned as LN
    assert LN.clean_profile({"caps": caps})["caps"] == caps
    assert LN.clean_profile({"caps": {}}) == {}


def test_caps_survive_the_local_pack(tmp_path, monkeypatch, clock):
    from ovtsuite.diag import learned as LN
    monkeypatch.setattr(LN, "user_dir", lambda: str(tmp_path))
    sess, link, mod = _module(clock, local_ids={7}, dids={0xF187: b"X"})
    ex = sess.explorer()
    ex.run_all()
    sess.keep_caps(ex.rows)
    LN.record_kline_link("03", sess.profile(), baud=sess.baud, name="ABS")
    res = D.Resolver(D.load_packs([D.bundled_dir()], "bundled") + D.load_packs([str(tmp_path)], "user"))
    assert res.module_address("03")["kwp_profile"]["caps"]["local_ids"] == [7]
    assert D.validate_pack(D.load_packs([str(tmp_path)], "user")[0]).ok
