# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""What the flasher counts as "changed" in a project's tab: the version the
control unit holds (last flashed, else the original), not the file as the tab
was opened -- which is the latest version again each time the tab is rebuilt,
so replacing the latest version from an external file left no changes to
write. Offscreen Qt; synthetic C5 cluster images."""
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


@pytest.fixture(autouse=True)
def _own_settings(isolated_qsettings):
    """Settings to a file of the test's own (conftest)."""


@pytest.fixture
def win(tmp_path, monkeypatch):
    QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    monkeypatch.setenv(_as.ENV_DIR, str(tmp_path / "recovery"))
    from ovtsuite import gui
    monkeypatch.setattr(gui.Workspace, "show_file_info",
                        lambda self, *a, **k: None)
    for kind in ("information", "warning", "critical"):
        monkeypatch.setattr(QtWidgets.QMessageBox, kind,
                            staticmethod(lambda *a, **k: 0))
    w = gui.MainWindow()
    w.clear_closed()
    w.show()
    yield w
    w.close_discarding()


def _press_insert(monkeypatch):
    """Answer the Insert dialog with its Insert button."""
    monkeypatch.setattr(QtWidgets.QMessageBox, "exec", lambda self: (
        self.__dict__.setdefault("_hit", [b for b in self.buttons()
                                          if b.text() == "Insert"][0]), 0)[1])
    monkeypatch.setattr(QtWidgets.QMessageBox, "clickedButton",
                        lambda self: self.__dict__.get("_hit"))


def _file(tmp_path, name, base, at):
    img = bytearray(base)
    img[at] ^= 0xFF
    f = tmp_path / name
    f.write_bytes(bytes(img))
    return str(f), bytes(img)


def _insert_at_head(win, path):
    from ovtsuite import gui_original as go
    ref = win.current.project_ref
    assert go.insert_version(win, ref.doc, ref.sid, ref.bid,
                             ref.branch.head, path=path)
    return win.current


def _asked(win, monkeypatch):
    """Press Write in the cluster flasher and return what the confirmation was
    given: ``(baseline, image, since)``; nothing is written."""
    from ovtsuite.flash import gui_flash
    seen = []

    def confirm(self, what, original, image, lines, since="the file was opened"):
        seen.append((bytes(original), bytes(image), since, lines))
        return None
    monkeypatch.setattr(gui_flash.FlashDialog, "_confirm_vdo_write", confirm)
    win._flash_source = win.current
    d = gui_flash.FlashDialog(win)
    try:
        d._start_vdo("write", "COM1", False)
    finally:
        d.close()
    assert len(seen) == 1
    return seen[0]


def test_a_latest_version_inserted_from_a_file_has_changes_from_the_one_before(
        win, tmp_path, monkeypatch):
    """The bug: the tab is rebuilt from the new latest version, so the
    flasher's baseline (the file as opened) was that same version and nothing
    counted as changed."""
    base = _variant(True)
    assert win.load_from_image(base, "read")
    path, img = _file(tmp_path, "older.bin", base, 0x52)
    _press_insert(monkeypatch)
    tab = _insert_at_head(win, path)
    assert tab.primary.original == img          # (why the session says none)
    assert bytes(tab.primary.binfile.data) == img
    baseline, image, since, lines = _asked(win, monkeypatch)
    assert baseline == base                     # the original: not the new file
    assert sum(a != b for a, b in zip(baseline, image)) > 0
    assert "the original" in since
    assert "nothing edited" not in lines


def test_the_flashed_version_is_what_the_cluster_holds(win, tmp_path,
                                                       monkeypatch):
    from ovtsuite import gui_project as gp
    base = _variant(True)
    assert win.load_from_image(base, "read")
    p1, img1 = _file(tmp_path, "one.bin", base, 0x52)
    _press_insert(monkeypatch)
    _insert_at_head(win, p1)
    gp.mark_flashed(win, win.current, "cluster EEPROM")     # img1 is in the car
    p2, img2 = _file(tmp_path, "two.bin", img1, 0x60)
    tab = _insert_at_head(win, p2)
    assert bytes(tab.primary.binfile.data) == img2
    baseline, image, since, _lines = _asked(win, monkeypatch)
    assert baseline == img1                     # not the original, not img2
    assert "last flashed" in since
    changed = [i for i, (a, b) in enumerate(zip(baseline, image)) if a != b]
    assert 0x60 in changed and 0x52 not in changed  # (the checksum follows)


def test_a_file_that_is_no_project_keeps_the_file_as_opened(win, tmp_path,
                                                            monkeypatch):
    from ovtsuite.flash import baseline
    path = tmp_path / "plain.bin"
    path.write_bytes(_variant(True))
    assert win.open_path(str(path))
    tab = win.current
    assert getattr(tab, "project_ref", None) is None
    win._flash_source = tab
    got, since = baseline.changes_baseline(win, tab.primary)
    assert got == tab.primary.original and since == "the file was opened"
