# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The BDM-100's CPU-side checksum and the flasher's BDM jobs, against a simulated ECU."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from test_bdm100_write import ChipSim, _image, _noop  # noqa: E402

from ovtsuite import mpc  # noqa: E402
from ovtsuite.flash import bdm100 as B  # noqa: E402
from ovtsuite.flash import bdm100_devices as D  # noqa: E402
from ovtsuite.flash import bdm100_job as J  # noqa: E402
from ovtsuite.flash import bdm100_sum as S  # noqa: E402
from ovtsuite.flash import bdm100_write as W  # noqa: E402


def _bdm(sim):
    bdm = B.Bdm(sim)
    bdm.settle = 0
    return bdm


def _streams(sim):
    """How many 4 KB streams (the normal read) the host asked for."""
    return sum(1 for kind, data in sim.log if kind == "OUT" and data == b"\xa5")


# ------------------------------------------------------------- the checksum

def test_the_routine_is_the_one_that_was_checked_on_hardware():
    assert B.SUM_ROUTINE[0] == 0x7C8903A6 and B.SUM_ROUTINE[-1] == 0x7FE00008
    assert B.sum_words(bytes(range(64))) == (3790733840, 33423870)      # as the ECU computed it


def test_cpu_sum_matches_the_data_in_the_external_flash():
    ext = _image(W.EXT_SIZE, 11)
    sim = ChipSim(ext=ext)
    bdm = _bdm(sim)
    assert S.cpu_sum(bdm, W.EXT_BASE + 0x10000, 0x10000) == B.sum_words(ext[0x10000:0x20000])
    assert S.cpu_sum(bdm, W.EXT_BASE, 16) == B.sum_words(ext[:16])
    assert _streams(sim) == 0                               # nothing was read through the port


def test_cpu_sum_works_on_the_internal_flash_and_the_u34():
    internal = _image(0x80000, 12)
    sim = ChipSim(internal=internal)
    assert S.cpu_sum(_bdm(sim), 0x30000, 0x10000) == B.sum_words(internal[0x30000:0x40000])
    ext = _image(W.EXT_SIZE, 13)
    sim = ChipSim(ext=ext, u34=True)
    assert S.cpu_sum(_bdm(sim), 0, W.EXT_SIZE) == B.sum_words(ext)


def test_cpu_sum_puts_the_ram_back_when_the_session_closes():
    sim = ChipSim()
    sim.ram[B.SUM_RAM] = 0x12345678
    bdm = _bdm(sim)
    S.cpu_sum(bdm, W.EXT_BASE, 16)
    assert sim.ram[B.SUM_RAM] == B.SUM_ROUTINE[0]
    bdm.started = True
    bdm.close()
    assert sim.ram[B.SUM_RAM] == 0x12345678


def test_cpu_sum_sets_the_debug_enable_register_so_the_trap_returns():
    sim = ChipSim()
    S.cpu_sum(_bdm(sim), W.EXT_BASE, 16)
    assert sim.sprs[149] == B.SUM_DER and sim.rfi_count == 1


def test_a_cpu_that_does_not_come_back_falls_back_to_reading(monkeypatch):
    monkeypatch.setattr(S, "TIMEOUT_BASE", 0.05)
    ext = _image(W.EXT_SIZE, 14)
    sim = ChipSim(ext=ext)
    sim.hang_on_rfi = True
    bdm = _bdm(sim)
    events = []
    got = S.range_sum(bdm, W.EXT_BASE, 0x2000,
                      lambda: bdm.read_flash(W.EXT_BASE, 0x2000, W.EXT_BASE),
                      lambda kind, **i: events.append(kind))
    assert got == B.sum_words(ext[:0x2000])
    assert bdm.cpu_sum is False and events == ["sum_unavailable"]
    assert not sim.running                                  # the session was restarted
    # and it is not asked again
    sim.rfi_count = 0
    S.range_sum(bdm, W.EXT_BASE, 0x2000, lambda: bdm.read_flash(W.EXT_BASE, 0x2000, W.EXT_BASE))
    assert sim.rfi_count == 0


# ------------------------------------------------------------ the writers

def test_a_matching_flash_is_checked_without_reading_it():
    ext = _image(W.EXT_SIZE, 15)
    sim = ChipSim(ext=ext)
    res = W.ext_write(_bdm(sim), ext, erase_wait=_noop)
    assert res["changed"] == [] and _streams(sim) == 0
    assert sim.ext_erased == []


def test_a_differing_block_is_found_written_and_checked_by_checksum():
    want = bytearray(_image(W.EXT_SIZE, 16))
    cur = bytearray(want)
    cur[0x30000 + 9] ^= 0xFF
    sim = ChipSim(ext=cur)
    res = W.ext_write(_bdm(sim), bytes(want), erase_wait=_noop)
    assert bytes(sim.ext) == bytes(want) and res["changed"] == [0x30000]
    assert _streams(sim) == 0


def test_a_span_limits_the_blocks_looked_at():
    want = bytearray(_image(W.EXT_SIZE, 17))
    cur = bytearray(want)
    cur[0x50000] ^= 1                                       # program area
    cur[0x1A0000] ^= 1                                      # calibration
    sim = ChipSim(ext=cur)
    bdm = _bdm(sim)
    plan = W.ext_plan(bdm, bytes(want), span=(0x180000, 0x200000))
    assert [off for _n, off, _s in plan["blocks"]] == [0x1A0000]
    res = W.ext_apply(bdm, bytes(want), plan, erase_wait=_noop)
    assert res["changed"] == [0x1A0000] and sim.ext[0x50000] != want[0x50000]


def test_a_plan_can_be_asked_for_several_spans():
    want = bytearray(_image(W.EXT_SIZE, 18))
    cur = bytearray(want)
    for off in (0x20000, 0x50000, 0x1A0000):
        cur[off] ^= 1
    plan = W.ext_plan(_bdm(ChipSim(ext=cur)), bytes(want), span=[(0x0, 0x40000), (0x180000, 0x200000)])
    assert [off for _n, off, _s in plan["blocks"]] == [0x20000, 0x1A0000]


def test_stop_between_blocks_leaves_the_rest_alone():
    want = bytearray(_image(W.EXT_SIZE, 19))
    cur = bytearray(want)
    cur[0x20000] ^= 1
    cur[0x30000] ^= 1
    sim = ChipSim(ext=cur)
    bdm = _bdm(sim)
    plan = W.ext_plan(bdm, bytes(want))
    calls = []

    def stop():
        calls.append(1)
        return len(calls) > 1                               # after the first block
    with pytest.raises(B.BdmStopped):
        W.ext_apply(bdm, bytes(want), plan, erase_wait=_noop, stop=stop)
    assert sim.ext_erased == [0x20000]


def test_stop_while_planning_changes_nothing():
    sim = ChipSim(ext=_image(W.EXT_SIZE, 20))
    with pytest.raises(B.BdmStopped):
        W.ext_plan(_bdm(sim), _image(W.EXT_SIZE, 21), stop=lambda: True)
    assert sim.ext_erased == []


def test_a_plan_says_what_it_will_write():
    want = bytearray(_image(W.EXT_SIZE, 22))
    cur = bytearray(want)
    cur[0x10000] ^= 1
    seen = []
    W.ext_plan(_bdm(ChipSim(ext=cur)), bytes(want), events=lambda k, **i: seen.append((k, i)))
    plans = [i for k, i in seen if k == "plan"]
    assert plans == [{"part": "ext", "work": [(0x10000, 0x10000)]}]
    assert sum(1 for k, _i in seen if k == "test") == 39


def test_force_does_not_check_anything():
    sim = ChipSim(ext=_image(W.EXT_SIZE, 23))
    plan = W.ext_plan(_bdm(sim), bytes(sim.ext), force=True)
    assert len(plan["blocks"]) == 39 and sim.rfi_count == 0


# ----------------------------------------------------------------- the jobs

def _u31(**kw):
    sim = ChipSim(**kw)
    return sim, J.Session(link_factory=lambda: sim, settle=0)


def test_session_identifies_the_ecu_and_check_keeps_it():
    sim, sess = _u31()
    t = sess.open()
    assert t.name == "EDC16U31" and sess.is_open
    assert sess.check() is t
    sess.close()
    assert not sess.is_open


def test_session_identifies_a_u34():
    sim, sess = _u31(u34=True)
    assert sess.open().name == "EDC16U34"


def test_session_refuses_a_flash_that_answers_wrongly():
    sim, sess = _u31()
    sim.flash_id = 0x1234
    with pytest.raises(B.BdmError):
        sess.open()
    assert not sess.is_open


def test_session_reconnects_when_the_ecu_stopped_answering():
    sim, sess = _u31()
    sess.open()
    sess.bdm.link = type("Dead", (), {"write": lambda s, d: (_ for _ in ()).throw(B.BdmError("gone")),
                                      "read": lambda *a, **k: b"", "flush_input": lambda s: None,
                                      "close": lambda s: None})()
    msgs = []
    sess.check(msgs.append)
    assert sess.is_open and any("connecting again" in m for m in msgs)


def test_which_blocks_each_ecu_has():
    u31 = J.available(B.TARGETS[0x36200000])
    u34 = J.available(B.TARGETS[0x35300000])
    assert all(u31.values())
    assert u34 == {"boot": True, "program": True, "cal": True, "mpc": False, "config": False, "eeprom": True}


def test_spans_join_neighbours():
    assert J.spans_for(["cal"]) == [(0x180000, 0x200000)]
    assert J.spans_for(["boot", "program", "cal"]) == [(0, 0x200000)]
    assert J.spans_for(["boot", "cal"]) == [(0, 0x40000), (0x180000, 0x200000)]
    assert J.spans_for(["mpc", "eeprom"]) == []


def test_reading_calibration_gives_a_2mb_image_with_only_the_calibration():
    ext = _image(W.EXT_SIZE, 24)
    sim, sess = _u31(ext=ext)
    t = sess.open()
    pct = []
    res = J.read_blocks(sess.bdm, t, ["cal"], progress=pct.append)
    assert len(res["external"]) == W.EXT_SIZE
    assert res["external"][0x180000:] == ext[0x180000:]
    assert res["external"][:0x180000] == bytes([0xFF]) * 0x180000
    assert pct and pct[-1] >= 90 and pct == sorted(pct)
    assert res["moved"] == 0x80000                      # not the 2 MB the image is padded to


def test_reading_everything_gives_the_internal_image_with_its_row_and_the_eeprom():
    internal = _image(0x80000, 25)
    row = bytes([0xFF]) * 0x1F0 + bytes(range(16))
    ee = _image(4096, 26)
    sim, sess = _u31(ext=_image(W.EXT_SIZE, 27), internal=internal, config=row, eeprom=ee)
    sim.shadow = bytearray(row)
    t = sess.open()
    res = J.read_blocks(sess.bdm, t, ["mpc", "config", "eeprom"])
    assert res["internal"] == mpc.join(internal, row)
    assert res["eeprom"] == ee and "external" not in res
    assert res["config"] == row
    assert res["moved"] == 0x80000 + 0x200 + W.EE_SIZE


def test_a_u34_does_not_offer_the_internal_flash_to_read():
    sim, sess = _u31(u34=True)
    t = sess.open()
    res = J.read_blocks(sess.bdm, t, ["mpc", "config"])
    assert res["read"] == [] and "internal" not in res


def test_writing_calibration_touches_only_the_calibration():
    want = bytearray(_image(W.EXT_SIZE, 28))
    cur = bytearray(want)
    cur[0x50000] ^= 1
    cur[0x190000] ^= 1
    sim, sess = _u31(ext=cur)
    t = sess.open()
    plans = J.plan_write(sess.bdm, t, ["cal"], {"external": bytes(want)})
    res = J.apply_write(sess.bdm, t, plans, {"external": bytes(want)}, events=None)
    assert res["external"]["changed"] == [0x190000]
    assert sim.ext[0x50000] != want[0x50000]


def test_a_write_the_ecu_cannot_take_is_refused():
    sim, sess = _u31(u34=True)
    t = sess.open()
    with pytest.raises(B.BdmError):
        J.plan_write(sess.bdm, t, ["mpc"], {"internal": bytes(0x80000)})


def test_an_eeprom_and_the_config_row_are_written_with_the_flash():
    ee = _image(4096, 29)
    cur_ee = bytearray(ee)
    cur_ee[100] ^= 1
    row = bytes(2) + bytes([0xFF]) * 0x1FE
    sim, sess = _u31(eeprom=cur_ee)
    t = sess.open()
    src = {"eeprom": ee, "config": row}
    plans = J.plan_write(sess.bdm, t, ["config", "eeprom"], src)
    assert plans["cfg"]["needed"] and plans["eeprom"]["pages"] == [96]
    res = J.apply_write(sess.bdm, t, plans, src)
    assert bytes(sim.eeprom) == ee and bytes(sim.shadow) == row
    assert res["eeprom"]["changed"] == [96] and res["config"]["changed"]


def test_a_config_row_that_already_matches_is_left_alone():
    sim, sess = _u31()
    t = sess.open()
    plans = J.plan_write(sess.bdm, t, ["config"], {"config": bytes([0xFF]) * 0x200})
    assert not plans["cfg"]["needed"]
    assert J.apply_write(sess.bdm, t, plans, {})["config"] == {"changed": False}


def test_a_source_without_the_start_up_code_keeps_the_ecus_own():
    own = bytearray(_image(0x80000, 30))
    src = bytearray(own)
    src[:0x4000] = bytes([0xFF]) * 0x4000                   # a K-line read never has it
    sim, sess = _u31(internal=own)
    t = sess.open()
    events = []
    plans = J.plan_write(sess.bdm, t, ["mpc"], {"internal": bytes(src)},
                         events=lambda k, **i: events.append(k))
    assert "head_kept" in events
    assert plans["int_image"][:0x4000] == bytes(own[:0x4000])
    assert plans["int"]["blocks"] == []                     # nothing else differs: nothing to write


def test_a_head_the_source_does_carry_is_written_as_it_is():
    own = _image(0x80000, 31)
    src = bytearray(own)
    src[5] ^= 0xFF
    sim, sess = _u31(internal=own)
    t = sess.open()
    plans = J.plan_write(sess.bdm, t, ["mpc"], {"internal": bytes(src)})
    assert plans["int_image"] == bytes(src) and plans["int"]["blocks"] == [0]


def test_progress_runs_from_checking_to_a_hundred():
    want = bytearray(_image(W.EXT_SIZE, 32))
    cur = bytearray(want)
    cur[0x20000] ^= 1
    cur[0x180000] ^= 1
    sim, sess = _u31(ext=cur)
    t = sess.open()
    pct = []
    tr = J.Tracker(1, pct.append)
    src = {"external": bytes(want)}
    plans = J.plan_write(sess.bdm, t, ["boot", "program", "cal"], src, events=tr)
    assert pct and pct[-1] == J.CHECK_SHARE                 # checking has its own share
    J.apply_write(sess.bdm, t, plans, src, events=tr)
    assert pct == sorted(pct) and pct[-1] == 99 and max(pct) <= 99


def test_the_bar_follows_the_seconds_each_block_takes():
    pct = []
    tr = J.Tracker(1, pct.append)
    tr("plan", part="ext", work=[(0, 0x2000), (0x10000, 0x10000)])
    first = 0x2000
    tr("done", part="ext", offset=0, size=first)
    fixed, rate = J.COST["ext"]
    small, big = fixed + first * rate, fixed + 0x10000 * rate
    assert pct[-1] == int(J.CHECK_SHARE + (100 - J.CHECK_SHARE) * small / (small + big))
    tr("done", part="ext", offset=0x10000, size=0x10000)
    assert pct[-1] == 99


def test_the_eeprom_readback_is_part_of_its_share():
    pct = []
    tr = J.Tracker(2, pct.append)
    tr("plan", part="ext", work=[])
    tr("plan", part="eeprom", work=[(0, 32)])
    tr("done", part="eeprom", offset=0, size=32)
    assert pct[-1] < 99                                  # the 10 s of reading back still lies ahead
    assert J.AFTER["eeprom"] > 0


def test_a_forced_eeprom_write_does_not_read_the_eeprom_first():
    sim = ChipSim()
    bdm = _bdm(sim)
    before = _streams(sim)
    plan = W.eeprom_plan(bdm, bytes(4096), force=True)
    assert len(plan["pages"]) == 128 and _streams(sim) == before


def test_nothing_to_write_still_ends_the_bar():
    pct = []
    tr = J.Tracker(1, pct.append)
    tr("plan", part="ext", work=[])
    assert pct[-1] == J.CHECK_SHARE


def test_describe_lists_what_changed():
    assert J.describe({}) == "nothing needed changing"
    assert "external flash: 2 block(s)" in J.describe({"external": {"changed": [1, 2]}})
    assert "EEPROM: 1 page(s)" in J.describe({"eeprom": {"changed": [0]}})


# ------------------------------------------------------------ the device

def test_device_state_and_label():
    assert D.BdmDevice().label == "BDM-100 (USB)" and str(D.BdmDevice(D.NEEDS_DRIVER)) == "bdm100"
    assert "driver needed" in D.BdmDevice(D.NEEDS_DRIVER).label
    assert "permission" in D.BdmDevice(D.NO_ACCESS).label
    assert D.is_bdm(D.BdmDevice()) and not D.is_bdm("COM3")


def test_nothing_listed_when_no_bdm100_is_on_usb(monkeypatch):
    monkeypatch.setattr(D, "_find", lambda: None)
    monkeypatch.setattr(D.os, "name", "posix")
    assert D.list_devices() == []


def test_a_bdm100_on_usb_is_listed(monkeypatch):
    class Dev:
        def get_active_configuration(self):
            return object()
    monkeypatch.setattr(D, "_find", lambda: Dev())
    monkeypatch.setattr(D.os, "name", "posix")
    (dev, label), = D.list_devices()
    assert dev.ready and label == "BDM-100 (USB)"


def test_without_winusb_the_device_is_listed_as_needing_a_driver(monkeypatch):
    class Dev:
        def get_active_configuration(self):
            raise NotImplementedError("Operation not supported or unimplemented on this platform")
    monkeypatch.setattr(D, "_find", lambda: Dev())
    monkeypatch.setattr(D.os, "name", "nt")
    dev = D.scan()
    assert dev.state == D.NEEDS_DRIVER


def test_a_device_windows_sees_but_libusb_cannot_reach_needs_a_driver(monkeypatch):
    from ovtsuite.flash import usbpresent
    monkeypatch.setattr(D, "_find", lambda: None)
    monkeypatch.setattr(D.os, "name", "nt")
    monkeypatch.setattr(usbpresent, "present_ids", lambda: {(B.VID, B.PID)})
    monkeypatch.setattr(usbpresent, "invalidate", lambda: None)
    assert D.scan().state == D.NEEDS_DRIVER


def test_driver_script_results():
    assert D.parse_result("BOUND|USB\\VID_0311&PID_1967\\5&1")[0]
    ok, msg = D.parse_result("FAILED|USB\\X|access denied")
    assert not ok and "access denied" in msg
    assert "plugged in" in D.parse_result("NONE|")[1]
    assert not D.parse_result("")[0]


def test_install_says_where_the_script_is_missing(monkeypatch):
    monkeypatch.setattr(D.os, "name", "nt")
    monkeypatch.setattr(D, "driver_script", lambda: None)
    ok, msg = D.install_driver()
    assert not ok and "add-on" in msg


def _fake_elevated(monkeypatch, lines, rc=0):
    """Stand in for the elevated script: it fills the file named after -Out in place."""
    import re
    outs = []

    def run(cmd, **kw):
        out = re.search(r"'-Out','([^']*)'", cmd[-1]).group(1)
        outs.append(out)
        if lines is not None:
            with open(out, "w") as f:
                f.write(lines)
        return type("R", (), {"returncode": rc, "stdout": "", "stderr": ""})()
    monkeypatch.setattr(D.os, "name", "nt")
    monkeypatch.setattr(D, "driver_script", lambda: "j2534_driver.ps1")
    monkeypatch.setattr(D.subprocess, "run", run)
    return outs


def test_install_reads_the_result_the_script_wrote(monkeypatch):
    outs = _fake_elevated(monkeypatch, "BOUND|USB\\VID_0311&PID_1967\\5&1\n")
    ok, msg = D.install_driver()
    assert ok, msg
    assert not os.path.exists(outs[0])               # tidied up


def test_install_cancelled_at_the_administrator_prompt(monkeypatch):
    outs = _fake_elevated(monkeypatch, None, rc=1)
    ok, msg = D.install_driver()
    assert not ok and "cancelled" in msg
    assert not os.path.exists(outs[0])


def test_install_with_an_empty_result_is_not_a_success(monkeypatch):
    _fake_elevated(monkeypatch, "")
    ok, msg = D.install_driver()
    assert not ok and "cancelled" in msg


def test_the_repo_has_the_driver_script():
    assert D.driver_script() is not None
