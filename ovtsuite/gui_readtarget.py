# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""A finished read into a binary the project already has.

After a read the "Read complete" prompt (:func:`gui_project.ask_read`) offers,
when the project in front holds a binary of the same control unit type, to add
the read to it:

* **as a new version** -- on top of the latest version of the binary's branch
  (the one open in front, else its active one);
* **as a branch** -- a new branch forked from that latest version, holding the
  read as its first version.

In the prompt each is one button: plain when exactly one binary qualifies, a
button with a menu of the binaries when several do (:func:`add_button`).

Which binaries qualify is the question :func:`gui_original.version_images`
answers for an inserted file: the read must be identified as the binary's
platform (``platforms.identify``) and be the same software layout -- the same
parts, the same sizes. A read that is no such binary's is not offered.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Optional

from PySide6 import QtWidgets

from .project import delta as _d

VERSION, BRANCH = "version", "branch"


class Cancelled(ValueError):
    """The user cancelled adding the read (nothing to report): ask again."""


@dataclass
class Target:
    """One binary (set) a read can be added to, and the branch it goes on."""
    sid: str
    bid: str
    name: str                   # the binary's name
    branch: str                 # the branch's name
    after: str                  # that branch's latest version (checkpoint id)
    images: dict = field(repr=False, default_factory=dict)
    source: dict = field(default_factory=dict)
    changed: int = 0            # bytes that differ from the latest version
    note: str = ""              # "same software" / "software X (read: Y)"

    @property
    def label(self) -> str:
        what = ("identical to its latest version" if not self.changed
                else "%s byte%s differ" % (format(self.changed, ","),
                                          "" if self.changed == 1 else "s"))
        return "%s · %s — %s%s" % (
            self.name, self.branch, what, ", " + self.note if self.note else "")


class Targets(list):
    """The binaries a read fits (best first); ``chosen`` is the one the
    prompt's list had selected when a button was pressed."""
    chosen: Optional[Target] = None


def _working_branch(win, doc, s):
    """The branch of set ``s`` a read goes on: the one the tab in front
    shows, when it is of ``s``, else the set's active one."""
    ref = getattr(getattr(win, "current", None), "project_ref", None)
    if ref is not None and ref.doc is doc and ref.sid == s.id:
        try:
            if ref.branch is not None:
                return ref.branch
        except KeyError:
            pass
    return s.active


def _note(s, facts) -> str:
    """How the read's software compares with what the binary was imported as."""
    have = (s.identity or {}).get("software", "")
    got = (facts or {}).get("software", "")
    if have and got:
        return "same software" if have == got else \
            "other software (%s)" % got
    return ""


def find(win, doc, data: bytes, name: str, eeprom: Optional[bytes] = None) -> Targets:
    """The binaries of ``doc``'s project that ``data`` (a read) can be added
    to, the one open in front first. Empty when the read is not recognised or
    the project holds none of its type."""
    from . import gui_original as _orig
    from .platforms.identify import identify_read
    out = Targets()
    try:
        ident = identify_read(bytes(data))
    except Exception:                                   # noqa: BLE001
        return out
    if not ident.known:
        return out
    proj = doc.project
    front = getattr(getattr(getattr(win, "current", None), "project_ref", None),
                    "sid", None)
    for s in sorted(proj.sets, key=lambda x: x.id != front):
        if s.platform != ident.platform:
            continue
        b = _working_branch(win, doc, s)
        if b is None:
            continue
        try:
            images, source = _orig.version_images(proj, s.id, b.head, name,
                                                  bytes(data))
            base = proj.state(s.id, b.head)
            n = _d.changed_bytes(_d.diff(base, dict(base, **images)))
        except Exception:                               # noqa: BLE001
            continue                    # another size / parts: another software
        out.append(Target(s.id, b.id, s.name, b.name, b.head, images, source,
                          n, _note(s, ident.facts)))
    return out


def find_eeprom(win, doc, data: bytes, platform: str) -> Targets:
    """The EEPROM sets (companions, platform ``platform``) of ``doc``'s
    project an EEPROM read ``data`` can be added to, on each one's working
    branch: the one in front first (or the one the flash in front links),
    then the rest. Its ``images`` stay empty -- :func:`add` is given the
    EEPROM as ``eeprom``. A set holding an EEPROM of another size is left out."""
    from .project import companions as _co
    out = Targets()
    proj = doc.project
    ref = getattr(getattr(win, "current", None), "project_ref", None)
    front = getattr(ref, "sid", None) if ref is not None and ref.doc is doc else None
    if front is not None:
        linked = _co.links(proj, front).get("eeprom")
        if linked is not None:
            front = linked.id
    for s in sorted(proj.sets, key=lambda x: x.id != front):
        if s.platform != platform:
            continue
        b = _working_branch(win, doc, s)
        m = _co.main_member(s)
        if b is None or m is None or m.id != "eeprom":
            continue
        try:
            have = proj.state(s.id, b.head).get(m.id)
        except Exception:                               # noqa: BLE001
            continue
        if have is not None and len(have) != len(data):
            continue
        n = (len(data) if have is None
             else sum(x != y for x, y in zip(have, data)))
        used = ", ".join(f.name for f in _co.flashes_using(proj, s.id))
        out.append(Target(s.id, b.id, s.name, b.name, b.head, {}, {}, n,
                          "EEPROM of %s" % used if used else ""))
    return out


def _elapsed(secs: float) -> str:
    secs = int(secs)
    h, rem = divmod(secs, 3600)
    m, sec = divmod(rem, 60)
    return ("%d:%02d:%02d" % (h, m, sec)) if h else ("%d:%02d" % (m, sec))


def read_size(data) -> int:
    """How many bytes a read moved: ``len(data)``, except that a native
    container (the EDC16 and cluster reads arrive as one) is compressed, so
    its stored length says nothing -- the sizes of the image blocks it holds
    are counted instead (not the metadata, log or definition)."""
    try:
        from . import container as _c
        if _c.is_container(data):
            blocks = _c.Container.from_bytes(bytes(data)).blocks
            image = (_c.BLOCK_EXTERNAL, _c.BLOCK_BOOT, _c.BLOCK_PROGRAM,
                     _c.BLOCK_CAL, _c.BLOCK_MPC, _c.BLOCK_EEPROM)
            n = sum(b.size for b in blocks if b.type in image)
            if n:
                return n
    except Exception:
        pass
    return len(data)


def lead_line(size: int, took: Optional[float], label: str = "",
              shown: Optional[int] = None) -> str:
    """"Read 2.0 MB in 1:42 (20.0 KB/s)", the bold line over the "Read
    complete" prompt; "" when the time is not known. ``size`` is every byte
    the read moved (for the speed); ``shown`` the size said, when that is only
    part of it (a flash + EEPROM backup says the flash's); ``label`` follows
    the size (" flash + EEPROM")."""
    if took is None or took < 0:
        return ""
    big = size if shown is None else shown
    if big >= 1 << 20:
        amount = "%.1f MB" % (big / float(1 << 20))
    elif big >= 1 << 10:
        amount = "%.0f KB" % (big / 1024.0)
    else:
        amount = "%d bytes" % big
    amount += label
    rate = ""
    if took >= 1 and size:
        bps = size / float(took)
        rate = " (%s)" % ("%.1f KB/s" % (bps / 1024.0) if bps >= 1024
                          else "%d B/s" % bps)
    return "Read %s in %s%s" % (amount, _elapsed(took), rate)


def with_timing(source: Optional[dict], size: int, took: Optional[float]) -> dict:
    """``source`` with what the read took, kept in the checkpoint's source."""
    out = dict(source or {})
    if took is not None and took >= 0:
        out["read_seconds"] = round(float(took), 1)
        out["read_bytes"] = int(size)
    return out


_TITLES = {VERSION: "Add as a new version", BRANCH: "Add as a branch"}
_WHAT = {VERSION: "on top of the latest version of",
         BRANCH: "as a new branch forked from the latest version of"}


def add_button(box: QtWidgets.QMessageBox, mode: str, targets: Targets,
               picked: list) -> QtWidgets.QPushButton:
    """The "Add as a new version" / "Add as a branch" button of ``box``: plain
    when ``targets`` holds one binary (its tooltip names it), else with a menu
    of the binaries -- a greyed title, then one entry each -- whose pick is
    appended to ``picked`` as ``(mode, target)`` and closes the box."""
    title = _TITLES[mode]
    btn = QtWidgets.QPushButton(title, box)
    if len(targets) == 1:
        btn.setToolTip("Add the read %s %s." % (_WHAT[mode], targets[0].label))
    else:
        btn.setToolTip("Pick the binary from the menu: the read goes %s it."
                       % _WHAT[mode])
        menu = QtWidgets.QMenu(btn)
        head = menu.addAction("%s to:" % title)
        head.setEnabled(False)
        menu.addSeparator()
        for t in targets:
            act = menu.addAction(t.label)
            act.triggered.connect(
                lambda _c=False, t=t: (picked.append((mode, t)), box.accept()))
        btn.setMenu(menu)
    box.addButton(btn, QtWidgets.QMessageBox.ButtonRole.ActionRole)
    return btn


def _settle_unsaved(win, tab, set_name: str, branch_name: str) -> None:
    """The tab the read would become the latest version of has unsaved
    changes: save them first (they become a version, the read goes on top),
    discard them (the tab then shows the read), or cancel (:class:`Cancelled`)."""
    SB = QtWidgets.QMessageBox.StandardButton
    box = QtWidgets.QMessageBox(
        QtWidgets.QMessageBox.Icon.Warning, "Unsaved changes",
        "The tab of %s (%s) has unsaved changes, and the read would become "
        "its latest version." % (set_name, branch_name),
        SB.Save | SB.Discard | SB.Cancel, win)
    box.setInformativeText(
        "Save them first (they are kept as a version, with the read on top), "
        "or discard them? (Cancel goes back, to add the read as a branch "
        "instead, say.)")
    box.button(SB.Save).setText("Save changes first")
    box.button(SB.Discard).setText("Discard changes")
    box.setDefaultButton(SB.Save)
    r = box.exec()
    if r == SB.Save:
        if not tab.save_checked(tab_only=True) or tab.is_dirty():
            raise Cancelled("not saved")
    elif r != SB.Discard:
        raise Cancelled("cancelled")


def add(win, doc, target: Target, mode: str, data: bytes, name: str,
        eeprom: Optional[bytes] = None, source: Optional[dict] = None,
        what: str = "Read"):
    """Add the read to ``target`` as a new ``mode`` (:data:`VERSION` /
    :data:`BRANCH`) and open it. Returns the tab. ValueError, with a sentence
    to show, when it cannot be done (nothing has then been changed)."""
    from . import gui_project as _gp
    from .project import importers as _imp
    proj = doc.project
    s = proj.set(target.sid)
    b = s.branch(target.bid)
    if b is None or s.checkpoint(target.after) is None:
        raise ValueError("The binary changed while the read was open; add "
                         "the read some other way.")
    if not target.changed and not eeprom:
        raise ValueError(
            "The read is identical to the latest version of %s (%s). There "
            "is nothing to add." % (s.name, b.name))
    tab = next((t for t in doc.tabs(win) if t.project_ref.sid == s.id
                and t.project_ref.bid == b.id), None)
    if mode == VERSION and tab is not None and tab.is_dirty():
        _settle_unsaved(win, tab, s.name, b.name)       # Cancelled: ask again
        if b.head != target.after:      # saved: the read goes on top of that
            target.after = b.head
    label = "%s %s" % (what, time.strftime("%Y-%m-%d %H:%M"))
    src = dict(target.source or {})
    src.update(source or {})
    images = dict(target.images)
    if eeprom is not None:
        _imp._ensure_members(proj, s, [_imp._member("eeprom", "eeprom",
                                                    s.platform)])
        images["eeprom"] = bytes(eeprom)
    if mode == BRANCH:
        nb = proj.fork(s.id, label, at=target.after)
        try:
            c = proj.commit(s.id, nb.id, images, label=label, kind="read",
                            source=src)
        except Exception:                               # noqa: BLE001
            proj.delete_branch(s.id, nb.id)
            raise
        if c is None:
            proj.delete_branch(s.id, nb.id)
            raise ValueError("The read is identical to the latest version of "
                             "%s. There is nothing to add." % s.name)
        bid = nb.id
    else:
        c = proj.commit(s.id, b.id, images, label=label, kind="read",
                        source=src)
        if c is None:
            raise ValueError("The read is identical to the latest version of "
                             "%s. There is nothing to add." % s.name)
        bid = b.id
        if tab is not None:
            _gp.reload_tab(tab)
    ws = _gp.open_branch(win, doc, s.id, bid)
    for t in doc.tabs(win):
        win._workspace_changed(t)
    _gp.refresh_panel(win)
    return ws
