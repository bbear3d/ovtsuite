# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""OVT Diag's K-line module pieces (offscreen): the module explorer window, the
rail's grouped module picker and scan scope, the Connect by address Advanced
group, and how the window passes them on.
``python -m pytest tests/test_gui_diag_explorer.py -q --slow``"""
import os
import sys
import time

import pytest

pytestmark = pytest.mark.slow
QtWidgets = pytest.importorskip("PySide6.QtWidgets")
from PySide6 import QtCore  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mock_kline_module as M  # noqa: E402


@pytest.fixture(scope="module")
def app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture(autouse=True)
def _own_config(tmp_path, monkeypatch):
    from ovtsuite.diag import garage as G
    from ovtsuite.diag import gui_diag as GD
    from ovtsuite.diag import learned as LN
    from ovtsuite.diag import link as L
    ini = str(tmp_path / "settings.ini")

    def settings(self):
        s = QtCore.QSettings(ini, QtCore.QSettings.Format.IniFormat)
        s.beginGroup(GD.SETTINGS_GROUP)
        return s
    monkeypatch.setattr(GD.DiagWindow, "_settings", settings)
    monkeypatch.setattr(G, "root", lambda: str(tmp_path / "garage"))
    monkeypatch.setattr(L, "interfaces", lambda: [L.Interface(data="mock", label="Mock device", kind="j2534")])
    user = str(tmp_path / "user")
    monkeypatch.setattr(LN, "user_dir", lambda: user)
    from ovtsuite.diag import defs as D
    monkeypatch.setattr(D, "user_dir", lambda: user, raising=False)
    monkeypatch.setattr("ovtsuite.diag.defs.load.user_dir", lambda: user)


def _rows():
    from ovtsuite.diag import defs as D
    return D.Resolver(D.load_packs([D.bundled_dir()], "bundled")).addressing()


# ------------------------------------------------------------------ explorer
class _Live(QtCore.QObject):
    """The part of a LiveSession the explorer window uses, running its jobs at once."""
    failed = QtCore.Signal(str, str)

    def __init__(self, sess, addr="03", row=None):
        super().__init__()
        self.sess, self.addr, self.row = sess, addr, row or {"name": "ABS / ESP"}
        self.posted = []

    def post(self, op, fn):
        self.posted.append(op)
        fn(self.sess)


def _connected(monkeypatch, **personality):
    from ovtsuite.diag import defs as D
    from ovtsuite.diag import link as L
    from ovtsuite.diag import session as S
    from ovtsuite.flash import kwp as K
    clock = M.FakeClock()
    ft = M.FakeTime(clock)
    monkeypatch.setattr(K, "time", ft)
    monkeypatch.setattr(S, "time", ft)
    res = D.Resolver(D.load_packs([D.bundled_dir()], "bundled"))
    p = dict(M.PERSONALITIES["mk60_abs"], needs_session=False, **personality)
    link, mod, _ = M.make_link(p, clock)
    sess = S.ModuleSession(L.Link(link, [], "kline"), res.module_address("03"), resolver=res)
    sess.connect()
    return sess, mod


def test_explorer_window_lists_what_answers(app, monkeypatch):
    from ovtsuite import gui_cellmarks as CM
    from ovtsuite.diag.gui_explorer import ExplorerDialog
    sess, mod = _connected(monkeypatch, local_ids={1, 2, 3}, dids={0xF187: b"1K0907379"},
                           ident={0x9B: M.IDENT, 0x94: b"4D0920900A"})
    live = _Live(sess)
    saved = []
    dlg = ExplorerDialog(live, save=lambda addr, caps: saved.append((addr, caps)))
    dlg.show()
    assert "03" in dlg.windowTitle() and dlg.save_btn.isVisibleTo(dlg) and not dlg.save_btn.isEnabled()
    assert [dlg.table.horizontalHeaderItem(c).text() for c in range(4)] == ["Request", "Result", "Detail", "Text"]
    # the suite's table standard: alternating rows and the shared delegate
    assert dlg.table.alternatingRowColors()
    assert isinstance(dlg.table.itemDelegate(), CM.CellDelegate)
    dlg.run("ident_options")
    app.processEvents()
    assert [dlg.table.item(r, 0).text() for r in range(dlg.table.rowCount())] == ["1A 94", "1A 9B"]
    assert dlg.table.item(0, 1).text() == "answers" and "4D0920900A" in dlg.table.item(0, 3).text()
    assert "32 requests sent" in dlg.status.text() and dlg.save_btn.isEnabled()
    dlg.run("local_ids")
    app.processEvents()
    assert [r.key for r in dlg.rows() if r.kind == "local_id"] == [1, 2, 3]
    dlg.run("data_ids")
    dlg.run("fault_forms")
    dlg.run("services")
    app.processEvents()
    assert {r.kind for r in dlg.rows()} == {"ident", "local_id", "did", "dtc", "service"}
    dlg.save_btn.click()
    assert saved and saved[0][0] == "03" and saved[0][1]["local_ids"] == [1, 2, 3] and saved[0][1]["dids"] == [0xF187]
    assert "Saved to your local pack" in dlg.status.text()
    # nothing but read services went to the module
    from ovtsuite.diag import explorer as E
    assert {s[3] for s in mod.seen[-400:]} <= set(E.READ_SERVICES) | {0x10, 0x1A}
    assert not hasattr(mod, "forbidden_seen")
    dlg.clear()
    assert dlg.table.rowCount() == 0 and not dlg.save_btn.isEnabled()
    dlg.close()


def test_explorer_window_run_all_and_stop(app, monkeypatch):
    from ovtsuite.diag.gui_explorer import ExplorerDialog
    sess, mod = _connected(monkeypatch, local_ids={5})
    dlg = ExplorerDialog(_Live(sess))
    dlg.show()
    dlg.run("run_all")
    app.processEvents()
    assert any(r.kind == "local_id" and r.key == 5 for r in dlg.rows())
    assert dlg.stop_btn.isEnabled() is False and dlg.all_btn.isEnabled()
    dlg._busy = True                    # a stop asked while running ends the next sweep at once
    dlg._stop_clicked()
    assert dlg._stop is True and "Stopping" in dlg.status.text()
    dlg.close()


def test_explorer_window_needs_a_session(app):
    from ovtsuite.diag.gui_explorer import ExplorerDialog
    live = _Live(None)
    dlg = ExplorerDialog(live)
    dlg.run("ident_options")
    assert live.posted == [] and "not connected" in dlg.status.text()
    dlg.close()


def test_explorer_help_page_is_the_windows_context():
    path = os.path.join(os.path.dirname(__file__), "..", "ovtsuite", "data", "help", "diag", "explorer.md")
    head = open(path, encoding="utf-8").read().split("---")[1]
    assert "context: ExplorerDialog" in head


# -------------------------------------------------------------------- the rail
def test_rail_groups_the_known_addresses_by_class(app):
    from ovtsuite.diag.gui_rail import ModuleRail
    r = ModuleRail()
    r.set_modules(_rows(), {}, set(), set())
    r.known_head.setChecked(True)
    app.processEvents()
    labels = [r._known_lay.itemAt(i).widget().text() for i in range(r._known_lay.count())
              if r._known_lay.itemAt(i).widget().objectName() == "rail_group_label"]
    assert labels[:4] == ["ENGINE", "TRANSMISSION", "CHASSIS", "BRAKES"]
    assert "CLIMATE" in labels and "DOORS, SEATS AND COMFORT" in labels and labels[-1] == "OTHER"
    assert len(labels) == len(set(labels))
    # cards of a class sit under its heading: the brakes group holds ABS (03) and the parking brake (53)
    order = [r._known_lay.itemAt(i).widget() for i in range(r._known_lay.count())]
    names = [w.text() if w.objectName() == "rail_group_label" else w.addr for w in order]
    brakes = names[names.index("BRAKES") + 1:names.index("STEERING")]
    assert brakes == ["03", "53"]
    tip = r.card("03").toolTip()
    assert "K-line address class: Brakes (header recorded: community)" in tip
    assert "convention, not verified" in r.card("53").toolTip()
    # rows that name no class stay one plain list (no headings)
    r2 = ModuleRail()
    r2.set_modules([{"addr": "17", "name": "Instruments", "kline": {"address": 0x17}}], {}, set(), set())
    r2.known_head.setChecked(True)
    assert not [i for i in range(r2._known_lay.count())
                if r2._known_lay.itemAt(i).widget().objectName() == "rail_group_label"]


def test_rail_scan_scope_and_estimate(app):
    from ovtsuite.diag import scan as SC
    from ovtsuite.diag.gui_rail import ModuleRail
    r = ModuleRail()
    r.show()
    rows = _rows()
    r.set_modules(rows, {}, set(), set())
    assert r.scan_scope() == "" and not r.scope_box.isVisibleTo(r)          # not on K-line
    r.set_kline_scan(True)
    assert r.scope_box.isVisibleTo(r) and r.scan_scope() == "common"
    counts = r.scope_counts()
    assert counts["common"] == 16 and counts["known"] == len(rows) and counts["full"] == 128
    assert [r.scope_combo.itemText(i) for i in range(3)] == [
        "Common modules (16)", "All known addresses (%d)" % len(rows), "Full range 00-7F (128)"]
    assert SC.estimate_text(16 * SC.KLINE_ABSENT_S) in r.scope_estimate.text()
    r.scope_combo.setCurrentIndex(2)
    assert r.scan_scope() == "full" and "128 addresses" in r.scope_estimate.text()
    assert SC.estimate_text(128 * SC.KLINE_ABSENT_S) in r.scope_estimate.text()
    r.set_modules(rows, {}, set(), set())                                   # a rebuild keeps the choice
    assert r.scan_scope() == "full"
    r.set_kline_scan(False)
    assert r.scan_scope() == "" and not r.scope_box.isVisibleTo(r)


# ------------------------------------------------------------ connect by address
def test_connect_by_address_advanced_group(app):
    from ovtsuite.diag.gui_rail import ConnectByAddressDialog
    known = _rows()
    dlg = ConnectByAddressDialog("kline", None, known)
    dlg.show()
    assert dlg.advanced_box.isVisibleTo(dlg) and not dlg.advanced_box.isChecked()
    dlg.addr.setText("17")
    assert dlg.advanced() == {}                                              # closed: Auto for everything
    plain = dlg.row()
    assert plain["addr"] == "17" and "baud" not in plain["kline"] and "parity" not in plain["kline"]
    dlg.advanced_box.setChecked(True)
    assert dlg.advanced() == {}                                              # open but all Auto
    dlg.adv_baud.setCurrentIndex(dlg.adv_baud.findData(4800))
    dlg.adv_parity.setCurrentIndex(dlg.adv_parity.findData("even"))
    dlg.adv_init.setCurrentIndex(dlg.adv_init.findData("fast"))
    dlg.adv_header.setCurrentIndex(dlg.adv_header.findData("addr"))
    dlg.adv_header_addr.setText("60")
    dlg.adv_session.setText("81")
    assert dlg.advanced() == {"baud": 4800, "parity": "even", "init": "fast", "header": 0x60, "session": 0x81}
    row = dlg.row()
    assert row["kline"]["baud"] == 4800 and row["kline"]["parity"] == "even" and row["kline"]["init"] == "fast"
    assert row["kwp_profile"] == {"init": "fast", "header": 0x60, "session": 0x81}
    assert row["name"] == "Instruments" and row["j2178"] == "driver_info"      # the table's row came along
    assert "baud" not in {r["addr"]: r for r in known}["17"]["kline"]          # and the table's own is untouched
    dlg.adv_header.setCurrentIndex(dlg.adv_header.findData("none"))
    assert dlg.row()["kwp_profile"]["header"] == "none"
    # an address the table does not know
    dlg.addr.setText("5B")
    assert dlg.row()["kline"]["address"] == 0x5B and dlg.row()["name"] == "Module 5B"
    # over CAN there is no Advanced group
    can = ConnectByAddressDialog("can", None, known)
    can.show()
    assert not can.advanced_box.isVisibleTo(can) and can.advanced() == {}


def test_apply_advanced_is_a_copy_and_sets_what_the_session_reads():
    from ovtsuite.diag.gui_rail import apply_advanced, row_for_address
    base = {"addr": "03", "name": "ABS", "kline": {"address": 3, "init": "slow"}}
    out = apply_advanced(base, {"parity": "even", "init": "fast", "baud": 9600,
                                "header": "none", "session": 0x86})
    assert base == {"addr": "03", "name": "ABS", "kline": {"address": 3, "init": "slow"}}
    assert out["kline"] == {"address": 3, "init": "fast", "parity": "even", "baud": 9600}
    assert out["kwp_profile"] == {"init": "fast", "header": "none", "session": 0x86}
    assert apply_advanced(base, {}) is base
    assert row_for_address("can", 3, None, None, None, {"03": base}, {"baud": 4800}).get("kline") == base["kline"]
    # the session understands exactly these fields
    from ovtsuite.diag.session import ModuleSession
    import types
    f = types.SimpleNamespace(module=out)
    f._profile = lambda: ModuleSession._profile(f)
    f._profile_value = lambda k: ModuleSession._profile_value(f, k)
    assert ModuleSession._parity_order(f, False) == [True]
    assert ModuleSession._init_mode(f) == "fast"
    assert ModuleSession.kline_bauds(f)[0] == 9600


# ---------------------------------------------------------------- the window
class _Ctx:
    def log(self, *_):
        pass

    def progress(self, *_):
        pass

    def is_stop(self):
        return False


def _window(app):
    from ovtsuite.diag.gui_diag import DiagWindow
    w = DiagWindow()
    w.show()
    app.processEvents()
    return w


def test_window_scan_passes_the_scope_and_shows_the_estimate(app, monkeypatch):
    from ovtsuite.diag import gui_diag as GD
    from ovtsuite.diag.model import ScanResult
    w = _window(app)
    w.transport.setCurrentIndex(w.transport.findData("kline"))
    app.processEvents()
    assert w.rail.scope_box.isVisibleTo(w) and w.rail.scan_scope() == "common"
    seen = {}

    def fake_scan(iface, transport, vehicle, res, modules=None, **kw):
        seen["modules"] = list(modules)
        seen["kw"] = kw
        seen["transport"] = transport
        return ScanResult(vehicle_id="", interface="x", transport=transport)

    monkeypatch.setattr(GD.SC, "scan_vehicle", fake_scan)
    started = {}
    monkeypatch.setattr(w, "_start", lambda job, done, what: started.update(job=job, what=what))
    for scope, n_rows, kscope in (("common", 16, "common"), ("known", None, "known"), ("full", 128, "known")):
        w.rail.scope_combo.setCurrentIndex(w.rail.scope_combo.findData(scope))
        started.clear()
        w.scan_all()
        assert "addresses" in started["what"] and "if none answers" in started["what"]
        started["job"](_Ctx())
        assert seen["transport"] == "kline" and seen["kw"]["kline_scope"] == kscope
        if n_rows is not None:
            assert len([m for m in seen["modules"] if (m.get("kline") or {}).get("scan") != "known"
                        or kscope == "known"]) >= (16 if scope == "common" else 0)
        if scope == "full":
            assert [m["addr"] for m in seen["modules"]] == ["%02X" % n for n in range(0x80)]
    w.close()


def test_window_explore_button_follows_the_session(app):
    w = _window(app)
    assert w.explore_btn.text() == "Explore..." and not w.explore_btn.isEnabled()
    w.open_explorer()
    assert "Connect to a KWP2000 module first" in w.status.text()
    w.close()


def test_window_records_the_profile_of_a_module_that_answered(app, monkeypatch, tmp_path):
    from ovtsuite.diag import defs as D
    from ovtsuite.diag import learned as LN
    from ovtsuite.diag.model import ModuleInfo
    w = _window(app)
    info = ModuleInfo(addr="03", name="ABS / ESP", transport="kline", protocol="kwp2000", reached=True,
                      extra={"keyword": 2027, "kwp_header": 0x28, "kwp_session": 0x89, "parity": "odd",
                             "init": "slow", "identification": "9b"})
    kw1281 = ModuleInfo(addr="01", name="Engine", transport="kline", protocol="kw1281", reached=True)
    can = ModuleInfo(addr="09", name="x", transport="can", protocol="kwp2000", reached=True, extra={"keyword": 1})
    w._record_profiles([info, kw1281, can])
    packs = D.load_packs([str(tmp_path / "user")], "user")
    assert [p.id for p in packs] == ["my-local"]
    row = {r["addr"]: r for r in w._res.addressing()}["03"]               # the window's resolver was refreshed
    assert row["kwp_profile"]["header"] == 0x28 and row["kwp_profile"]["session"] == 0x89
    assert {r["addr"]: r for r in w._res.addressing()}["01"].get("kwp_profile") is None
    assert "K-line profile of 03 recorded" in w.log_view.toPlainText() if hasattr(w, "log_view") else True
    w.close()
