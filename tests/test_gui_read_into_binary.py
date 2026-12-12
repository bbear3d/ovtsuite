# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The "Read complete" prompt, with a project in front that already holds a
binary of the read's kind: the read can be added to it as a new version or as
a branch (gui_readtarget). Offscreen Qt; synthetic C5 cluster images."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6 import QtWidgets
except ImportError as exc:
    pytest.skip("PySide6 is not usable here: %s" % exc, allow_module_level=True)

from ovtsuite.project import autosave as _as  # noqa: E402
from tests.test_vdo_c5_tools import _variant  # noqa: E402

pytestmark = pytest.mark.slow

OTHER_KIND = bytes(range(256)) * 64             # no platform: fits nothing


@pytest.fixture(autouse=True)
def _own_settings(isolated_qsettings):
    """Settings to a file of the test's own (conftest)."""


@pytest.fixture
def G(tmp_path, monkeypatch):
    QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    monkeypatch.setenv(_as.ENV_DIR, str(tmp_path / "recovery"))
    from ovtsuite import gui
    monkeypatch.setattr(gui.Workspace, "show_file_info",
                        lambda self, *a, **k: None)
    monkeypatch.setattr(gui.Workspace, "_explain_limited_support",
                        lambda self, *a, **k: None)
    return gui


@pytest.fixture
def warned(monkeypatch):
    seen = []
    for kind in ("information", "critical"):
        monkeypatch.setattr(QtWidgets.QMessageBox, kind,
                            staticmethod(lambda *a, **k: 0))
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning",
                        staticmethod(lambda *a, **k: seen.append(a[2]) or 0))
    return seen


@pytest.fixture
def win(G, warned):
    w = G.MainWindow()
    w.clear_closed()
    w.show()
    yield w
    w.close_discarding()


def _edited(base, at, val=0xA5):
    b = bytearray(base)
    b[at] = val
    return bytes(b)


def _answer(monkeypatch, *clicks, discard=True):
    """Answer the "Read complete" prompt in turn. A click is a button's text
    ("Cancel" is the Cancel button), or ``(button text, menu entry index)`` to
    choose an entry of that button's menu. Returns what was asked:
    ``{"texts", "menus": {button: [entries]}, "plain": [buttons without a
    menu], "tips", "text"}`` per prompt, and "discard?"."""
    SB = QtWidgets.QMessageBox.StandardButton
    monkeypatch.delenv("OVT_NO_READ_PROMPT", raising=False)
    todo, asked = list(clicks), []

    def _exec(box):
        texts = [b.text() for b in box.buttons()]
        if "Export to file..." not in texts:
            box._hit = None
            return 0
        menus = {b.text(): [a.text() for a in b.menu().actions()
                            if a.isEnabled() and not a.isSeparator()]
                 for b in box.buttons() if b.menu() is not None}
        asked.append({"texts": texts, "menus": menus, "text": box.text(),
                      "plain": [b.text() for b in box.buttons()
                                if b.menu() is None],
                      "tips": {b.text(): b.toolTip() for b in box.buttons()}})
        want = todo.pop(0)
        box._hit = None
        if isinstance(want, tuple):             # an entry of a button's menu
            btn = next(b for b in box.buttons() if b.text() == want[0])
            btn.menu().actions()[2 + want[1]].trigger()     # (title, separator)
        else:
            box._hit = (box.button(SB.Cancel) if want == "Cancel" else
                        next(b for b in box.buttons() if b.text() == want))
        return 0
    monkeypatch.setattr(QtWidgets.QMessageBox, "exec", _exec)
    monkeypatch.setattr(QtWidgets.QMessageBox, "clickedButton",
                        lambda box: box._hit)
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", staticmethod(
        lambda *a, **k: asked.append("discard?")
        or (SB.Yes if discard else SB.No)))
    return asked


@pytest.fixture
def project(win, monkeypatch):
    """A project in front holding one cluster binary (the first read)."""
    from ovtsuite import gui_project as gp
    base = _variant(True)
    assert win.load_from_image(base, "read")
    doc = gp.docs(win)[0]
    assert len(doc.project.sets) == 1
    return doc, base


def _heads(doc):
    s = doc.project.sets[0]
    return {b.name: b.head for b in s.branches}


def test_a_read_of_another_kind_offers_neither(win, project, monkeypatch):
    asked = _answer(monkeypatch, "Cancel")
    assert not win.load_from_image(OTHER_KIND, "other")
    texts = asked[0]["texts"]
    assert "Add as a new version" not in texts
    assert "Add as a branch" not in texts
    assert "Add new binary to project" in texts and asked[0]["menus"] == {}


def test_one_compatible_binary_gives_plain_buttons(win, project, monkeypatch):
    doc, base = project
    asked = _answer(monkeypatch, "Cancel")
    assert not win.load_from_image(_edited(base, 0x52), "read 2")
    a = asked[0]
    # one row, in this order
    assert [t for t in a["texts"] if t != "Cancel"] == [
        "Add new binary to project", "Add as a new version",
        "Add as a branch", "New project", "Export to file..."]
    assert a["menus"] == {}                      # nothing to choose from
    assert {"Add as a new version", "Add as a branch"} <= set(a["plain"])
    tip = a["tips"]["Add as a new version"]      # the tooltip names the binary
    assert doc.project.sets[0].name in tip and "differ" in tip


def test_several_compatible_binaries_give_buttons_with_a_menu(
        win, project, monkeypatch):
    from ovtsuite.project import importers as imp
    doc, base = project
    imp.import_read(doc.project, _edited(base, 0x70, 0x11), "second cluster")
    asked = _answer(monkeypatch, "Cancel")
    assert not win.load_from_image(_edited(base, 0x52), "read 2")
    a = asked[0]
    assert "Add new binary to project" in a["plain"]
    for button in ("Add as a new version", "Add as a branch"):
        entries = a["menus"][button]
        assert len(entries) == 2 and "differ" in entries[0]
        assert doc.project.sets[0].name in entries[0]    # the front one first
        assert "second cluster" in entries[1]


def test_the_lead_line_says_what_the_read_took(win, project, monkeypatch):
    doc, base = project
    asked = _answer(monkeypatch, "Cancel")
    assert not win.load_from_image(_edited(base, 0x52), "read 2", took=102.4)
    assert asked[0]["text"].startswith("<b>Read 2 KB in 1:42 (20 B/s)</b><br>")
    # unknown time: no lead line
    asked = _answer(monkeypatch, "Cancel")
    assert not win.load_from_image(_edited(base, 0x52), "read 2")
    assert "<b>" not in asked[0]["text"]


def test_lead_line_formats():
    from ovtsuite import gui_readtarget as rt
    assert rt.lead_line(2 << 20, 102.4) == "Read 2.0 MB in 1:42 (20.0 KB/s)"
    assert rt.lead_line(512 * 1024, 3725).startswith("Read 512 KB in 1:02:05")
    assert rt.lead_line(2 << 20, None) == ""
    assert rt.with_timing({"tool": "x"}, 100, 5.04) == {
        "tool": "x", "read_seconds": 5.0, "read_bytes": 100}
    assert rt.with_timing(None, 100, None) == {}


def test_the_time_is_kept_in_the_reads_source_not_its_label(
        win, project, monkeypatch):
    doc, base = project
    s = doc.project.sets[0]
    _answer(monkeypatch, "Add as a new version")
    assert win.load_from_image(_edited(base, 0x52), "read 2", took=61.0)
    head = s.checkpoint(s.branches[0].head)
    assert head.source["read_seconds"] == 61.0
    assert head.source["read_bytes"] == len(base)
    assert "took" not in head.label
    # a read added as a binary of its own keeps it too
    _answer(monkeypatch, "Add new binary to project")
    assert win.load_from_image(_edited(base, 0x90), "read 3", took=7.5)
    roots = [c for x in doc.project.sets for c in x.checkpoints
             if c.parent is None]
    assert any(c.source.get("read_seconds") == 7.5 for c in roots)


def test_add_as_a_new_version_goes_on_top_of_the_latest(win, project,
                                                        monkeypatch):
    doc, base = project
    s = doc.project.sets[0]
    before = _heads(doc)
    tab = win.current
    read = _edited(base, 0x52)
    _answer(monkeypatch, "Add as a new version")
    ws = win.load_from_image(read, "read 2")
    assert ws
    assert len(doc.project.sets) == 1 and len(s.branches) == 1
    b = s.branches[0]
    head = s.checkpoint(b.head)
    assert b.head != next(iter(before.values())) and head.kind == "read"
    assert head.parent == next(iter(before.values()))
    mid = s.members[0].id
    assert doc.project.state(s.id, b.head)[mid] == read
    # the open tab now shows it
    assert win.current is tab and bytes(tab.primary.binfile.data) == read
    assert not tab.is_dirty()


def test_add_as_a_branch_forks_from_the_latest(win, project, monkeypatch):
    doc, base = project
    s = doc.project.sets[0]
    old_head = s.branches[0].head
    read = _edited(base, 0x60)
    _answer(monkeypatch, "Add as a branch")
    assert win.load_from_image(read, "read 2")
    assert len(doc.project.sets) == 1 and len(s.branches) == 2
    old, new = s.branches
    assert old.head == old_head                          # untouched
    head = s.checkpoint(new.head)
    assert head.parent == old_head and head.kind == "read"
    assert new.name.startswith("Read ")
    assert doc.project.state(s.id, new.head)[s.members[0].id] == read
    # shown in a tab of its own, beside the first branch's
    assert win.current.project_ref.bid == new.id
    assert len(doc.tabs(win)) == 2


def test_several_binaries_are_listed_and_the_picked_one_gets_it(
        win, project, monkeypatch):
    from ovtsuite.project import importers as imp
    doc, base = project
    # a second binary of the same kind, whose set is not the one in front
    other = _edited(base, 0x70, 0x11)
    s2 = imp.import_read(doc.project, other, "second cluster")
    assert len(doc.project.sets) == 2
    s1 = doc.project.sets[0]
    read = _edited(base, 0x80, 0x22)
    asked = _answer(monkeypatch, ("Add as a new version", 1))
    assert win.load_from_image(read, "read 3")
    entries = asked[0]["menus"]["Add as a new version"]
    assert len(entries) == 2
    assert s1.name in entries[0]                  # the one in front is first
    assert s2.name in entries[1]
    assert len(s1.checkpoints) == 1               # untouched
    head = s2.checkpoint(s2.branches[0].head)
    assert head.kind == "read"
    assert doc.project.state(s2.id, head.id)[s2.members[0].id] == read


def test_a_read_identical_to_the_latest_version_is_refused_and_asked_again(
        win, project, monkeypatch, warned):
    doc, base = project
    s = doc.project.sets[0]
    head = s.branches[0].head
    asked = _answer(monkeypatch, "Add as a new version", "Cancel")
    assert not win.load_from_image(base, "again")
    assert warned and "identical" in warned[0]
    assert len(asked) == 3 and asked[-1] == "discard?"   # asked again, not lost
    assert s.branches[0].head == head and len(s.checkpoints) == 1


def _unsaved_answer(monkeypatch, button):
    """Answer the "Unsaved changes" question with ``button`` (a
    StandardButton; None: Cancel); the read prompt as :func:`_answer` does."""
    SB = QtWidgets.QMessageBox.StandardButton
    asked = []
    inner = QtWidgets.QMessageBox.exec

    def _exec(box):
        if box.windowTitle() == "Unsaved changes":
            asked.append(box.text())
            return button if button is not None else SB.Cancel
        return inner(box)
    monkeypatch.setattr(QtWidgets.QMessageBox, "exec", _exec)
    return asked


def test_unsaved_changes_in_the_tab_cancelled_add_nothing_and_ask_again(
        win, project, monkeypatch, warned):
    doc, base = project
    s = doc.project.sets[0]
    win.current.primary.edit_bytes(0x10, b"\x55")
    assert win.current.is_dirty()
    head = s.branches[0].head
    _answer(monkeypatch, "Add as a new version", "Add as a branch")
    asked = _unsaved_answer(monkeypatch, None)
    assert win.load_from_image(_edited(base, 0x52), "read 2")
    assert asked and "unsaved changes" in asked[0] and not warned
    assert s.branches[0].head == head                    # no version went in
    assert len(s.branches) == 2                          # the branch did


def test_unsaved_changes_in_the_tab_can_be_discarded(win, project, monkeypatch):
    doc, base = project
    s = doc.project.sets[0]
    win.current.primary.edit_bytes(0x10, b"\x55")
    head = s.branches[0].head
    _answer(monkeypatch, "Add as a new version")
    _unsaved_answer(monkeypatch, QtWidgets.QMessageBox.StandardButton.Discard)
    assert win.load_from_image(_edited(base, 0x52), "read 2")
    ws = win.current
    assert not ws.is_dirty()
    b = s.branches[0]
    assert b.head != head and s.checkpoint(b.head).parent == head
    assert bytes(ws.primary.binfile.data)[0x10] != 0x55


def test_unsaved_changes_in_the_tab_can_be_saved_first(
        win, project, monkeypatch, tmp_path):
    doc, base = project
    doc.path = str(tmp_path / "p.ovt")                  # saved without Save As
    s = doc.project.sets[0]
    win.current.primary.edit_bytes(0x10, b"\x55")
    head = s.branches[0].head
    _answer(monkeypatch, "Add as a new version")
    _unsaved_answer(monkeypatch, QtWidgets.QMessageBox.StandardButton.Save)
    assert win.load_from_image(_edited(base, 0x52), "read 2")
    ws = win.current
    assert not ws.is_dirty()
    b = s.branches[0]
    saved = s.checkpoint(b.head).parent             # the edit, then the read
    assert saved != head and s.checkpoint(saved).parent == head
    # the edit is kept in its version; the tab shows the read on top of it
    assert doc.project.state(s.id, saved)[s.members[0].id][0x10] == 0x55
    assert bytes(ws.primary.binfile.data)[0x52] == 0xA5


def test_the_flasher_tells_the_window_how_long_the_read_took(win, monkeypatch):
    from ovtsuite.flash import gui_flash
    seen = []
    d = gui_flash.FlashDialog(win)
    try:
        d._last_elapsed = 61.5
        monkeypatch.setattr(win, "load_from_image",
                            lambda data, name, took=None: seen.append(took))
        d._read_loader(b"x", "n")()
        # a window that does not take it is called as before
        monkeypatch.setattr(win, "load_from_image",
                            lambda data, name: seen.append("old"))
        d._read_loader(b"x", "n")()
        d._last_elapsed = None
        monkeypatch.setattr(win, "load_from_image",
                            lambda data, name, took=None: seen.append(took))
        d._read_loader(b"x", "n")()
    finally:
        d.close()
    assert seen == [61.5, "old", None]


def test_a_flash_and_eeprom_backup_says_both_and_keeps_the_time(
        win, project, monkeypatch):
    doc, base = project
    eeprom = bytes(range(256)) * 2
    asked = _answer(monkeypatch, "Cancel")
    assert not win.load_backup(_edited(base, 0x52), eeprom, name="bk", took=185.0)
    text = asked[0]["text"]
    assert text.startswith("<b>Read 2 KB flash + EEPROM in 3:05 (")
    # the speed counts the bytes of both
    from ovtsuite import gui_readtarget as rt
    assert rt.lead_line(2048 + 512, 185.0, " flash + EEPROM", 2048) in text.replace(
        "&amp;", "&")
    _answer(monkeypatch, "Add new binary to project")
    assert win.load_backup(_edited(base, 0x53), eeprom, name="bk", took=185.0)
    roots = [c for x in doc.project.sets for c in x.checkpoints
             if c.parent is None and c.source.get("read_seconds") == 185.0]
    assert roots and roots[0].source["read_bytes"] == 2048 + 512


def test_an_eeprom_read_says_its_size_and_time_and_keeps_them(
        win, project, monkeypatch):
    doc, base = project
    eeprom = bytes(range(256)) * 2
    asked = _answer(monkeypatch, "Cancel")
    assert not win.load_eeprom_read(eeprom, "ee", took=7.0)
    assert asked[0]["text"].startswith("<b>Read 512 bytes in 0:07 (73 B/s)</b>")
    _answer(monkeypatch, "New project")
    assert win.load_eeprom_read(eeprom, "ee", took=7.0)
    from ovtsuite import gui_project as gp
    docs = gp.docs(win)
    seen = [c.source for d in docs for x in d.project.sets for c in x.checkpoints
            if c.source.get("read_seconds") == 7.0]
    assert seen and seen[0]["read_bytes"] == 512
    # no time known: no lead line
    asked = _answer(monkeypatch, "Cancel")
    assert not win.load_eeprom_read(eeprom, "ee")
    assert "<b>" not in asked[0]["text"]


def test_every_read_hook_of_the_window_is_told_the_time(win, monkeypatch):
    """The flasher passes ``took`` to each hook that takes it: the plain read,
    the EEPROM read and the flash + EEPROM backup."""
    from ovtsuite.flash import gui_flash
    seen = []
    d = gui_flash.FlashDialog(win)
    try:
        d._last_elapsed = 12.5
        monkeypatch.setattr(win, "load_backup", lambda f, e, name=None, took=None:
                            seen.append(("backup", took)))
        monkeypatch.setattr(win, "load_eeprom_read", lambda data, name, took=None:
                            seen.append(("ee", took)))
        d._with_took(win.load_backup, b"f", b"e", name="n")()
        d._with_took(win.load_eeprom_read, b"e", "n")()
    finally:
        d.close()
    assert seen == [("backup", 12.5), ("ee", 12.5)]


@pytest.fixture
def no_eeprom_editor(G, monkeypatch):
    """An EEPROM tab opens the (modal) EEPROM editor by itself: not here."""
    monkeypatch.setattr(G.Workspace, "open_own_eeprom_editor",
                        lambda self, *a, **k: None)
    yield
    # the editor is opened on a timer: let it fire while it is still patched,
    # not in a later test (where a real modal editor would hang the run)
    QtWidgets.QApplication.processEvents()


def _eeprom15(odo=12345):
    """A checksummed EDC15 EEPROM, told apart by its VIN's last digits."""
    sys.path.insert(0, os.path.dirname(__file__))
    from test_eeprom_pairing import eeprom15
    return eeprom15(vin=b"WVWZZZ1JZ3W%06d" % odo)


def test_an_eeprom_read_offers_a_version_or_branch_of_the_projects_eeprom(
        win, monkeypatch, no_eeprom_editor):
    """Like a flash read: with a project holding an EEPROM in front, the
    EEPROM read can go on as a new version or a branch of it."""
    from ovtsuite import gui_project as gp
    first = _eeprom15()
    _answer(monkeypatch, "Open as a new project")
    assert win.load_eeprom_read(first, "ee")
    doc = gp.docs(win)[-1]
    (s,) = doc.project.sets
    asked = _answer(monkeypatch, "Add as a new version")
    assert win.load_eeprom_read(_eeprom15(odo=23456), "ee")
    assert {"Add as a new version", "Add as a branch", "Add new binary to project",
            "New project"} <= set(asked[0]["texts"])
    assert len(doc.project.sets) == 1 and len(s.branches) == 1
    assert doc.project.state(s.id, s.active.head)["eeprom"] == _eeprom15(odo=23456)
    _answer(monkeypatch, "Add as a branch")
    assert win.load_eeprom_read(_eeprom15(odo=34567), "ee")
    assert len(s.branches) == 2
    assert doc.project.state(s.id, s.branches[-1].head)["eeprom"] ==         _eeprom15(odo=34567)
    # the same bytes again: refused, and asked again
    asked = _answer(monkeypatch, "Add as a branch", "Cancel")
    assert not win.load_eeprom_read(_eeprom15(odo=34567), "ee")
    assert len([a for a in asked if a != "discard?"]) == 2
    assert len(s.branches) == 2


def test_an_eeprom_read_as_a_new_binary_is_linked_to_the_edc15_flash_in_front(
        win, monkeypatch, no_eeprom_editor):
    from ovtsuite import gui_project as gp
    from ovtsuite.project import companions as co
    sys.path.insert(0, os.path.dirname(__file__))
    from test_eeprom_pairing import flash15
    from ovtsuite.project import Project
    from ovtsuite.project import importers as imp
    proj = Project("p")
    fl = imp.import_bytes(proj, flash15(), "flash.bin")
    doc = gp.ProjectDoc(proj, None)
    gp.docs(win).append(doc)
    # (a synthetic flash does not open as a tab: one "in front" is enough)
    from types import SimpleNamespace as NS
    front = NS(project_ref=NS(doc=doc, sid=fl.id, branch=fl.active))
    real = type(win).current
    monkeypatch.setattr(type(win), "current", property(lambda self: front))
    ask = gp.ask_read

    def ask_read(*a, **k):                  # in front only until it is asked
        monkeypatch.setattr(type(win), "current", real)
        return ask(*a, **k)
    monkeypatch.setattr(gp, "ask_read", ask_read)
    asked = _answer(monkeypatch, "Add new binary to project")
    assert win.load_eeprom_read(_eeprom15(), "ee")
    assert "Add as a new version" not in asked[0]["texts"]  # no EEPROM yet
    assert len(doc.project.sets) == 2
    assert co.injected(doc.project, fl.id) == {"eeprom": _eeprom15()}
