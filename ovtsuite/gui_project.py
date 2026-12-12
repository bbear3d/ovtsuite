# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""``.ovt`` projects in the main window (docs/OVT_CONTAINER.md, section 10).

A project's binary sets (ECU, TCU, ...) open as tabs of their own, one per
set and branch, labelled with the project's name. Each tab edits its branch
through an ordinary :class:`~ovtsuite.session.TunerSession` opened from a
working file (:mod:`ovtsuite.project.sessionbridge`), so every editor and tool
works unchanged; saving commits the tab back to the project as a checkpoint
and writes the ``.ovt``.

* Opening a project opens the tabs it had open last time on this computer, or
  every set (on its active branch) the first time. Anything not open can be
  opened from the Project panel or File > Open from project.
* A project tab's comparison is the as-read original of its branch, unless
  another is picked.
* Save writes the whole project (every edited tab of it); Save this branch only
  commits just the current tab.
* Crash recovery: each open project keeps an auto-save entry
  (:mod:`ovtsuite.project.autosave`), discarded on a proper exit.

The window code reaches this module through a handful of hooks; everything
about projects lives here.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from typing import List, Optional, Tuple

from PySide6 import QtCore, QtGui, QtWidgets

from . import branding
from . import gui_saving as _sv
from .appsettings import settings as _settings
from .gui_autohide import AutoHideDock
from .project import Project, is_project
from .project import archive as _ar
from .project import autosave as _as
from .project import exporters as _ex
from .project import hardware as _hw
from .project import sessionbridge as _sb
from .project.project import HistoryError

#: a project tab's "path": the .ovt, then the set and branch it shows
REF_SEP = "#ovt:"
#: QSettings group: which tabs each project had open, keyed by project id
STATE_KEY = "projects/open_tabs/%s"
#: how often open projects are auto-saved for crash recovery (ms)
AUTOSAVE_MS = 60_000
#: a tab's definition snapshot is stored this long after it opens, while the
#: user is idle -- not at exit (:func:`keep_definition`)
DEFN_IDLE_MS = 5_000
#: on exit, definitions not yet in the .ovt are written only into a file no
#: bigger than this; a bigger one gets them at its next save or close
EXIT_DEFN_MAX = 32 * 1024 * 1024


# ------------------------------------------------------------------ refs
def make_ref(path: str, sid: str, bid: str) -> str:
    return "%s%s%s/%s" % (os.path.abspath(path), REF_SEP, sid, bid)


def parse_ref(ref) -> Optional[Tuple[str, str, str]]:
    """``(ovt path, set id, branch id)`` of a project tab's path, else None."""
    if not ref or REF_SEP not in str(ref):
        return None
    path, rest = str(ref).split(REF_SEP, 1)
    sid, _, bid = rest.partition("/")
    return path, sid, bid


def exists(path) -> bool:
    """``os.path.exists`` that also understands a project tab's path."""
    got = parse_ref(path)
    if got is not None:
        return os.path.exists(got[0])
    return bool(path) and os.path.exists(path)


def real_path(path):
    got = parse_ref(path)
    return got[0] if got is not None else path


# ------------------------------------------------------------- documents
class ProjectDoc:
    """One open project: the :class:`Project`, where it lives, its working
    files and its crash-recovery entry."""

    def __init__(self, project: Project, path: Optional[str]):
        self.project = project
        try:
            # EEPROM / MPC members of an older project become companion sets
            # (not opened in tabs); saved with the project's next save
            from .project import companions as _co
            _co.split_all(project)
        except Exception:
            pass
        self.path = os.path.abspath(path) if path else None
        self.tmpdir = tempfile.mkdtemp(prefix="ovt-project-")
        self.saver = _as.AutoSaver(project)
        #: the information prompt for a new project was shown (or the project
        #: already existed) -- the first Save does not ask again
        self.info_asked = path is not None

    @property
    def title(self) -> str:
        if self.project.name:
            return self.project.name
        if self.path:
            return os.path.splitext(os.path.basename(self.path))[0]
        return "Untitled project"

    def tabs(self, win) -> list:
        return [ws for ws in win.workspaces()
                if getattr(ws, "project_ref", None) is not None
                and ws.project_ref.doc is self]

    def is_dirty(self, win) -> bool:
        return self.project.modified_since_save or any(
            ws.is_dirty() for ws in self.tabs(win))

    def close(self):
        """The project's last tab went, the user having been asked: drop the
        crash-recovery entry and the working files."""
        try:
            self.saver.discard()
        except Exception:
            pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)


class ProjectRef:
    """What a project tab shows: a branch of a set of a project."""

    def __init__(self, doc: ProjectDoc, sid: str, bid: str, workfile: str):
        self.doc = doc
        self.sid = sid
        self.bid = bid
        self.workfile = workfile
        #: ``{role: bytes}`` of the linked companions' heads this tab was
        #: opened (or last refreshed) with: a save commits a companion part
        #: only when the tab's copy differs from it (project.companions)
        self.comp_base = {}

    @property
    def set(self):
        return self.doc.project.set(self.sid)

    @property
    def branch(self):
        return self.set.branch(self.bid)

    def ref(self) -> Optional[str]:
        return make_ref(self.doc.path, self.sid, self.bid) if self.doc.path \
            else None


def docs(win) -> List[ProjectDoc]:
    if "_ovt_docs" not in win.__dict__:
        win.__dict__["_ovt_docs"] = []
    return win.__dict__["_ovt_docs"]


def doc_of(ws) -> Optional[ProjectDoc]:
    ref = getattr(ws, "project_ref", None)
    return ref.doc if ref is not None else None


def _find_doc(win, path) -> Optional[ProjectDoc]:
    key = os.path.normcase(os.path.abspath(path))
    for d in docs(win):
        if d.path and os.path.normcase(d.path) == key:
            return d
    return None


# --------------------------------------------------------------- labels
def tab_label(ws, base: str) -> str:
    """``A6 ▸ ECU · Stage 1  …`` -- the project and set in front of what the
    tab would say anyway."""
    ref = ws.project_ref
    try:
        b = ref.branch
        what = "%s · %s" % (ref.set.name, b.name if b else "?")
    except KeyError:
        what = "?"
    badge = base.split("  ", 1)[0]
    rest = base.split("  ↔  ", 1)
    dirty = "*" if ws.is_dirty() else ""
    out = "%s  %s ▸ %s%s" % (badge, ref.doc.title, what, dirty)
    if len(rest) > 1:
        out += "  ↔  " + rest[1]
    return out


def title_label(doc) -> str:
    """``A6 [A6-stage2.ovt]`` -- the project's name and the file it is in
    (so a Save As shows); the file name alone when it is the name."""
    if not doc.path:
        return "%s [not saved]" % doc.title if doc.project.name else doc.title
    fn = os.path.basename(doc.path)
    if os.path.splitext(fn)[0].lower() == doc.title.lower():
        return fn
    return "%s [%s]" % (doc.title, fn)


def window_title(ws) -> str:
    """``A6 [A6-stage2.ovt] ▸ ECU · Stage 1 *`` -- the project and its file,
    set and branch in front, and whether the project has anything unsaved."""
    ref = ws.project_ref
    doc = ref.doc
    return "%s ▸ %s · %s%s" % (title_label(doc), ref.set.name, ref.branch.name,
                              " *" if doc.is_dirty(ws.win) else "")


def tab_tooltip(ws, base: str) -> str:
    ref = ws.project_ref
    lines = base.split("\n")
    where = ref.doc.path or "not saved yet"
    lines = [l for l in lines if not l.startswith("Primary:")]
    lines.insert(1, "Project: %s  (%s)" % (ref.doc.title, where))
    vehicle = ref.doc.project.vehicle()
    if vehicle:
        lines.insert(2, "Vehicle: %s" % vehicle)
    try:
        lines.insert(3 if vehicle else 2,
                     "Set: %s, branch %s" % (ref.set.name, ref.branch.name))
        ft = flashed_text(ref.doc.project, ref.sid)
        if ft:
            lines.append(ft)
        hw = hardware_text(ref.doc.project, ref.sid, ref.branch.head, ws.is_dirty())[0]
        if hw:
            lines.append(hw)
    except (KeyError, AttributeError):
        pass
    return "\n".join(lines)


# ---------------------------------------------------------------- opening
def open_project(win, path, new_tab=False) -> bool:
    """Open the project at ``path``: the tabs it had open last time, or every
    set the first time. A project already open just shows its tabs."""
    there = _find_doc(win, path)
    if there is not None:
        tabs = there.tabs(win)
        if tabs:
            win.show_workspace(tabs[0])
            return True
        doc = there
    else:
        from .gui_files import lock_project
        if not lock_project(win, path):
            return False
        from .gui_files import unlock_project
        try:
            proj = Project.load(path)
        except _ar.UnsupportedFeature as ex:
            unlock_project(win, path)
            QtWidgets.QMessageBox.warning(win, "Open project", str(ex))
            return False
        except Exception as ex:
            unlock_project(win, path)
            QtWidgets.QMessageBox.critical(
                win, "Open project", "%s could not be opened:\n%s"
                % (os.path.basename(path), ex))
            return False
        doc = ProjectDoc(proj, path)
        docs(win).append(doc)
        _report_damage(win, doc)
    from .recent import add_recent
    add_recent(doc.path)
    targets = _last_tabs(doc) or [(s.id, s.active.id) for s in doc.project.sets
                                  if s.active is not None]
    opened = 0
    for sid, bid in targets:
        if open_branch(win, doc, sid, bid) is not None:
            opened += 1
    if not opened and not doc.tabs(win):
        if not doc.project.sets:
            QtWidgets.QMessageBox.information(
                win, "Open project", "%s holds no binaries yet." % doc.title)
        _drop_doc(win, doc)
        return False
    remember(win, doc)
    show_panel(win)
    return True


def _report_damage(win, doc):
    rep = doc.project.report
    bits = []
    if rep.damaged:
        bits.append("%d damaged entr%s" % (len(rep.damaged),
                                           "y" if len(rep.damaged) == 1 else "ies"))
    if rep.missing:
        bits.append("%d missing entr%s" % (len(rep.missing),
                                           "y" if len(rep.missing) == 1 else "ies"))
    if rep.signature.status == "invalid":
        bits.append("an invalid signature")
    if bits:
        QtWidgets.QMessageBox.warning(
            win, "Project damaged",
            "%s has %s. Everything that does not depend on the damaged data "
            "opens normally; the history panel marks versions that can't be "
            "rebuilt.\n\n%s" % (doc.title, " and ".join(bits),
                                "\n".join((rep.damaged + rep.missing)[:12])))


def open_branch(win, doc, sid, bid, ws=None):
    """A tab showing branch ``bid`` of set ``sid`` (an open one is brought
    forward). Returns the tab, or None."""
    for t in doc.tabs(win):
        if t.project_ref.sid == sid and t.project_ref.bid == bid:
            win.show_workspace(t)
            return t
    if ws is None:
        cur = win.current
        ws = cur if (cur is not None and cur.is_empty()) else win._add_workspace()
    if not load_into(ws, doc, sid, bid):
        if ws.is_empty() and win.tabs.count() > 1:
            win._remove_workspace(ws, remember=False)
        return None
    defer_definition(ws)
    remember(win, doc)
    refresh_panel(win)
    return ws


def _flash_companion(proj, sid) -> bool:
    """An MPC set that a flash set links: it is that flash's internal flash,
    not a file of its own to explain or open in the hex editor."""
    from .project import companions as _co
    try:
        return (proj.set(sid).platform == "edc16mpc"
                and bool(_co.flashes_using(proj, sid)))
    except Exception:
        return False


def _work_name(doc, s) -> str:
    """A set's working-file name: "<project> - <set>", or just the project's
    name when the set is called the same (a project made from one file,
    whose set takes the file's name)."""
    if (s.name or "").strip().lower() == (doc.title or "").strip().lower():
        return doc.title
    return "%s - %s" % (doc.title, s.name)


def load_into(ws, doc, sid, bid) -> bool:
    """Load branch ``bid`` of set ``sid`` into tab ``ws``."""
    proj = doc.project
    try:
        s = proj.set(sid)
        b = s.branch(bid)
        state = proj.state(sid, b.head)
    except (KeyError, AttributeError, HistoryError) as ex:
        QtWidgets.QMessageBox.warning(
            ws, "Open from project", "That branch can't be opened: %s" % ex)
        return False
    log = _sb.history_text(proj, sid, b.head)
    # a set whose own definition replaces the module's maps (a WinOLS project
    # opened as stored): the module would identify the binary and build a
    # parameter tree that is thrown away, so it is not asked to
    only = _definition_only(proj, sid)
    defn = None if only else _sb.definition_for(proj, sid, bid, state)
    located, reshaped = None, []
    if not only and not _defn_fits(proj, sid, state, defn):
        located = _locate_on_original(ws, doc, sid, b, state, reshaped)
        if located is not None:
            defn = located
    from .project import companions as _co
    comp_base = _co.injected(proj, sid)     # what the working file will carry
    ext, data = _sb.working_file(proj, sid, state, defn=defn, log=log)
    work = _sb.write_working_file(doc.tmpdir, _work_name(doc, s),
                                  ext, data, log=log)
    try:
        loaded = ws._load_session(
            work, title="Opening %s" % s.name,
            loader=_definition_only_loader(work) if only else None)
    except Exception as ex:
        QtWidgets.QMessageBox.critical(ws, "Open from project", str(ex))
        return False
    if located is not None and getattr(loaded, "defn_state", "") == "used":
        # stored as this branch's own once the tab is idle (keep_definition)
        loaded._defn_from_original = True
        if reshaped:
            # tables resized in the tune: their size follows its headers
            from . import resize as _rz
            try:
                _rz.adopt_headers(loaded, reshaped)
            except Exception:
                pass
    why = _apply_definition(proj, sid, loaded)
    quiet = getattr(ws, "_quiet", False)
    ws._quiet = True                    # one project, not one popup per set
    try:
        # adopt_primary takes it up (and lets go of a project shown before)
        ws._pending_project_ref = ProjectRef(doc, sid, bid, work)
        ws._pending_project_ref.comp_base = comp_base
        ws.adopt_primary(loaded, work)
    finally:
        ws._quiet = quiet
    from . import platforms as _pf
    if not quiet and (_pf.is_eeprom(getattr(loaded, "platform", ""))
                      or _pf.is_eeprom(s.platform)):
        # an ECU's EEPROM on its own opens in the EEPROM editor (every time
        # it is opened, not just the first), not the hex editor
        # (only the tab in front: several EEPROMs opened at once would stack
        # one modal editor on another)
        QtCore.QTimer.singleShot(
            0, lambda: ws.primary is loaded and ws.win.current is ws
            and ws.open_own_eeprom_editor())
    elif _flash_companion(proj, sid):
        pass        # an MPC that goes with a flash: no popup, no hex editor
    elif not quiet and getattr(loaded, "support", "full") not in ("full", "definition"):
        # what the binary is and which module would support it: once per set
        # while the project is open (not for every tab, nor at start-up)
        told = doc.__dict__.setdefault("_limited_told", set())
        if sid not in told:
            told.add(sid)
            QtCore.QTimer.singleShot(
                0, lambda: ws.primary is loaded
                and ws._explain_limited_support(loaded))
    from .recent import remove_recent
    remove_recent(work)                 # the working file is never "recent"
    ws._rebuild_recent()
    _name(ws)
    # Compared with the set's original -- once there is something else to
    # compare: a branch that is still only its original (a new project) has
    # no comparison until its first save (_commit sets it then).
    root = s.root_of(b.head)
    if root is not None and root.id != b.head:
        compare_with_checkpoint(ws, root.id, quiet=True)
    ws.win._workspace_changed(ws)
    ws.statusBar().showMessage(why or
        "Opened %s ▸ %s · %s%s%s" % (
            doc.title, s.name, b.name,
            " (parameters located on the original version)"
            if getattr(loaded, "_defn_from_original", False) else "",
            " -- the module's built-in maps are not loaded (right-click in the parameter tree > Load the "
            "module's built-in maps)" if only and module_defines(ws.win, doc, sid)
            else ""), 8000)
    return True


def _definition_only(proj, sid) -> bool:
    """Whether set ``sid`` shows its own definition INSTEAD of the module's
    maps (``definition["use"] == "instead"``): the module's family search and
    parameter tree are then not built when it opens."""
    main = _sb._main_member(proj, sid)
    return bool(main is not None and main.definition
                and main.definition.get("use") == "instead")


def _definition_only_loader(path):
    """A ``Workspace._load_session`` loader: the session without the module's
    parameter tree (``TunerSession(definition_only=True)``)."""
    from .session import TunerSession
    return lambda report: TunerSession(path, progress=report, definition_only=True)


def builtin_maps_hidden(win, ws) -> bool:
    """Whether tab ``ws`` shows its project's definition without the module's
    built-in maps, which the module could list (right-click in the parameter tree > Load the module's
    built-in maps)."""
    ref = getattr(ws, "project_ref", None)
    if ref is None or getattr(ws, "primary", None) is None:
        return False
    if not _definition_only(ref.doc.project, ref.sid):
        return False
    return module_defines(win, ref.doc, ref.sid)


def load_builtin_maps(win, ws) -> bool:
    """The parameter tree's right-click Load the module's built-in maps: the module identifies the
    binary and builds its parameter tree, listed beside the project's
    definition (what the open as stored left out). A few seconds; the set's
    tabs reopen."""
    ref = getattr(ws, "project_ref", None)
    if ref is None:
        return False
    return hide_builtin_maps(win, ref.doc, ref.sid, False)


def _defn_fits(proj, sid, state, blob) -> bool:
    """True when the stored definition ``blob`` will open ``state``."""
    if not blob:
        return False
    main = _sb._main_member(proj, sid)
    data = state.get(main.id) if main is not None else None
    if data is None:
        return True                     # nothing to judge by: let it try
    from . import defn as _defn
    return _defn.usable(blob, _sb.set_platform(proj, sid, state),
                        bytes(data)) is None


def _locate_on_original(ws, doc, sid, branch, state, reshaped=None):
    """A definition for ``state`` (the branch head) made by identifying the
    branch's ORIGINAL version -- its root checkpoint -- so edited maps can't
    mislead detection. None when there is no separate original, it can't be
    rebuilt or identified, or the head's structure differs from it: the head
    is then identified on its own, as before. A table whose header the head
    changed (resized in the tune) does not count as a different structure:
    it is listed in ``reshaped`` for :func:`resize.adopt_headers`."""
    proj = doc.project
    s = proj.set(sid)
    try:
        root = s.root_of(branch.head)
        if root is None or root.id == branch.head:
            return None
        main = _sb._main_member(proj, sid)
        if main is None:
            return None
        head = state.get(main.id)
        rstate = proj.state(sid, root.id)
        orig = rstate.get(main.id)
        if head is None or orig is None or len(head) != len(orig) \
                or bytes(head) == bytes(orig):
            return None
        from . import defn as _defn
        platform = _sb.set_platform(proj, sid, state)
        if not _defn.supports(platform):
            return None
        ext, blob = _sb.working_file(proj, sid, rstate)
        path = _sb.write_working_file(
            doc.tmpdir, _work_name(doc, s) + " (original)", ext, blob)
        sess = ws._load_session(path, title="Locating parameters on the "
                                            "original version")
        if getattr(sess, "support", "") != "full":
            return None
        snap = _defn.build(sess, bytes(orig))
        if not snap:
            return None
        return _defn.rebase(snap, platform, bytes(orig), bytes(head),
                            reshaped=reshaped)
    except Exception:
        return None


def _apply_definition(proj, sid, session) -> str:
    """What the project adds to the set's model on every open: a packaged
    definition (an unrecognised binary's parameter tree, or tables beside a
    module's -- ovtsuite.xdf_session), then the user's own parameters
    (ovtsuite.userparams). Returns a note for the status bar ("" if none)."""
    note = _apply_packaged(proj, sid, session)
    # tables resized in this set: their size follows the bytes, whatever the
    # module's (re)built definition says (ovtsuite.resize)
    from . import resize as _rz
    try:
        lay = _rz.apply_from_project(proj, sid, session)
    except Exception as ex:
        lay = "The resized tables could not be read: %s" % ex
    note = "; ".join(x.rstrip(".") for x in (note, lay) if x)
    from . import userparams as _up
    try:
        more = _up.apply_from_project(proj, sid, session)
    except Exception as ex:
        more = "The user parameters could not be read: %s" % ex
    return "; ".join(x.rstrip(".") for x in (note, more) if x) + \
        ("." if note or more else "")


def _apply_packaged(proj, sid, session) -> str:
    """A packaged definition gives an unrecognised binary its parameter tree
    (ovtsuite.xdf_session), each table where the evidence places it. Returns
    a note for the status bar ("" if none)."""
    return _sb.apply_packaged_definition(proj, sid, session)


def _session_at(ws, cid, label):
    """A TunerSession of checkpoint ``cid`` of the tab's set.

    Another version of the same set has the same layout, so it shares the
    tab's own definition (``TunerSession.sibling``) instead of identifying
    and matching the image again -- the comparison costs no second load.
    Only a version of another size, or a platform whose definition can't
    be shared, is loaded in full."""
    ref = ws.project_ref
    proj = ref.doc.project
    state = proj.state(ref.sid, cid)
    main = _sb._main_member(proj, ref.sid)
    data = state.get(main.id) if main is not None else None
    if data is not None and ws.primary is not None:
        try:
            return ws.primary.sibling(bytes(data), label)
        except Exception:
            pass                        # load it in full below
    ext, blob = _sb.working_file(
        proj, ref.sid, state,
        defn=_sb.definition_for(proj, ref.sid, ref.bid, state))
    path = _sb.write_working_file(ref.doc.tmpdir, label, ext, blob)
    sess = ws._load_session(
        path, title="Loading %s" % label,
        loader=_definition_only_loader(path) if _definition_only(proj, ref.sid)
        else None)
    _apply_definition(proj, ref.sid, sess)
    sess.binfile.name = label           # not the working file's name
    return sess


def compare_with_checkpoint(ws, cid, quiet=False) -> bool:
    """One of the set's checkpoints as the tab's comparison."""
    ref = ws.project_ref
    s = ref.set
    c = s.checkpoint(cid)
    if c is None:
        return False
    # the root is what a tab starts out compared with: short, so the tab
    # label keeps room for the tab's own name
    label = "%s - %s" % (s.name, ("as read" if c.kind == "read" else "original")
                         if c.parent is None else c.label or c.kind)
    try:
        comp = _session_at(ws, cid, label)
    except Exception as ex:
        if not quiet:
            QtWidgets.QMessageBox.critical(
                ws, "Compare", "That version could not be rebuilt: %s" % ex)
        return False
    comp.version_of = {"id": cid, "label": c.label or c.kind, "ts": c.ts,
                       "path": None}
    ws.set_comparison(comp)
    if not quiet:
        ws.statusBar().showMessage(
            "Comparing against \"%s\" (%s)." % (c.label, c.ts.replace("T", " ")),
            8000)
    return True


def load_ref(ws, path) -> bool:
    """``Workspace._load_primary_into`` for a project tab's path (reopening a
    tab from history or from last session)."""
    got = parse_ref(path)
    if got is None:
        return False
    ovt, sid, bid = got
    win = ws.win
    doc = _find_doc(win, ovt)
    if doc is None:
        from .gui_files import lock_project, unlock_project
        if not lock_project(win, ovt):
            return False
        try:
            doc = ProjectDoc(Project.load(ovt), ovt)
        except Exception as ex:
            unlock_project(win, ovt)
            QtWidgets.QMessageBox.critical(ws, "Open project", str(ex))
            return False
        docs(win).append(doc)
    for t in doc.tabs(win):
        if t is not ws and t.project_ref.sid == sid and t.project_ref.bid == bid:
            win.show_workspace(t)
            return False
    ok = load_into(ws, doc, sid, bid)
    if ok:
        remember(win, doc)
        # the panel comes with the project -- reopened at startup or from
        # history too, collapsed again if it was (it was left hidden)
        show_panel(win)
    elif not doc.tabs(win):
        _drop_doc(win, doc)
    return ok


# --------------------------------------------------------- remembering
def _last_tabs(doc) -> List[Tuple[str, str]]:
    try:
        raw = _settings().value(STATE_KEY % doc.project.uid, "")
        items = json.loads(raw) if raw else []
    except Exception:
        return []
    out = []
    for it in items:
        try:
            s = doc.project.set(it["set"])
            if s.branch(it["branch"]) is not None:
                out.append((s.id, it["branch"]))
        except (KeyError, TypeError):
            continue
    return out


def remember(win, doc):
    """Which of ``doc``'s tabs are open, for next time it is opened."""
    tabs = [{"set": t.project_ref.sid, "branch": t.project_ref.bid}
            for t in doc.tabs(win)]
    if not tabs:
        return                          # closing the last tab keeps the list
    try:
        _settings().setValue(STATE_KEY % doc.project.uid, json.dumps(tabs))
    except Exception:
        pass


def session_project(ws) -> dict:
    """What last session's list keeps about a project tab's project (so the
    startup prompt can name it without opening it)."""
    ref = getattr(ws, "project_ref", None)
    if ref is None:
        return {}
    doc = ref.doc
    return {"project": doc.path, "project_title": doc.title,
            "vehicle": doc.project.vehicle(),
            "set_branch": "%s · %s" % (ref.set.name, ref.branch.name)}


def session_groups(entries) -> List[dict]:
    """Last session's tabs (``MainWindow.tab_session``) as the projects (and
    loose files) they belong to, in the order first seen: ``kind``
    ("project" or "file"), ``path``, ``title``, ``vehicle``, ``tabs`` (what
    each tab showed), ``indexes`` (into ``entries``) and ``ok`` (it can be
    reopened)."""
    groups: List[dict] = []
    by_path = {}
    for i, ent in enumerate(entries):
        primary = ent.get("primary")
        got = parse_ref(primary)
        if got is not None or ent.get("project"):
            path = ent.get("project") or got[0]
            g = by_path.get(os.path.normcase(os.path.abspath(path)))
            if g is None:
                g = {"kind": "project", "path": path,
                     "title": ent.get("project_title")
                     or os.path.splitext(os.path.basename(path))[0],
                     "vehicle": ent.get("vehicle", ""), "tabs": [],
                     "indexes": [], "ok": os.path.exists(path),
                     "platforms": []}
                by_path[os.path.normcase(os.path.abspath(path))] = g
                groups.append(g)
            label = ent.get("set_branch") or (ent.get("label") or "").split(
                "▸ ", 1)[-1]
            g["tabs"].append(label.strip())
            g["indexes"].append(i)
            g["platforms"].append(ent.get("platform"))
        else:
            groups.append({
                "kind": "file", "path": primary,
                "title": ent.get("label") or os.path.basename(primary or ""),
                "vehicle": "", "tabs": [], "indexes": [i],
                "ok": bool(primary) and os.path.exists(primary),
                "platforms": [ent.get("platform")]})
    return groups


# ----------------------------------------------------------------- saving
def _commit(ws, label="") -> bool:
    """Commit the tab's edits to its project (checksums corrected exactly as
    a file save corrects them). The .ovt is not written here."""
    from . import changelog as _cl
    ref = ws.project_ref
    proj = ref.doc.project
    head = ref.branch.head
    ws._sync_eeprom_to_primary()
    # a scratch file read straight back: no compression, fsync or .bak
    ws.primary.save(ref.workfile, durable=False)
    images, defn = _sb.read_back(proj, ref.sid, ref.workfile)
    from .project import companions as _co
    edits = {k[len(_co.PREFIX):]: images.pop(k) for k in list(images)
             if k.startswith(_co.PREFIX)}
    lines, named, renames = _sb.read_log(proj, ref.sid, head,
                                        _cl.read_text(ref.workfile))
    for cid, name in renames.items():
        proj.set_checkpoint_label(ref.sid, cid, name)
    kind, auto = "save", "save"
    patches = [l for l in lines if l.startswith("PATCH ")]
    if patches:
        kind = "patch"
        try:
            src = json.loads(patches[-1][6:]).get("source", "")
            # an accepted AI proposal is its own version: "AI: <title>"
            auto = src if src.startswith("AI: ") else "patch: %s" % src
        except ValueError:
            auto = "patch"
    # EEPROM edits are versions of their own: a save that changed only the
    # EEPROM (a paired one, or an EEPROM tab) is named for what changed in it,
    # and one that changed it among other things says so in its log
    if not (label or named) and kind == "save":
        before = proj.state(ref.sid, head)
        moved = {m for m, b in images.items() if before.get(m) != b}
        ee = next((m.id for m in ref.set.members if m.role == "eeprom"), None)
        if ee in moved:
            from . import gui_eeprompair as _pair
            what = _pair.describe_change(before.get(ee), images[ee])
            if moved == {ee}:
                auto = what
            else:
                lines = list(lines) + [what]
    proj.commit(ref.sid, ref.bid, images, label=label or named or auto,
                kind=kind, log=lines)
    # an EEPROM / MPC edited in this tab is a new version of that companion
    # (only a part that differs from the companion head the tab was opened
    # with: a stale tab does not put its old copy back)
    stale = _stale_roles(proj, ref, edits)
    touched = _co.commit_edits(proj, ref.sid, edits, base=ref.comp_base)
    ref.comp_base = {**ref.comp_base, **{r: bytes(b) for r, b in edits.items()
                                         if r not in stale}}
    # tables resized in the tab (ovtsuite.resize) go with the version
    from . import resize as _rz
    if _rz.mods(ws.primary):
        proj.set_layout_mods(ref.sid, _rz.mods(ws.primary))
    # no snapshot from this save (a structural edit, a value it can't carry):
    # drop the branch's old one rather than keep a stale definition about
    proj.set_cache(ref.sid, ref.bid, defn or None)
    _resync_log(ws)
    _name(ws)
    refresh_followers(ws, touched)
    if stale:
        try:                    # it was saved still showing an old companion
            reload_tab(ws)
        except Exception:
            pass
    # the first save of a new project: now there is an original to compare with
    if ws.comparison is None:
        root = ref.set.root_of(ref.branch.head)
        if root is not None and root.id != ref.branch.head:
            compare_with_checkpoint(ws, root.id, quiet=True)
    return True


def _stale_roles(proj, ref, edits) -> set:
    """Roles whose part in a saved tab is the (unedited) companion head the tab
    was opened with, while the companion has since moved on: the tab shows an
    old copy."""
    from .project import companions as _co
    out = set()
    for role, data in edits.items():
        c = _co.links(proj, ref.sid).get(role)
        base = ref.comp_base.get(role)
        if c is None or base is None or bytes(base) != bytes(data):
            continue
        head = _co.head_bytes(proj, c)
        if head is not None and bytes(head) != bytes(base):
            out.add(role)
    return out


def _tab_companion(ws, role):
    """The bytes the tab holds in its EEPROM / MPC part right now."""
    ee = getattr(ws, "_eeprom", None)
    if role == "eeprom" and ee is not None:
        return bytes(ee)
    name = next((n for n, r in _sb.REGION_ROLE.items() if r == role), None)
    try:
        for n, buf in ws.primary.region_buffers():
            if n == name:
                return bytes(buf)
    except Exception:
        pass
    return None


def _inject_companion(ws, role, data) -> bool:
    """Put ``data`` into the tab's EEPROM / MPC part as an (undoable) edit,
    leaving the rest of its unsaved edits as they are."""
    name = next((n for n, r in _sb.REGION_ROLE.items() if r == role), None)
    sess = ws.primary
    try:
        buf = sess.region_edit_buffer(name) if name else None
        if buf is None or len(buf) != len(data):
            return False
        with sess.transaction("companion updated"):
            sess.edit_region(name, 0, bytes(data))
    except Exception:
        return False
    if role == "eeprom" and getattr(ws, "_eeprom", None) is not None:
        ws._eeprom = bytes(data)
    return True


def sync_companions(ws) -> bool:
    """Bring tab ``ws`` (a flash set's) up to date with the heads of the
    companions it follows. A clean tab is reloaded. A tab with unsaved edits
    keeps them: only its EEPROM / MPC part is replaced, and only where the
    tab has not changed that part itself (a part the user edited here is kept,
    and saved over the companion's head with its own edit). True when
    something changed."""
    ref = ws.project_ref
    if ref is None or ws.primary is None:
        return False
    from .project import companions as _co
    proj = ref.doc.project
    try:
        heads = _co.injected(proj, ref.sid)
    except KeyError:
        return False
    if all(ref.comp_base.get(r) == h for r, h in heads.items()) \
            and set(ref.comp_base) <= set(heads):
        return False
    if not ws.is_dirty():
        reload_tab(ws)
        return True
    done = False
    for role, head in heads.items():
        base = ref.comp_base.get(role)
        if base is not None and bytes(base) == bytes(head):
            continue
        cur = _tab_companion(ws, role)
        if cur is not None and base is not None and bytes(cur) != bytes(base):
            continue                    # edited in this tab: kept
        if cur is not None and bytes(cur) == bytes(head) \
                or _inject_companion(ws, role, head):
            ref.comp_base[role] = bytes(head)
            done = True
    if done:
        ws.win._workspace_changed(ws)
    return done


def refresh_followers(ws, touched_sids=()) -> None:
    """Every tab showing a flash set that follows a companion changed by this
    save is brought up to date: the companions ``touched_sids`` (saved from a
    flash's tab), and the one this tab is itself, when it is one -- and the
    flashes that follow them, all of them (a flash is one of the touched, and
    others share a companion). A tab with unsaved edits keeps them and takes
    only the companion's part (:func:`sync_companions`); tabs of a
    companion saved from a flash's tab are reloaded when they are clean."""
    ref = ws.project_ref
    doc = ref.doc
    from .project import companions as _co
    proj = doc.project
    moved = set(touched_sids) | {ref.sid}
    sids = set(touched_sids)
    for cid in moved:
        sids |= {f.id for f in _co.flashes_using(proj, cid)}
    for t in doc.tabs(ws.win):
        if t is ws or t.project_ref.sid not in sids:
            continue
        try:
            if t.project_ref.sid in touched_sids:       # the companion's own tab
                if not t.is_dirty():
                    reload_tab(t)
            else:
                sync_companions(t)
        except Exception:
            pass


def _name(ws):
    """The tab's file name as dialogs and the title bar show it: the project
    and set, not the working file's."""
    ref = ws.project_ref
    if ref is not None and ws.primary is not None:
        try:
            ws.primary.binfile.name = _work_name(ref.doc, ref.set)
        except KeyError:
            pass


def _resync_log(ws):
    """The working file's change log = the project's history again (ids are
    checkpoint ids), so the session's version list matches the project."""
    from . import changelog as _cl
    ref = ws.project_ref
    try:
        _cl.rewrite(ref.workfile, _sb.history_text(
            ref.doc.project, ref.sid, ref.branch.head), durable=False)
    except Exception:
        pass


def after_history_dialog(ws):
    """Version history renamed checkpoints in the working file's log: carry
    the names into the project."""
    from . import changelog as _cl
    ref = ws.project_ref
    proj = ref.doc.project
    try:
        _l, _n, renames = _sb.read_log(proj, ref.sid, ref.branch.head,
                                       _cl.read_text(ref.workfile))
    except Exception:
        return
    for cid, name in renames.items():
        proj.set_checkpoint_label(ref.sid, cid, name)
    if renames:
        _resync_log(ws)
        ws.win._workspace_changed(ws)
        refresh_panel(ws.win)


def rename_version(win, doc, sid, cid, name) -> None:
    """Name checkpoint ``cid`` of set ``sid`` ("" gives it back its automatic
    name); every open tab of the set -- its Version history, and a
    comparison against that version -- sees the new name."""
    tabs = [t for t in doc.tabs(win) if t.project_ref.sid == sid]
    for t in tabs:
        after_history_dialog(t)             # names typed in the dialog first
    doc.project.set_checkpoint_label(sid, cid, name)
    c = doc.project.set(sid).checkpoint(cid)
    for t in tabs:
        _resync_log(t)
        ver = getattr(t.comparison, "version_of", None) \
            if t.comparison is not None else None
        if isinstance(ver, dict) and ver.get("id") == cid:
            ver["label"] = c.label or c.kind
        win._workspace_changed(t)
    refresh_panel(win)


def merge_versions(win, doc, sid, cids, label="") -> str:
    """Merge adjacent saved versions of set ``sid`` into one
    (``Project.merge_checkpoints``); every open tab of the set sees the new
    history. Returns the merged version's id; ValueError with the reason
    when they cannot be merged."""
    for t in doc.tabs(win):
        if t.project_ref.sid == sid:
            after_history_dialog(t)         # names typed in the dialog first
    c = doc.project.merge_checkpoints(sid, list(cids), label=label)
    for t in doc.tabs(win):
        if t.project_ref.sid == sid:
            _resync_log(t)
            win._workspace_changed(t)
    refresh_panel(win)
    return c.id


def default_project_dir() -> str:
    """The folder Save project opens in for a project with no file yet, when
    the option is on and the folder is there; else ``""``."""
    from . import options as _opt
    if not _opt.get("projects/default_dir_on"):
        return ""
    d = os.path.expanduser(_opt.get("projects/default_dir") or "")
    return d if d and os.path.isdir(d) else ""


def _ask_path(win, name, current) -> Optional[str]:
    """Where to save a project (``.ovt`` only: raw and native formats are
    exports)."""
    from .recent import get_last_dir, set_last_dir
    start = current or os.path.join(default_project_dir() or get_last_dir(),
                                    name + _ar.EXT)
    path, _f = QtWidgets.QFileDialog.getSaveFileName(
        win, "Save project", start, "OVT project (*%s)" % _ar.EXT)
    if not path:
        return None
    if not path.lower().endswith(_ar.EXT):
        path += _ar.EXT
    set_last_dir(path)
    return path


def _ask_project_path(win, doc) -> Optional[str]:
    return _ask_path(win, doc.title, doc.path)


def save_selection(win, doc, tabs) -> bool:
    """Save project ``doc`` once, committing only ``tabs`` (the window's
    exit list); an empty list saves just the project's own changes."""
    anchor = tabs[0] if tabs else (doc.tabs(win)[0] if doc.tabs(win) else None)
    if anchor is None:
        try:
            if doc.path is None:
                return False
            from . import gui_disksync as _dsg
            if not _dsg.write(win, doc):
                return False
            doc.saver.saved()
            return True
        except Exception as ex:
            QtWidgets.QMessageBox.critical(win, "Save failed", str(ex))
            return False
    win.show_workspace(anchor)
    return save(anchor, only=list(tabs))


def checksums_wrong(ws) -> bool:
    """Does the tab's file have checksums its module would correct -- would
    correcting them change its bytes? Save corrects those even with no edits
    made (a file read or imported with bad checksums). Not "does it verify":
    an edited EDC16 keeps a Bosch RSA signature no correction can make, and
    would count as wrong after every save."""
    s = getattr(ws, "primary", None)
    if s is None:
        return False
    try:
        cs = s.checksum_provider()
        data = bytes(s.binfile.data)
        if cs is None or not cs.is_supported(data):
            return False
        return bytes(cs.correct(data, **s._checksum_opts())) != data
    except Exception:                           # noqa: BLE001 - no verdict: nothing to do
        return False


def save(ws, tab_only=False, path=None, only=None, label="") -> bool:
    """Save the tab's project: every edited tab of it, or with ``tab_only``
    just this one, or the tabs in ``only`` (the others stay unsaved). True
    once it is on disk. ``label`` names the version this tab's edits become
    (a resize, say); the other tabs' versions are named as usual."""
    win = ws.win
    doc = ws.project_ref.doc
    if path is None and doc.path is None:
        path = _ask_project_path(win, doc)
        if path is None:
            return False
        if not doc.info_asked:
            edit_info(win, doc, new=True)
    from . import gui_disksync as _dsg
    force = False
    if path is None or os.path.abspath(path) == doc.path:
        # changed on disk by another program: ask (merge / overwrite / a
        # copy) before anything is committed, so Cancel changes nothing
        force = _dsg.ensure_current(win, doc)
        if force is None or ws.project_ref is None:
            return False
    if only is not None:
        tabs = [t for t in only if getattr(t, "project_ref", None) is not None
                and t.project_ref.doc is doc]
    else:
        # an unedited tab whose checksums are wrong is saved too: Save
        # always leaves correct checksums
        tabs = [ws] if tab_only else [t for t in doc.tabs(win)
                                      if t.is_dirty() or checksums_wrong(t)]
        if ws not in tabs and (ws.is_dirty() or checksums_wrong(ws)):
            tabs.append(ws)
    try:
        for t in tabs:
            fix_only = not t.is_dirty() and checksums_wrong(t)
            if t.is_dirty() or fix_only:
                why = t.primary.save_refusal(t.project_ref.workfile)
                if why:
                    raise ValueError(why)
                _commit(t, label=(label if t is ws else "") or
                        ("checksums corrected" if fix_only else ""))
        for t in doc.tabs(win):
            keep_definition(t)          # an unedited tab's, too
        if path is not None and os.path.abspath(path) != doc.path:
            from .gui_files import lock_project, unlock_project
            if not lock_project(win, path):
                return False
            unlock_project(win, doc.path)
            doc.path = os.path.abspath(path)
        if not _dsg.write(win, doc, force=force):
            return False
        doc.__dict__["_cache_dirty"] = False
    except Exception as ex:
        ws._save_failed(doc.path or doc.title, ex)
        return False
    from .recent import add_recent
    add_recent(doc.path)
    ws._rebuild_recent()
    if any(t.is_dirty() for t in doc.tabs(win)):
        autosave(win, doc)              # the other tabs are still unsaved
    else:
        doc.saver.saved()
    for t in tabs:
        t._after_save()
    for t in doc.tabs(win):             # (the saved ones among them)
        win._workspace_changed(t)
    remember(win, doc)
    refresh_panel(win)
    return True


def save_as(ws) -> bool:
    doc = ws.project_ref.doc
    path = _ask_project_path(ws.win, doc)
    if path is None:
        return False
    return save(ws, path=path)


def save_as_project(ws) -> bool:
    """The first Save of a tab that is not a project yet: its file becomes a
    new ``.ovt`` project, which the tab then shows.

    The project's root is the file as it is on disk (with its own change log
    migrated into versions, and a ``.dim`` / ``.sgo`` / ``.frf`` kept byte for
    byte as the original); the tab's content, checksums corrected as by any
    save, becomes the newest version on top. A read from a module that was
    never saved starts from what was read."""
    if ws.primary is None:
        return False
    if getattr(ws, "view_only", None):
        from . import gui_viewonly as _vo
        return _vo.refuse_save(ws)          # a saved version is no new project
    win = ws.win
    from . import container as _cont
    from .project import importers as _imp
    name = os.path.splitext(ws.display_name().replace(" (unsaved)", ""))[0] \
        or "Project"
    path = _ask_path(win, name, None)
    if path is None:
        return False
    info = ask_new_info(win, os.path.splitext(os.path.basename(path))[0])
    src = ws.source_path()
    pending = [l for l in ws.primary.change_log if not l.startswith("VERSION ")]
    fmt = _cont.format_for_kind(ws.primary.platform)
    tmpdir = tempfile.mkdtemp(prefix="ovt-convert-")
    try:
        work = os.path.join(tmpdir, name + (fmt.ext if fmt else ".bin"))
        ws._sync_eeprom_to_primary()
        ws.primary.save(work)                   # checksums corrected
        proj, s = Project(name), None
        if (src and os.path.exists(src) and ws.primary.platform != "hvac"
                and not src.lower().endswith(".edc15bak")):
            try:
                _p, s = _imp.import_file(src, proj)
            except Exception:
                proj, s = Project(name), None
        if s is not None:
            images, defn = _sb.read_back(proj, s.id, work)
            proj.commit(s.id, None, images, label="save", log=pending)
            if defn:
                proj.set_cache(s.id, s.active.id, defn)
        else:
            with open(work, "rb") as fh:
                data = fh.read()
            side = os.path.splitext(work)[0] + ".log"
            log = None
            if os.path.exists(side):
                with open(side, encoding="utf-8", errors="replace") as fh:
                    log = fh.read()
            s = _imp.import_bytes(proj, data, os.path.basename(work),
                                  sidecar_log=log)
        _apply_info(proj, info)
        # parameters the user defined in the tab go with it into the project
        from . import userparams as _up
        if _up.specs(ws.primary):
            proj.set_user_params(s.id, _up.specs(ws.primary))
        # ... and so do the tables resized in it
        from . import resize as _rz
        if _rz.mods(ws.primary):
            proj.set_layout_mods(s.id, _rz.mods(ws.primary))
        job = proj.prepare_save(path)
        _sv.run(win, job.run)               # the window waits, painting
        job.finish()
    except Exception as ex:
        ws._save_failed(path, ex)
        return False
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    doc = ProjectDoc(proj, path)
    docs(win).append(doc)
    from .gui_files import lock_project
    lock_project(win, path)
    from .recent import add_recent
    add_recent(doc.path)
    ok = load_into(ws, doc, s.id, s.active.id)
    remember(win, doc)
    show_panel(win)
    if ok:
        ws.statusBar().showMessage(
            "Saved %s as a project -- the file itself is unchanged"
            % os.path.basename(path), 8000)
    return ok


# ------------------------------------------------------------- reads
def _read_prompt_skipped() -> bool:
    """Unattended runs (the test suite): no prompt when there is no project
    to add the read to -- it opens as a new project, as it always did."""
    return os.environ.get("OVT_NO_READ_PROMPT", "").strip() not in ("", "0")


def _bring_forward(w):
    """Raise and activate ``w`` (a window or a box): on macOS the window a
    finished flasher just closed can leave the prompt behind another one."""
    try:
        if w is not None:
            w = w.window()
            w.raise_()
            w.activateWindow()
    except Exception:                                  # noqa: BLE001 - cosmetic
        pass


def ask_read(win, title, text, informative="", add_label=None, export=None,
             targets=None, lead=""):
    """The "Read complete" prompt: ``"add"`` (to the project in front, offered
    when ``add_label`` is given), ``"new"`` (a new project), ``"export"`` (the
    read was saved to a file by ``export()``, which returns True when it
    saved) or None (discard the read -- confirmed first: a read is not easily
    repeated). With ``targets`` (:class:`gui_readtarget.Targets`: the binaries
    of the project the read fits) it also offers ``"version"`` and
    ``"branch"``, of the binary in ``targets.chosen``: a plain button for one
    binary, a button with a menu of them for several. ``lead`` is a bold line
    above the text (what the read took)."""
    if add_label is None and _read_prompt_skipped():
        return "new"
    SB = QtWidgets.QMessageBox.StandardButton
    Role = QtWidgets.QMessageBox.ButtonRole
    while True:
        box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Icon.Question,
                                    title, text, SB.Cancel, win)
        if lead:
            import html as _html
            box.setTextFormat(QtCore.Qt.TextFormat.RichText)
            box.setText("<b>%s</b><br>%s" % (_html.escape(lead),
                                              _html.escape(text)))
        if informative:
            box.setInformativeText(informative)
        add = (box.addButton(add_label, Role.AcceptRole)
               if add_label is not None else None)
        ver = brn = None
        picked = []                     # (mode, target) from a button's menu
        if targets and add is not None:
            from . import gui_readtarget as _rt
            ver = _rt.add_button(box, "version", targets, picked)
            brn = _rt.add_button(box, "branch", targets, picked)
        new = box.addButton("New project" if add is not None
                            else "Open as a new project",
                            Role.AcceptRole if add is None else Role.ActionRole)
        exp = (box.addButton("Export to file...", Role.ActionRole)
               if export is not None else None)
        box.setDefaultButton(add if add is not None else new)
        _bring_forward(win)
        QtCore.QTimer.singleShot(0, lambda b=box: _bring_forward(b))
        box.exec()
        if picked:                      # an entry of a version / branch menu
            targets.chosen = picked[0][1]
            return picked[0][0]
        hit = box.clickedButton()
        if add is not None and hit is add:
            return "add"
        if ver is not None and hit in (ver, brn) and len(targets) == 1:
            targets.chosen = targets[0]
            return "version" if hit is ver else "branch"
        if hit is new:
            return "new"
        if exp is not None and hit is exp:
            if export():
                return "export"
            continue                    # the save was cancelled: ask again
        if QtWidgets.QMessageBox.question(
                win, title, "Discard this read? It is not saved anywhere.",
                SB.Yes | SB.No, SB.No) == SB.Yes:
            return None


def export_read(win, data, name, eeprom=None, source=None) -> bool:
    """Save a read to a file (an .ovt project, or the raw image) instead of
    opening it. True when it was saved."""
    from . import read_export as _rx
    written = _rx.ask_save_read(win, data, name, eeprom=eeprom, source=source,
                                title="Export the read")
    if written and getattr(win, "statusBar", None) is not None:
        try:
            win.statusBar().showMessage(
                "Read saved to %s" % ", ".join(os.path.basename(w)
                                               for w in written), 8000)
        except Exception:
            pass
    return bool(written)


def open_read(win, data, name, eeprom=None, source=None, took=None, moved=None):
    """A read from a module goes straight into a project, with the read itself
    as the as-read original (the root of its history): into the active tab's
    project when the user says so, else a new, untitled project -- or, when
    the user says so, only to a file (Export to file...). It is in the
    crash-recovery store at once, before anything is saved. Returns the tab,
    or None (nothing opened: exported, discarded or failed). ``took`` is the
    seconds the read took, when the caller knows: it is said in the prompt
    and kept in the read's ``source`` (``read_seconds``, ``read_bytes``).
    ``moved`` is the bytes it moved when the caller knows that (a partial read
    of a memory the image is padded out to), else they are counted here."""
    from .platforms.identify import (identify, identify_for_name, read_info,
                                     read_name)
    from .project import importers as _imp
    from . import gui_readtarget as _rt
    # a flash + EEPROM backup; a container read is counted by what it holds
    both = moved if moved is not None else _rt.read_size(data) + len(eeprom or b"")
    source = _rt.with_timing(source, both, took)
    try:
        ident = identify_for_name(data)
    except Exception:
        ident = None
    if ident is not None:
        # named after what was read (EDC16 03G906016GC P475AAXQ), not a time;
        # a read of only the MPC or the EEPROM by what that says
        name = read_name(ident, name)
    cur = win.current
    ref = getattr(cur, "project_ref", None)
    here = ref.doc if ref is not None else None
    targets = None
    if here is not None:
        targets = _rt.find(win, here, data, name, eeprom=eeprom)
    while True:
        choice = ask_read(
            win, "Read complete",
            "Add this read to the project %s?" % here.title if here is not None
            else "The read is complete. Open it as a new project?",
            lead=(_rt.lead_line(both, took, " flash + EEPROM",
                                  _rt.read_size(data))
                  if eeprom is not None else _rt.lead_line(both, took)),
            add_label="Add new binary to project" if here is not None else None,
            export=lambda: export_read(win, data, name, eeprom=eeprom,
                                       source=source),
            targets=targets)
        if choice not in ("version", "branch"):
            break
        try:
            ws = _rt.add(win, here, targets.chosen, choice, data, name,
                         eeprom=eeprom, source=source)
        except _rt.Cancelled:
            continue                    # the read is not lost: ask again
        except Exception as ex:
            QtWidgets.QMessageBox.warning(win, "Read", str(ex))
            continue                    # the read is not lost: ask again
        try:
            here.saver.snapshot({}, wait=False)     # protected before any save
        except Exception:
            pass
        show_panel(win)
        _bring_forward(win)
        return ws
    if choice in (None, "export"):
        return None
    target = here if choice == "add" else None
    try:
        if target is not None:
            proj = target.project
            try:
                plat = identify(bytes(data)).platform
            except Exception:
                plat = "unknown"
            same = next((x for x in proj.sets if x.platform == plat
                         and plat != "unknown"), None)
            held = {}
            s = _imp.import_read(proj, data, name, eeprom=eeprom, source=source,
                                 into_set=same.id if same else None, held=held)
            doc = target
            if held:
                # the read holds an EEPROM / MPC the set already links:
                # compare, then ask (cancel keeps the linked ones)
                from . import gui_importparts as _gip
                _gip.offer(win, doc, s.id, held, name)
        else:
            proj = Project(name)
            s = _imp.import_read(proj, data, name, eeprom=eeprom, source=source)
            if ident is not None:
                proj.set_info(read_info(ident))     # what the binary says of itself
            doc = ProjectDoc(proj, None)
            docs(win).append(doc)
    except Exception as ex:
        QtWidgets.QMessageBox.critical(win, "Read", "The read could not be "
                                       "opened: %s" % ex)
        return None
    b = s.branches[-1]
    ws = open_branch(win, doc, s.id, b.id)
    if ws is None and not doc.tabs(win):
        _drop_doc(win, doc)
        return None
    try:
        doc.saver.snapshot({}, wait=False)      # protected before any save
    except Exception:
        pass
    show_panel(win)
    _bring_forward(win)
    if ws is not None:
        from . import gui_files as _gf
        _gf._info_on_open(win, ws)
    return ws


def open_eeprom_read(win, data, name, source=None, took=None):
    """An EEPROM read goes into a project too, with the same choices as a
    flash read: with a project in front, as a new version or a branch of one
    of its EEPROM sets (gui_readtarget.find_eeprom), or as a new EEPROM set in
    it (linked to the EDC15 flash in front when that has no EEPROM yet); else,
    or when asked, a new project holding the EEPROM -- or only a file."""
    from .project import importers as _imp
    from .project import companions as _co
    from . import gui_readtarget as _rt
    from .platforms import EEPROM_FOR as _EF
    source = _rt.with_timing(source, len(data), took)
    ref = getattr(win.current, "project_ref", None)
    here = ref.doc if ref is not None else None
    targets = (_rt.find_eeprom(win, here, bytes(data), _EF["edc15"])
               if here is not None else None)
    while True:
        choice = ask_read(
            win, "EEPROM read complete",
            "Add this EEPROM read to the project %s?" % here.title
            if here is not None else
            "The EEPROM read is complete. Open it as a new project?",
            add_label="Add new binary to project" if here is not None else None,
            export=lambda: export_read(win, data, name, source=source),
            targets=targets, lead=_rt.lead_line(len(data), took))
        if choice not in ("version", "branch"):
            break
        try:
            ws = _rt.add(win, here, targets.chosen, choice, b"", name,
                         eeprom=bytes(data), source=source, what="EEPROM read")
        except _rt.Cancelled:
            continue                    # the read is not lost: ask again
        except Exception as ex:
            QtWidgets.QMessageBox.warning(win, "EEPROM read", str(ex))
            continue                    # the read is not lost: ask again
        try:
            here.saver.snapshot({}, wait=False)     # protected before any save
        except Exception:
            pass
        show_panel(win)
        _bring_forward(win)
        return ws
    if choice in (None, "export"):
        return None
    if choice == "add":
        doc = here
        proj = doc.project
    else:
        proj = Project(name)
        doc = None
    try:
        s = _imp.import_read(proj, data, name, source=source,
                             eeprom_of="edc15")
        if doc is not None:
            # the EDC15 flash in front, with no EEPROM of its own yet, gets it
            front = proj.set(ref.sid)
            if front.platform == "edc15" and _co.links(proj, front.id).get(
                    "eeprom") is None:
                _co.link(proj, front.id, s.id)
    except Exception as ex:
        QtWidgets.QMessageBox.critical(win, "EEPROM read",
                                       "The read could not be opened: %s" % ex)
        return None
    if doc is None:
        doc = ProjectDoc(proj, None)
        docs(win).append(doc)
    ws = open_branch(win, doc, s.id, s.branches[-1].id)
    if ws is None and not doc.tabs(win):
        _drop_doc(win, doc)
        return None
    try:
        doc.saver.snapshot({}, wait=False)
    except Exception:
        pass
    show_panel(win)
    refresh_panel(win)
    # (an EEPROM set opens in the EEPROM editor by itself: load_into)
    return ws


def keep_attachment(win, filename, data, what) -> bool:
    """Offer to keep ``data`` with the project in front, as an attachment.
    True when it was kept."""
    ref = getattr(win.current, "project_ref", None)
    if ref is None:
        return False
    SB = QtWidgets.QMessageBox.StandardButton
    box = QtWidgets.QMessageBox(
        QtWidgets.QMessageBox.Icon.Question, "Keep %s" % what,
        "Keep %s with the project %s (Project panel > Attachments)?"
        % (what, ref.doc.title), SB.NoButton, win)
    keep = box.addButton("Keep in the project",
                         QtWidgets.QMessageBox.ButtonRole.AcceptRole)
    box.addButton("Save as a file...", QtWidgets.QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(keep)
    box.exec()
    if box.clickedButton() is not keep:
        return False
    ref.doc.project.add_attachment(filename, bytes(data), set_id=ref.sid)
    refresh_panel(win)
    try:
        autosave(win, ref.doc)
    except Exception:
        pass
    return True


# ------------------------------------------------------------ flashing
def before_flash_write(win, ws) -> bool:
    """A write is about to send tab ``ws``: when the version (with its
    unsaved edits) is set up for other hardware than the project records as
    fitted, say so (:func:`confirm_hardware`); with unsaved edits in a
    project tab, offer to save first so what goes into the car is a version
    in the history. False = cancel the write."""
    if ws is None or getattr(ws, "project_ref", None) is None:
        return True
    if not confirm_hardware(win, ws):
        return False
    if not ws.is_dirty():
        return True
    SB = QtWidgets.QMessageBox.StandardButton
    box = QtWidgets.QMessageBox(
        QtWidgets.QMessageBox.Icon.Question, "Write",
        "%s has unsaved changes." % tab_label(ws, ws.project_ref.set.name),
        SB.Cancel, win)
    box.setInformativeText(
        "Save it first, so the version written is in the project's history "
        "(and marked as flashed)? Writing without saving sends the changes as "
        "they are on screen.")
    save_b = box.addButton("Save, then write",
                           QtWidgets.QMessageBox.ButtonRole.AcceptRole)
    raw_b = box.addButton("Write without saving",
                          QtWidgets.QMessageBox.ButtonRole.ActionRole)
    box.setDefaultButton(save_b)
    box.exec()
    if box.clickedButton() is save_b:
        return save(ws, tab_only=True)
    return box.clickedButton() is raw_b


def mark_flashed(win, ws, what: str = "") -> bool:
    """Tab ``ws`` was written to a control unit: mark its version in the
    project as the last flashed one (Project panel: ⚡)."""
    ref = getattr(ws, "project_ref", None)
    if ref is None:
        return False
    import hashlib
    dirty = ws.is_dirty()
    try:
        sha = hashlib.sha1(bytes(ws.primary.binfile.data)).hexdigest()
    except Exception:
        sha = ""
    ref.doc.project.mark_flashed(ref.sid, ref.bid,
                                 None if dirty else ref.branch.head,
                                 unsaved=dirty, tool=what, sha1=sha)
    for t in ref.doc.tabs(win):
        win._workspace_changed(t)
    refresh_panel(win)
    try:
        autosave(win, ref.doc)
    except Exception:
        pass
    return True


# ------------------------------------------------------- fitted hardware
def hardware_text(project, sid, cid, unsaved: bool = False) -> Tuple[str, str]:
    """``(line, details)``: what the project records as fitted against what
    version ``cid`` (with ``unsaved`` edits) is set up for
    (:func:`ovtsuite.project.hardware.status_text`); ``("", "")`` when
    nothing is recorded or it cannot be read."""
    try:
        return _hw.status_text(project, sid, cid, unsaved=unsaved)
    except Exception:                                   # noqa: BLE001
        return "", ""


def setup_badge(project, sid, cid, unsaved: bool = False) -> str:
    """"\U0001f527 set up for PD150 injectors" on a version whose hardware
    setup differs from the version before it (the Project panel, Version
    history); "" on the others."""
    try:
        recs = _hw.setup_changes(project, sid, cid, unsaved=unsaved)
    except Exception:                                   # noqa: BLE001
        return ""
    return ("\U0001f527 set up for %s" % _hw.summaries(recs)) if recs else ""


def version_note(ws):
    """For Version history in project tab ``ws``: ``note(version) ->
    (badge, tooltip line)`` -- the badge on the versions where the hardware
    setup changes, the line ("Set up for: ...") on every version. None for a
    plain file or a set with no hardware recorded."""
    ref = getattr(ws, "project_ref", None)
    if ref is None:
        return None
    try:
        proj, sid, head = ref.doc.project, ref.sid, ref.branch.head
        if not _hw.records(proj, sid):
            return None
    except Exception:                                   # noqa: BLE001
        return None

    def note(ver):
        unsaved = bool(ver.get("pending"))
        cid = head if unsaved else ver.get("id")
        try:
            if not unsaved and proj.set(sid).checkpoint(cid) is None:
                return None
            cal = _hw.for_checkpoint(proj, sid, cid, unsaved=unsaved)
        except Exception:                               # noqa: BLE001
            return None
        line = "Set up for: %s" % (
            "; ".join(_hw.describe(r, proj, sid) for r in cal) if cal else
            "what the car came with (no hardware setup recorded up to here)")
        return setup_badge(proj, sid, cid, unsaved), line
    return note


def hardware_mismatch(ws) -> str:
    """What the write of tab ``ws`` would send against what is fitted: ""
    when the version (with its unsaved edits) is set up for the hardware the
    project records as fitted, or nothing is recorded; else a sentence."""
    ref = getattr(ws, "project_ref", None)
    if ref is None:
        return ""
    try:
        st = _hw.status(ref.doc.project, ref.sid, ref.branch.head,
                        unsaved=ws.is_dirty())
    except Exception:                                   # noqa: BLE001
        return ""
    if not st["differ"]:
        return ""
    fitted = [r for r in st["fitted"] if r.kind in st["differ"]]
    other = [r for r in st["set_up_for"] if r.kind in st["differ"]]
    return ("The project records the car as fitted with %s, but the version being "
            "written is %s." % (_hw.summaries(fitted),
                               "set up for %s" % _hw.summaries(other) if other
                               else "not set up for it"))


def confirm_hardware(win, ws) -> bool:
    """Before a write: warn when :func:`hardware_mismatch` says the version
    is set up for other hardware than is fitted. False = cancel."""
    text = hardware_mismatch(ws)
    if not text:
        return True
    SB = QtWidgets.QMessageBox.StandardButton
    box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Icon.Warning, "Write", text,
                                SB.Cancel, win)
    box.setInformativeText(
        "A calibration set up for other injectors or another pump can over- or "
        "under-fuel the engine. Check File > Project information... (Fitted "
        "hardware) and Tools > Injector setup before writing.")
    go = box.addButton("Write anyway", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
    box.setDefaultButton(SB.Cancel)
    box.exec()
    return box.clickedButton() is go


def flashed_text(project, sid) -> str:
    """"Last flashed 2026-10-11 17:50 (Stage 1, saved version)" or ""."""
    rec = project.last_flashed(sid)
    if not rec:
        return ""
    s = project.set(sid)
    b = s.branch(rec.get("branch") or "") if rec.get("branch") else None
    what = "unsaved edits" if rec.get("unsaved") else "saved version"
    return "Last flashed %s (%s%s)" % ((rec.get("ts") or "").replace("T", " ")[:16],
                                       ("%s, " % b.name) if b else "", what)


# ------------------------------------------------- WinOLS and definitions
def definition_kind(path) -> Optional[str]:
    """``"ols"`` for a WinOLS project, ``"xdf"`` / ``"a2l"`` / ``"kp"`` /
    ``"dam"`` for a definition, None for anything else -- from the file's
    content."""
    from .definitions import detect
    from .definitions import winols as _wo
    if str(path).lower().endswith(".olsx"):
        return "ols"                    # an encrypted WinOLS export: no structure to read
    try:
        with open(path, "rb") as fh:
            head = fh.read(65536)
        if _wo.is_winols(head):
            with open(path, "rb") as fh:
                return detect(fh.read())
        return detect(head)
    except (OSError, ValueError):
        return None


def _open_new_doc(win, proj, ws=None):
    doc = ProjectDoc(proj, None)
    docs(win).append(doc)
    first = None
    for s in proj.sets:
        t = open_branch(win, doc, s.id, s.active.id,
                        ws=ws if first is None else None)
        first = first or t
    if first is None and not doc.tabs(win):
        _drop_doc(win, doc)
        return None
    try:
        doc.saver.snapshot({}, wait=False)
    except Exception:
        pass
    show_panel(win)
    if first is not None:
        # project tab loads keep the file information quiet (load_into)
        from . import gui_files as _gf
        _gf._info_on_open(win, first)
    return first


def open_ols(win, path, ws=None) -> bool:
    """A WinOLS project opens as a new (unsaved) project, saved as an .ovt
    one: its binaries (Options > Projects and saving > Opening a WinOLS
    project: by default every one as the versions WinOLS lists, each a
    branch of its own), its maps as the binary's definition (by default the
    only maps shown, placed where WinOLS has them), and the vehicle details
    entered in WinOLS as the project information."""
    from .project import importers as _imp
    from . import gui_olsversions as _ov
    name = os.path.splitext(os.path.basename(path))[0]
    with open(path, "rb") as fh:
        data = fh.read()
    if path.lower().endswith(".olsx"):
        # an encrypted WinOLS export: the .ols inside, named as one
        from .definitions import olsx as _olsx
        QtWidgets.QApplication.setOverrideCursor(QtCore.Qt.CursorShape.WaitCursor)
        try:
            data = _olsx.decrypt(data)
        except Exception as ex:
            QtWidgets.QApplication.restoreOverrideCursor()
            QtWidgets.QMessageBox.critical(
                win, "WinOLS project", "%s could not be opened: %s"
                % (os.path.basename(path), ex))
            return False
        QtWidgets.QApplication.restoreOverrideCursor()
        path = path[:-1]
    from . import options as _opt
    how = _opt.get("ols/open")
    stored = how == "stored"
    if stored:
        which = "all"                           # every binary, as stored
    elif how == "ask":
        which = _ov.choose(win, path, data)     # several versions: which?
        if which == _ov.CANCEL:
            return False
    else:
        which = None                            # the original only
    QtWidgets.QApplication.setOverrideCursor(QtCore.Qt.CursorShape.WaitCursor)
    try:
        proj = Project(name)
        _imp.import_bytes(proj, data, os.path.basename(path),
                          ols_versions=which, ols_layout=_opt.get("ols/layout"),
                          ols_stored=stored)
    except Exception as ex:
        QtWidgets.QApplication.restoreOverrideCursor()
        QtWidgets.QMessageBox.critical(
            win, "WinOLS project", "%s could not be imported: %s"
            % (os.path.basename(path), ex))
        return False
    QtWidgets.QApplication.restoreOverrideCursor()
    if ws is not None and not ws.is_empty():
        ws = None
    t = _open_new_doc(win, proj, ws=ws)
    if t is not None:
        msg = "Imported %s as a new project" % os.path.basename(path)
        if proj.report.warnings:
            msg += " -- " + proj.report.warnings[0]
        t.statusBar().showMessage(msg, 10000)
    return t is not None


def open_definition(win, path, kind) -> bool:
    """A definition opened like a file: it holds no binary, so ask which
    binary it describes -- or attach it to the project tab in front."""
    cur = win.current
    ref = getattr(cur, "project_ref", None)
    SB = QtWidgets.QMessageBox.StandardButton
    box = QtWidgets.QMessageBox(
        QtWidgets.QMessageBox.Icon.Question, "Open definition",
        "%s is a %s definition: it describes the parameters of a binary but "
        "holds none." % (os.path.basename(path), kind.upper()), SB.Cancel, win)
    choose = box.addButton("Choose the binary...",
                           QtWidgets.QMessageBox.ButtonRole.AcceptRole)
    attach = None
    if ref is not None:
        attach = box.addButton("Attach to %s" % tab_label(cur, ref.set.name),
                               QtWidgets.QMessageBox.ButtonRole.ActionRole)
    box.setDefaultButton(attach or choose)
    box.exec()
    clicked = box.clickedButton()
    if attach is not None and clicked is attach:
        return attach_definition(win, ref.doc, ref.sid, path)
    if clicked is not choose:
        return False
    from .recent import get_last_dir, set_last_dir
    binp, _f = QtWidgets.QFileDialog.getOpenFileName(
        win, "The binary %s describes" % os.path.basename(path),
        os.path.dirname(path) or get_last_dir(),
        "Binaries (*.bin *.ori *.hex *.mpc);;All files (*)")
    if not binp:
        return False
    set_last_dir(binp)
    from .project import importers as _imp
    try:
        proj, s = _imp.import_file(binp, definition_path=path)
    except Exception as ex:
        QtWidgets.QMessageBox.critical(win, "Open definition", str(ex))
        return False
    main = _sb._main_member(proj, s.id)
    if main is not None and main.definition:
        # where its tables are in this binary, checked before it opens
        from . import gui_defplace
        b = s.branch(s.active_branch) or s.branches[0]
        image = proj.state(s.id, b.head).get(main.id)
        if image is not None:
            got = gui_defplace.review(
                win, name=os.path.basename(path), kind=kind,
                data=proj.definition_bytes(s.id, main.id), image=bytes(image),
                target=s.name, accept_text="Open")
            if got is None:
                return False
            _keep_placement(proj, s.id, main.id, *got)
    return _open_new_doc(win, proj) is not None


_FILES_FILTER = ("Binaries and containers (*.bin *.ori *.sgo *.frf *.dim *.ols *.olsx "
                 "*.edc16 *.edc15 *.6hp *.8hp *.vdo);;All files (*)")


def _import_paths(win, proj, paths, doc=None):
    """Import each file into ``proj`` (``doc``: its open project, if any);
    returns ``(new sets, number of EEPROM images paired)``. A definition beside a binary (same name, .xdf /
    .a2l / .kp / .dam) comes with it. An ECU's EEPROM image pairs with the
    flash of its control unit (gui_eeprompair): the one imported with it, else
    the project's, asked about; a paired EEPROM makes no set of its own."""
    from .project import importers as _imp
    from . import gui_olsversions as _ov
    from . import gui_eeprompair as _pair
    sets, problems, paired = [], [], 0
    before = {s.id for s in proj.sets}
    order, ecus = _pair.plan(paths)
    with_eeprom = {e for e in ecus.values() if e}
    for path in order:
        if ecus[path]:
            got = _pair.import_eeprom(win, doc, proj, path, ecus[path], sets,
                                      before)
            if got is _pair.CANCEL:
                continue
            if got is not _pair.SEPARATE:
                paired += 1
                continue
        which = _ov.choose(win, path)           # a WinOLS project's versions
        if which == _ov.CANCEL:
            continue
        try:
            from . import options as _opt
            _p, s = _imp.import_file(path, proj, ols_versions=which,
                                     ols_layout=_opt.get("ols/layout"))
            sets.append(s)
        except Exception as ex:
            problems.append("%s: %s" % (os.path.basename(path), ex))
            continue
        if _pair.flash_met_eeprom(win, doc, proj, s, before, with_eeprom):
            paired += 1                     # the flash set still opens
    if problems:
        QtWidgets.QMessageBox.warning(win, "Add files", "\n".join(problems))
    return sets, paired


def new_project(win) -> bool:
    """File > New project...: describe the vehicle, then pick the files it
    starts with (an ECU read, the gearbox's .frf, a WinOLS project ...)."""
    values = ask_new_info(win, "")
    from .recent import get_last_dir, set_last_dir
    paths, _f = QtWidgets.QFileDialog.getOpenFileNames(
        win, "Files for the new project", get_last_dir(), _FILES_FILTER)
    if not paths:
        return False
    set_last_dir(paths[0])
    name = (values[0] if values and values[0] else
            os.path.splitext(os.path.basename(paths[0]))[0])
    proj = Project(name)
    _apply_info(proj, values)
    sets, _paired = _import_paths(win, proj, paths)
    if not sets:
        return False
    t = _open_new_doc(win, proj)
    if t is not None:
        doc = t.project_ref.doc
        doc.info_asked = True
    return t is not None


def add_files(win, doc) -> bool:
    """Add files to an open project, each as a set of its own (or a branch
    of the set in front, when the user says so)."""
    from .recent import get_last_dir, set_last_dir
    paths, _f = QtWidgets.QFileDialog.getOpenFileNames(
        win, "Add files to %s" % doc.title, get_last_dir(), _FILES_FILTER)
    if not paths:
        return False
    set_last_dir(paths[0])
    sets, paired = _import_paths(win, doc.project, paths, doc=doc)
    first = None
    for s in sets:
        t = open_branch(win, doc, s.id, s.active.id)
        first = first or t
    refresh_panel(win)
    if first is not None:
        from . import gui_files as _gf
        _gf._info_on_open(win, first)
    return bool(sets) or paired > 0


def attach_definition(win, doc, sid, path) -> bool:
    """Package the definition at ``path`` with set ``sid``'s binary; its
    tabs reopen with it."""
    from .project import importers as _imp
    with open(path, "rb") as fh:
        data = fh.read()
    kind = _imp.definition_type(data)
    if kind is None:
        QtWidgets.QMessageBox.warning(
            win, "Attach a definition", "%s is not a definition this version "
            "reads (XDF, A2L, KP, OLS or DAM)." % os.path.basename(path))
        return False
    main = _sb._main_member(doc.project, sid)
    if main is None:
        return False
    instead = False
    tab = next((t for t in doc.tabs(win) if t.project_ref.sid == sid
                and t.primary is not None), None)
    if tab is not None and getattr(tab.primary, "support", "") == "full":
        # a module already defines this binary: whose maps to show?
        box = QtWidgets.QMessageBox(win)
        box.setIcon(QtWidgets.QMessageBox.Icon.Question)
        box.setWindowTitle("Attach a definition")
        box.setText("%s is already defined by its module (%s)."
                    % (doc.project.set(sid).name,
                       getattr(tab.primary, "family", "") or "built in"))
        box.setInformativeText(
            "Show the maps of %s beside the module's (in a group of their "
            "own), or instead of them? Instead: the module still corrects "
            "the checksums, but its tuning tools that depend on its own map "
            "list are not available. Remove the definition (Project panel) "
            "to go back." % os.path.basename(path))
        keep = box.addButton("Show them beside the module's",
                             QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        use = box.addButton("Use them instead",
                            QtWidgets.QMessageBox.ButtonRole.ActionRole)
        box.addButton(QtWidgets.QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(keep)
        box.exec()
        if box.clickedButton() not in (use, keep):
            return False
        instead = box.clickedButton() is use
    # where its tables are in this binary, checked before it goes in
    got = review_definition(win, doc, sid, os.path.basename(path), kind, data,
                            accept_text="Attach",
                            builtin=instead if tab is not None and
                            getattr(tab.primary, "support", "") == "full" else None)
    if got is None:
        return False
    opts, ref = got
    instead = opts.pop("hide_builtin", instead)
    doc.project.add_definition(sid, main.id, os.path.basename(path), data, kind,
                               instead_of_module=instead)
    _keep_placement(doc.project, sid, main.id, opts, ref)
    reload_set(win, doc, sid)
    refresh_panel(win)
    return True


def _set_image(win, doc, sid) -> Optional[bytes]:
    """The bytes a definition is placed on: the open tab's, else the head of
    the set's active branch."""
    tab = next((t for t in doc.tabs(win) if t.project_ref.sid == sid
                and t.primary is not None), None)
    if tab is not None:
        return bytes(tab.primary.binfile.data)
    proj = doc.project
    s = proj.set(sid)
    main = _sb._main_member(proj, sid)
    b = s.branch(s.active_branch) or (s.branches[0] if s.branches else None)
    if main is None or b is None:
        return None
    data = proj.state(sid, b.head).get(main.id)
    return bytes(data) if data is not None else None


def _keep_placement(proj, sid, mid, opts, ref):
    opts = {k: v for k, v in (opts or {}).items() if k != "hide_builtin"}
    proj.set_definition_options(sid, mid, opts)
    old = proj.definition_reference(sid, mid)
    if ref is None:
        if old is not None:
            proj.set_definition_reference(sid, mid, None, None)
    elif old != ref[1]:
        proj.set_definition_reference(sid, mid, ref[0], ref[1])


def module_defines(win, doc, sid) -> bool:
    """Whether a module defines set ``sid``'s binary (its built-in maps)."""
    tab = next((t for t in doc.tabs(win) if t.project_ref.sid == sid
                and t.primary is not None), None)
    main = _sb._main_member(doc.project, sid)
    if tab is not None:
        if getattr(tab.primary, "support", "") == "full":
            return True
        # a definition shown instead of the module's: the module is still there
        return bool(main is not None and main.definition and
                    main.definition.get("use") == "instead" and main.module_id)
    return bool(main is not None and main.module_id)


def hide_builtin_maps(win, doc, sid, hide: bool) -> bool:
    """Project panel > Hide the module's built-in maps: the set's own
    definition instead of the module's maps, or beside them."""
    main = _sb._main_member(doc.project, sid)
    if main is None or not main.definition:
        return False
    if hide == (main.definition.get("use") == "instead"):
        return False
    doc.project.set_definition_use(sid, main.id, hide)
    reload_set(win, doc, sid)
    refresh_panel(win)
    return True


def review_definition(win, doc, sid, name, kind, data, options=None, reference=None,
                      accept_text="OK", always=False, builtin=None):
    """The placement dialog (gui_defplace) for a definition on set ``sid``'s
    binary. ``(options, reference)`` when accepted, else None."""
    from . import gui_defplace
    image = _set_image(win, doc, sid)
    if image is None:
        return {}, reference            # nothing to place it on yet
    return gui_defplace.review(win, name=name, kind=kind, data=data, image=image,
                               target=doc.project.set(sid).name, options=options,
                               reference=reference, accept_text=accept_text,
                               always=always, builtin=builtin)


def definition_placement(win, doc, sid) -> bool:
    """Project panel > Definition placement...: review how the set's
    definition is placed, change the offset, the original image or whether
    unverified tables are shown."""
    proj = doc.project
    main = _sb._main_member(proj, sid)
    if main is None or not main.definition:
        return False
    data = proj.definition_bytes(sid, main.id)
    if not data:
        return False
    ref = proj.definition_reference(sid, main.id)
    refname = os.path.basename(main.definition.get("reference", "")) if ref else ""
    got = review_definition(win, doc, sid, os.path.basename(main.definition.get("path", "")),
                            main.definition.get("type", ""), data,
                            options=main.definition.get("place") or {},
                            reference=(refname, ref) if ref else None, always=True,
                            builtin=(main.definition.get("use") == "instead")
                            if module_defines(win, doc, sid) else None)
    if got is None:
        return False
    opts, newref = got
    hide = opts.pop("hide_builtin", None)
    before = (dict(main.definition.get("place") or {}), ref,
              main.definition.get("use") == "instead")
    if before == (opts, newref[1] if newref else None,
                  before[2] if hide is None else hide):
        return True                     # nothing changed
    _keep_placement(proj, sid, main.id, opts, newref)
    if hide is not None:
        proj.set_definition_use(sid, main.id, hide)
    reload_set(win, doc, sid)
    refresh_panel(win)
    return True


def reload_set(win, doc, sid):
    """Reopen the set's tabs so a new definition takes effect (a tab with
    unsaved edits is left as it is, and says so)."""
    for t in doc.tabs(win):
        if t.project_ref.sid != sid:
            continue
        if t.is_dirty():
            t.statusBar().showMessage(
                "Save this tab, then reopen it to use the new definition.",
                10000)
            continue
        reload_tab(t)


# ------------------------------------------------------------ closing
def is_last_tab(ws) -> bool:
    doc = doc_of(ws)
    return doc is not None and len(doc.tabs(ws.win)) <= 1


def confirm_close_last(ws) -> bool:
    """Closing a project's last tab closes the project, as File > Close
    project does: ONE question about everything unsaved in it -- the tab's
    edits and the project's own changes (a new branch, a log, a merge) --
    and Save writes the whole project. True = go ahead."""
    doc = doc_of(ws)
    win = ws.win
    if doc is None or len(doc.tabs(win)) > 1 or not doc.is_dirty(win):
        return True
    win.show_workspace(ws)
    SB = QtWidgets.QMessageBox.StandardButton
    r = QtWidgets.QMessageBox.question(
        ws, "Close project", "%s has unsaved changes. Save the project before "
        "closing it?" % doc.title, SB.Save | SB.Discard | SB.Cancel, SB.Save)
    if r == SB.Cancel:
        return False
    if r == SB.Save:
        return save(ws)
    remember(win, doc)
    doc.__dict__["_closing_all"] = True     # the whole project, as one entry
    return True


def tab_removed(win, ws):
    """A project tab went (closed, or another file opened in it): the
    project closes with its last tab."""
    doc = doc_of(ws)
    if doc is None:
        return
    ws.project_ref = None
    released(win, doc)


def released(win, doc):
    """``doc`` lost a tab (a project being imported into keeps open while
    its last tab is replaced: ``doc._hold``)."""
    if doc.tabs(win):
        if not doc.__dict__.get("_closing_all"):
            # (a whole project closing keeps the list it had: each tab
            # going would shorten it to the ones not yet closed)
            remember(win, doc)
    elif not doc.__dict__.get("_hold"):
        _drop_doc(win, doc)
    refresh_panel(win)


def keep_definition(ws) -> bool:
    """Store the tab's resolved definition (ovtsuite.defn) as its branch's
    cache when the project does not hold an up-to-date one, so the next
    open skips identification and matching. Only for a tab without unsaved
    edits -- the snapshot describes the saved bytes. True when it changed
    the cache (in memory; the .ovt is written by a save, or on closing)."""
    ref = getattr(ws, "project_ref", None)
    s = getattr(ws, "primary", None)
    if ref is None or s is None or ws.is_dirty() \
            or getattr(s, "support", "") != "full":
        return False
    if getattr(s, "defn_state", "") == "used" \
            and not getattr(s, "_defn_from_original", False):
        return False                    # it came from the stored one
    try:
        import zlib
        from . import defn as _defn
        data = bytes(s.binfile.data)
        proj = ref.doc.project
        have = proj.cache(ref.sid, ref.bid)
        # built from these very bytes before, and it was the stored one:
        # building it again (every save, every exit) gives the same again
        key = (ref.sid, ref.bid, s.revision, len(data), zlib.crc32(data))
        memo = getattr(s, "_ovt_defn_memo", None)
        if have is not None and memo is not None and memo[0] == key \
                and memo[1] is have:
            return False
        blob = _defn.build(s, data)
        if blob and blob == have:
            s._ovt_defn_memo = (key, have)
        if not blob or blob == have:
            return False
        proj.set_cache(ref.sid, ref.bid, blob)
    except Exception:
        return False
    s.defn_state = "used"               # stored now: not built again here
    s._defn_from_original = False
    ref.doc.__dict__["_cache_dirty"] = True
    return True


def write_definitions(win, doc, at_exit: bool = False) -> bool:
    """Write definitions stored since the last save into the .ovt -- with
    the project's other unsaved changes left out of it (only the cache
    entries go in then, :mod:`ovtsuite.gui_defncache`). True when the file
    was written (or that write started).

    ``at_exit``: nothing is built (the tabs stored theirs while the user was
    idle, :func:`defer_definition`), and a big file is not rewritten -- the
    definitions are only a cache; they go in at its next save or close."""
    if not at_exit:
        for t in doc.tabs(win):
            keep_definition(t)
    if not doc.__dict__.get("_cache_dirty") or not doc.path:
        return False
    try:
        if at_exit and os.path.getsize(doc.path) > EXIT_DEFN_MAX:
            return False
        if doc.project.modified_since_save:
            # the definitions alone, the other changes staying unsaved
            from . import gui_defncache as _dc
            return _dc.persist(win, doc, wait=at_exit)
        # refused (DiskChanged) when another program changed the file: the
        # definitions are only a cache, nothing is asked -- they are skipped
        job = doc.project.prepare_save(doc.path)
        if at_exit:
            job.run()
        else:
            _sv.run(win, job.run)
        job.finish()
    except Exception:
        return False
    doc.__dict__["_cache_dirty"] = False
    return True


def defer_definition(ws) -> None:
    """Store the tab's definition snapshot (:func:`keep_definition`) a few
    seconds after it opened, when the user is idle. One that was rebuilt
    goes into the file right away, alone (:mod:`ovtsuite.gui_defncache`)."""
    def later():
        if getattr(ws, "project_ref", None) is None:
            return
        if _sv.saving(ws.win) or QtWidgets.QApplication.activeModalWidget() is not None:
            # busy (a save, a dialog -- the next set of the project opening):
            # not idle yet, so try again rather than give up until a save
            try:
                QtCore.QTimer.singleShot(max(DEFN_IDLE_MS, 500), ws, later)
            except (RuntimeError, TypeError):
                pass
            return
        if keep_definition(ws):
            # rebuilt (the matcher ran): into the file now, not at the
            # next save -- which may never come
            from . import gui_defncache as _dc
            _dc.persist(ws.win, ws.project_ref.doc)
    try:
        QtCore.QTimer.singleShot(DEFN_IDLE_MS, ws, later)
    except (RuntimeError, TypeError):
        pass


def leaving(ws) -> None:
    """The tab's binary goes (closed, replaced, the tab removed without
    going into the history): keep its definition snapshot, and write it
    into the .ovt when it is new."""
    ref = getattr(ws, "project_ref", None)
    if ref is not None and keep_definition(ws):
        from . import gui_defncache as _dc
        _dc.persist(ws.win, ref.doc)


def note_closing(win, ws, entry):
    """A project tab closes: keep what it takes to bring it back, for the
    project's entry in File > Restore project from history -- when it is the
    project's last tab, or the whole project is closing."""
    keep_definition(ws)
    doc = doc_of(ws)
    if doc is None or entry is None:
        return
    if len(doc.tabs(win)) <= 1 or doc.__dict__.get("_closing_all"):
        entry = dict(entry, **session_project(ws))
        doc.__dict__.setdefault("_closing", []).append(entry)


def _push_history(win, doc):
    tabs = doc.__dict__.pop("_closing", [])
    if not doc.path or not tabs or not hasattr(win, "push_closed"):
        return
    import datetime
    win.push_closed({
        "kind": "project", "primary": doc.path, "label": doc.title,
        "vehicle": doc.project.vehicle(), "tabs": tabs,
        "platform": tabs[0].get("platform"),
        "closed": datetime.datetime.now().isoformat(timespec="minutes")})


def _drop_doc(win, doc):
    from . import gui_external as _ext
    # edits made in other programs are asked about (and taken in, or
    # discarded) before their copies are erased -- whichever way the
    # project is closing; cancelled: the copies stay until the app exits
    settled = True
    try:
        settled = _ext.settle(win, doc)
    except Exception:
        pass
    write_definitions(win, doc)
    _push_history(win, doc)
    if doc in docs(win):
        docs(win).remove(doc)
    from .gui_files import unlock_project
    unlock_project(win, doc.path)
    if settled:
        _ext.erase_doc(win, doc)            # copies opened in other programs
    doc.close()


def close_project(win, doc) -> bool:
    """Close every tab of ``doc`` (asking about unsaved changes once)."""
    from . import gui_external as _ext
    if not _ext.settle(win, doc):           # edits made in other programs
        return False
    tabs = doc.tabs(win)
    if doc.is_dirty(win):
        SB = QtWidgets.QMessageBox.StandardButton
        r = QtWidgets.QMessageBox.question(
            win, "Close project", "%s has unsaved changes. Save before "
            "closing?" % doc.title, SB.Save | SB.Discard | SB.Cancel, SB.Save)
        if r == SB.Cancel:
            return False
        if r == SB.Save and tabs and not save(tabs[0]):
            return False
    remember(win, doc)
    doc.__dict__["_closing_all"] = True     # the whole project, as one entry
    for t in tabs:
        win._remove_workspace(t)
    if doc in docs(win):
        _drop_doc(win, doc)
    refresh_panel(win)
    return True


def remove_binary(win, doc, sid) -> bool:
    """Take binary set ``sid`` out of ``doc`` with its history (asking
    first); its open tabs close. The project keeps at least one binary."""
    proj = doc.project
    s = proj.set(sid)
    if len(proj.sets) < 2:
        QtWidgets.QMessageBox.information(
            win, "Remove binary", "%s is the project's only binary; a project "
            "keeps at least one." % s.name)
        return False
    tabs = [t for t in doc.tabs(win) if t.project_ref.sid == s.id]
    text = ("Remove \"%s\" from the project? Its versions and branches go "
            "with it; logs, patches and attachments kept for it stay in the "
            "project." % s.name)
    if any(t.is_dirty() for t in tabs):
        text += "\n\nIts open tab has unsaved changes; they are lost."
    elif tabs:
        text += "\n\nIts open tab closes."
    if QtWidgets.QMessageBox.question(win, "Remove binary", text) \
            != QtWidgets.QMessageBox.StandardButton.Yes:
        return False
    doc.__dict__["_hold"] = True        # its last tabs going keep it open
    try:
        for t in tabs:
            win._remove_workspace(t, remember=False)
        proj.remove_set(s.id)
    finally:
        doc.__dict__.pop("_hold", None)
    if not doc.tabs(win):
        rest = proj.sets[0]
        open_branch(win, doc, rest.id, rest.active_branch or rest.branches[0].id)
    remember(win, doc)
    for t in doc.tabs(win):
        win._workspace_changed(t)
    refresh_panel(win)
    return True


class DocEntry:
    """A project with unsaved changes of its own and no edited tab, for the
    window's "Unsaved changes" list on exit."""

    def __init__(self, win, doc):
        self.win, self.doc = win, doc

    def tint(self):
        return None

    def tab_label(self):
        return "%s (project: branches, logs, attachments)" % self.doc.title

    def tab_tooltip(self):
        return self.doc.path or "not saved yet"

    def is_dirty(self):
        return self.doc.project.modified_since_save

    def save_checked(self, tab_only=False):
        tabs = self.doc.tabs(self.win)
        if tabs:
            return save(tabs[0], tab_only=True)
        try:
            from . import gui_disksync as _dsg
            return _dsg.write(self.win, self.doc)
        except Exception as ex:
            QtWidgets.QMessageBox.critical(self.win, "Save failed", str(ex))
            return False


def unsaved_entries(win) -> list:
    out = []
    for d in docs(win):
        if d.project.modified_since_save and not any(
                t.is_dirty() for t in d.tabs(win)):
            out.append(DocEntry(win, d))
    return out


def pause_autosave(win, paused: bool = True) -> None:
    """Stop (or restart) the crash-recovery timer -- while the window is
    asking whether to close, so no snapshot starts mid-exit."""
    t = win.__dict__.get("_ovt_autosave_timer")
    if t is None:
        return
    if paused:
        t.stop()
    elif not win.__dict__.get("_ovt_shut_down"):
        t.start()


def shutdown(win):
    """A proper exit: every project's recovery data goes (saved or not --
    the user has been asked), and the working files with it."""
    win.__dict__["_ovt_shut_down"] = True
    pause_autosave(win)
    timer = win.__dict__.get("_ovt_disksync_timer")
    if timer is not None:
        timer.stop()
    for d in list(docs(win)):
        remember(win, d)
        write_definitions(win, d, at_exit=True)
        d.close()
    docs(win).clear()
    from .gui_files import unlock_all
    unlock_all(win)


# --------------------------------------------------------- crash recovery
def autosave(win, doc=None) -> None:
    """Snapshot unsaved work of every open project (or one), in the
    background, without any checksum correction."""
    if _sv.saving(win):
        return                          # the next tick, once it is written
    for d in ([doc] if doc is not None else list(docs(win))):
        tabs = d.tabs(win)
        token = tuple((t.project_ref.sid, t.project_ref.bid,
                       t.primary.revision if t.primary else 0,
                       bool(getattr(t, "_eeprom_dirty", False)), t.is_dirty())
                      for t in tabs)

        def working(d=d, tabs=tabs):
            out = {}
            for t in tabs:
                if t.is_dirty() and t.primary is not None:
                    out[(t.project_ref.sid, t.project_ref.bid)] = \
                        _sb.working_images(d.project, t.project_ref.sid,
                                           t.primary, getattr(t, "_eeprom", None)
                                           if getattr(t, "_eeprom_dirty", False)
                                           else None)
            return out
        try:
            d.saver.maybe_snapshot(working, token)
        except Exception:
            pass                        # recovery is best effort, never fatal


def autosave_soon(win, doc) -> None:
    """:func:`autosave` of ``doc`` once the event loop runs again, not in
    the middle of what called it (a logger's Stop); calls made meanwhile --
    both panes of a logger stopping -- make one snapshot."""
    pend = win.__dict__.get("_ovt_autosave_soon")
    if pend is None:
        pend = win.__dict__["_ovt_autosave_soon"] = []
        QtCore.QTimer.singleShot(0, win, lambda: _autosave_pending(win))
    if not any(d is doc for d in pend):
        pend.append(doc)


def _autosave_pending(win) -> None:
    pend = win.__dict__.pop("_ovt_autosave_soon", [])
    open_docs = docs(win)
    for d in pend:
        if any(d is o for o in open_docs):
            try:
                autosave(win, d)
            except Exception:
                pass                    # recovery is best effort, never fatal


def install_disk_watch(win):
    """Notice open projects' files changed by other programs
    (:mod:`ovtsuite.gui_disksync`)."""
    from . import gui_disksync as _dsg
    return _dsg.install(win)


def install_autosave(win):
    t = QtCore.QTimer(win)
    from . import options as _opt
    t.setInterval(_opt.get("projects/autosave_s") * 1000)   # AUTOSAVE_MS
    t.timeout.connect(lambda: autosave(win))
    t.start()
    win.__dict__["_ovt_autosave_timer"] = t
    return t


def offer_recovery(win) -> int:
    """Startup: projects with unsaved work left by a crash. Returns how many
    were recovered."""
    return recover_chosen(win, ask_recovery(win))


def ask_recovery(parent=None, place=None) -> list:
    """Startup, before the main window exists: offer the unsaved work a
    crash left behind. Unticked entries are discarded at once; returns the
    ones to recover (:func:`recover_chosen`), or [] -- also for "Decide
    later", which keeps everything for the next start. ``place(dialog)``
    positions the dialog (the start-up screen)."""
    try:
        pending = _as.pending()
    except Exception:
        return []
    if not pending:
        return []
    dlg = RecoveryDialog(pending, parent)
    if place is not None:
        place(dlg)
    if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
        return []
    for rec in dlg.discarded():
        _as.discard(rec)
    return list(dlg.recovered())


def recover_chosen(win, recs) -> int:
    """Open the recovered work :func:`ask_recovery` returned. How many."""
    n = 0
    for rec in recs or []:
        if recover(win, rec):
            n += 1
    return n


def recover(win, rec) -> bool:
    try:
        proj, working, warnings = _as.recover(rec)
    except Exception as ex:
        QtWidgets.QMessageBox.critical(win, "Recover", str(ex))
        return False
    doc = ProjectDoc(proj, rec.project_path)
    if doc.path and not os.path.exists(doc.path):
        doc.path = None
    from .gui_files import lock_project
    if doc.path and not lock_project(win, doc.path):
        doc.path = None                 # in another window: saved anew
    docs(win).append(doc)
    ok = True
    targets = list(working) or [(s.id, s.active.id) for s in proj.sets]
    for (sid, bid) in targets:
        ws = open_branch(win, doc, sid, bid)
        if ws is None:
            ok = False
            continue
        images = working.get((sid, bid))
        if images and ws.primary is not None:
            _sb.apply_working(proj, sid, ws.primary, images)
            ws.model.refresh()
            win._workspace_changed(ws)
    if warnings:
        QtWidgets.QMessageBox.warning(win, "Recover", "\n".join(warnings))
    if ok:
        _as.discard(rec)                # the new session keeps its own entry
        autosave(win, doc)
    win.statusBar().showMessage(
        "Recovered %s -- the edits are unsaved until you save." % doc.title, 10000)
    return ok


class RecoveryDialog(QtWidgets.QDialog):
    """Unsaved work left by a crash: recover (ticked) or discard each."""

    def __init__(self, pending, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Recover unsaved work")
        self.pending = pending
        v = QtWidgets.QVBoxLayout(self)
        lead = QtWidgets.QLabel(
            "%s did not close properly. This unsaved work can be recovered; "
            "it opens as unsaved changes, so nothing is written until you "
            "save. Unticked entries are discarded." % branding.APP_NAME)
        lead.setWordWrap(True)
        v.addWidget(lead)
        self.list = QtWidgets.QListWidget()
        for rec in pending:
            it = QtWidgets.QListWidgetItem(rec.describe())
            it.setToolTip(rec.project_path or "never saved")
            it.setFlags(it.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(QtCore.Qt.CheckState.Checked)
            self.list.addItem(it)
        v.addWidget(self.list)
        bb = QtWidgets.QDialogButtonBox()
        go = bb.addButton("Recover selected",
                          QtWidgets.QDialogButtonBox.ButtonRole.AcceptRole)
        later = bb.addButton("Decide later",
                             QtWidgets.QDialogButtonBox.ButtonRole.RejectRole)
        later.setToolTip("Keep it all for the next start")
        go.setDefault(True)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)
        self.resize(620, 160 + 24 * min(len(pending), 10))

    def _by_state(self, state):
        return [self.pending[i] for i in range(self.list.count())
                if self.list.item(i).checkState() == state]

    def recovered(self):
        return self._by_state(QtCore.Qt.CheckState.Checked)

    def discarded(self):
        return self._by_state(QtCore.Qt.CheckState.Unchecked)


# ------------------------------------------------------- version history
def fill_version_menu(win, menu, ws) -> None:
    """Compare with saved version ▸ for a project tab: the branch's
    checkpoints, newest first."""
    ref = ws.project_ref
    s = ref.set
    chain = s.lineage(ref.branch.head)
    shown = ws.cmp_version["id"] if ws.cmp_version else None
    from . import options as _opt
    menu.setToolTipsVisible(True)
    for c in chain[:_opt.get("history/version_menu_max")]:
        a = menu.addAction(_ck_text(c))
        a.setToolTip(_ck_text(c))               # a long name, whole
        if c.id == shown:
            a.setCheckable(True)
            a.setChecked(True)
        a.triggered.connect(
            lambda _c=False, cid=c.id: compare_with_checkpoint(win.current, cid))
    menu.addSeparator()
    menu.addAction("Project panel...", lambda: show_panel(win, focus=True))


_FLASH_ICONS: dict = {}


def flashed_icon(on: bool) -> QtGui.QIcon:
    """The flag in front of a version that was flashed to the ECU (a
    lightning bolt), or -- ``on`` False -- an empty square of the same size,
    so the version names line up whether or not one carries it."""
    key = bool(on)
    ic = _FLASH_ICONS.get(key)
    if ic is not None:
        return ic
    pm = QtGui.QPixmap(16, 16)
    pm.fill(QtCore.Qt.GlobalColor.transparent)
    if on:
        p = QtGui.QPainter(pm)
        try:
            p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
            path = QtGui.QPainterPath()
            pts = [(9.5, 0.5), (3.0, 9.0), (7.2, 9.0), (6.0, 15.5),
                   (13.0, 6.5), (8.6, 6.5)]
            path.moveTo(*pts[0])
            for pt in pts[1:]:
                path.lineTo(*pt)
            path.closeSubpath()
            p.setPen(QtGui.QPen(QtGui.QColor(120, 80, 0), 1))
            p.setBrush(QtGui.QColor(255, 196, 0))
            p.drawPath(path)
        finally:
            p.end()
    ic = _FLASH_ICONS[key] = QtGui.QIcon(pm)
    return ic


def _ck_text(c) -> str:
    when = (c.ts or "").replace("T", " ")[:16]
    kind = {"read": "read", "import": "imported", "revert": "revert",
            "patch": "patch"}.get(c.kind, "")
    label = c.label or c.kind
    if c.parent is None:
        label += "   (original)"
    return "%s   %s%s" % (when, label, "   [%s]" % kind if kind and kind not in
                          label.lower() else "")


def reload_tab(ws) -> bool:
    """Show the branch's (new) head in ``ws`` -- after a revert."""
    ref = ws.project_ref
    keep = ws.comparison is not None and ws.cmp_version is not None
    cid = ws.cmp_version["id"] if keep else None
    ok = load_into(ws, ref.doc, ref.sid, ref.bid)
    if ok and cid and ref.set.checkpoint(cid) is not None:
        compare_with_checkpoint(ws, cid, quiet=True)
    return ok


# ------------------------------------------------------------- exports
def export_member(ws) -> None:
    """Export ▸ Raw binary: one member of the tab's set, as last saved."""
    ref = ws.project_ref
    if not _saved_first(ws):
        return
    s = ref.set
    # (a linked EEPROM / MPC is its companion's current head, not a part
    # the flash set holds itself)
    members = _ex.parts(ref.doc.project, s.id, branch=ref.bid)
    if not members:
        return
    m = members[0]
    if len(members) > 1:
        names = [x.label for x in members]
        every = "All parts (a file each)"
        pick, ok = QtWidgets.QInputDialog.getItem(
            ws, "Export raw binary", "Which part of %s?" % s.name,
            names + [every], 0, False)
        if not ok:
            return
        if pick == every:
            return _export_all_members(ws, ref, s, members)
        m = members[names.index(pick)]
    _write_member(ws, ref, s, m)


def _member_file(ref, s, m) -> str:
    """A part's export name: the internal flash is the plain 0x81000 (516 KB)
    ``.mpc`` image the BDM tools take, everything else a ``.bin``."""
    return "%s %s %s%s" % (ref.doc.title, s.name, m.label,
                           ".mpc" if m.role == "mpc" else ".bin")


def _write_member(ws, ref, s, m) -> None:
    name = _member_file(ref, s, m)
    ext = os.path.splitext(name)[1]
    data = _ex.export_raw(ref.doc.project, s.id, m.id, branch=ref.bid)
    if m.role == "mpc" and _is_mpc_image(data):
        # the internal flash: plain (0x81000, 0x80200, 0x80100, 0x80000) or compressed
        from . import gui_mpcformat as _mf
        path = _mf.save_mpc(ws, data, os.path.splitext(name)[0],
                            (s.extra or {}).get("mpc_format"))
        if path:
            ws.statusBar().showMessage("Exported %s" % os.path.basename(path), 6000)
        return
    _write_export(ws, name, "Binary files (*%s)" % ext, data)


def _is_mpc_image(data) -> bool:
    from .platforms import edc16 as _e16
    return data is not None and _e16.is_mpc(bytes(data))


def _export_all_members(ws, ref, s, members) -> None:
    """Every part of the set as a file of its own, in a folder picked once."""
    from .recent import get_last_dir, set_last_dir
    folder = QtWidgets.QFileDialog.getExistingDirectory(
        ws, "Export every part to", get_last_dir())
    if not folder:
        return
    outs = [os.path.join(folder, _member_file(ref, s, m)) for m in members]
    there = [os.path.basename(o) for o in outs if os.path.exists(o)]
    if there:
        SB = QtWidgets.QMessageBox.StandardButton
        r = QtWidgets.QMessageBox.question(
            ws, "Export", "These files already exist in %s:\n\n%s\n\n"
            "Replace them?" % (folder, "\n".join(there)),
            SB.Yes | SB.Cancel, SB.Cancel)
        if r != SB.Yes:
            return
    done = []
    try:
        for m, out in zip(members, outs):
            with open(out, "wb") as fh:
                fh.write(_ex.export_raw(ref.doc.project, s.id, m.id,
                                        branch=ref.bid))
            done.append(os.path.basename(out))
    except OSError as ex:
        QtWidgets.QMessageBox.critical(ws, "Export", str(ex))
        return
    set_last_dir(folder)
    ws.statusBar().showMessage("Exported %s" % ", ".join(done), 8000)


def export_raw(ws) -> None:
    """Export ▸ Raw binary. A project tab: one part of its set as last saved.
    Any other tab: its image as it is on screen, with the checksums
    corrected in the copy (the tab itself is left exactly as it is)."""
    if getattr(ws, "project_ref", None) is not None:
        return export_member(ws)
    s = ws.primary
    if s is None:
        return
    data = bytes(s.binfile.data)
    note = ""
    try:
        cs = s.checksum_provider()
        if cs is not None and cs.is_supported(data):
            data = bytes(cs.correct(data, **s._checksum_opts()))
        else:
            note = " (checksums left as they are: none can be corrected here)"
    except Exception as ex:                     # a raw copy is still useful
        note = " (checksums NOT corrected: %s)" % ex
    base = os.path.splitext(ws.display_name().replace(" (unsaved)", ""))[0]
    if _write_export(ws, base + ".bin", "Binary files (*.bin)", data) and note:
        ws.statusBar().showMessage("Exported%s." % note, 8000)


#: Where TunerSession.adopt_primary() remembers a C5-family EEPROM chip
#: read's own byte order (0xAAAA/0x5555), every time one is opened.
C5_BYTE_ORDER_SETTING = "vdo/c5_byte_order"


def c5_remembered_byte_order() -> Optional[int]:
    """The byte order (0xAAAA/0x5555) the last Audi C5-family EEPROM chip
    read this app opened used -- the user's own EEPROM reader's convention,
    not whatever any one working file happens to be in (that may be
    someone else's read, a sample, a donor cluster...). None before any
    chip file has ever been opened here."""
    from . import branding
    v = QtCore.QSettings(*branding.QSETTINGS).value(C5_BYTE_ORDER_SETTING, None)
    try:
        v = int(v)
    except (TypeError, ValueError):
        return None
    return v if v in (0xAAAA, 0x5555) else None


def c5_byte_order_shift_held() -> bool:
    """Whether Shift is held right now -- the one-off override of the
    remembered byte order (:func:`c5_byte_order_swapped`), captured at the
    moment Export / "Encrypt/Decrypt..." is chosen, before any file
    dialog takes the keyboard focus."""
    return bool(QtWidgets.QApplication.keyboardModifiers()
               & QtCore.Qt.KeyboardModifier.ShiftModifier)


def c5_byte_order_swapped(own_flag: int, shift_held: bool) -> bool:
    """Whether to write an Audi C5 chip file's 16-bit words the OTHER way
    round from ``own_flag`` (the mask's own, as the file/target currently
    has it): the remembered byte order (:func:`c5_remembered_byte_order`)
    if one is known and differs, XORed with ``shift_held``
    (:func:`c5_byte_order_shift_held`) -- a one-off override of that
    default, never changing what is remembered.

    Different EEPROM programmers read/write the chip's two bytes a word in
    opposite order -- see ovtsuite.platforms.vdo_crypto; the cluster's own
    cipher is unaffected either way, so this is purely about matching the
    reader the file is headed for next."""
    remembered = c5_remembered_byte_order()
    default_swap = remembered is not None and remembered != own_flag
    return default_swap != bool(shift_held)


def export_c5_encrypted(ws) -> None:
    """Export ▸ EEPROM, encrypted: the current working image (checksums
    corrected in the copy), re-enciphered as this Audi C5-family cluster's
    chip stores it -- the key this session opened it with, from a raw
    EEPROM chip read (``TunerSession._c5_mask``; nothing without one, since
    an OBD-only file never carries its own mask -- see
    ovtsuite.platforms.vdo_crypto). Byte order defaults to your own EEPROM
    reader's (the one remembered from the last chip file opened here, if
    any; hold Shift to write the other way round instead --
    :func:`c5_byte_order_swapped`)."""
    s = ws.primary
    mask = getattr(s, "_c5_mask", None) if s is not None else None
    if mask is None:
        from .platforms.vdo import AUDI_CLUSTER_NAME
        QtWidgets.QMessageBox.information(
            ws, "Export EEPROM, encrypted",
            "This file's own encryption key is not known here -- only one "
            "opened from a raw EEPROM chip read keeps it. Tools > "
            "Encrypt/Decrypt... encrypts any working file of an "
            + AUDI_CLUSTER_NAME + " whose key is known, or builds a chip "
            "file for a DIFFERENT cluster, named by a read of it.")
        return
    swap = c5_byte_order_swapped(mask["flag"], c5_byte_order_shift_held())
    from .platforms import vdo as _pvdo
    from .platforms import vdo_crypto as _c5crypt
    data = bytes(s.binfile.data)
    try:
        cs = s.checksum_provider()
        if cs is not None and cs.is_supported(data):
            data = bytes(cs.correct(data, **s._checksum_opts()))
    except Exception:
        pass                                  # a raw copy is still useful
    encrypted = _c5crypt.encrypt(data, mask,
                                 odometer_raw=s.c5_odometer_chip_bytes(data))
    if swap:
        encrypted = _pvdo.swap16(encrypted)
    base = os.path.splitext(ws.display_name().replace(" (unsaved)", ""))[0]
    if _write_export(ws, base + "_EEPROM.bin", "Binary files (*.bin)", encrypted):
        remembered = c5_remembered_byte_order() is not None
        ws.statusBar().showMessage(
            "Exported, byte order %s (hold Shift when choosing Export for "
            "the other way round)." % (
                "swapped from this file's own" if swap else
                "your own EEPROM reader's" if remembered else
                "this file's own (no EEPROM read opened here yet to go by)"),
            8000)


def has_flash_and_mpc(ws) -> bool:
    """Whether the tab's set holds both an external flash and an internal
    flash (what a PCMFlash file is made of)."""
    ref = getattr(ws, "project_ref", None)
    if ref is None:
        return False
    from .project import companions as _co
    p, s = ref.doc.project, ref.set
    return (p.member_bytes(s.id, "flash", branch=ref.bid) is not None
            and _co.bytes_of(p, s.id, "mpc", branch=ref.bid) is not None)


def export_pcmflash(ws) -> None:
    """Export > PCMFlash file: the set's external flash + internal flash (and
    the EEPROM, if you say so) as the one-file read PCMFlash makes."""
    ref = ws.project_ref
    if not _saved_first(ws):
        return
    s = ref.set
    with_ee = False
    from .project import companions as _co
    have = _co.bytes_of(ref.doc.project, s.id, "eeprom", branch=ref.bid)
    if have is not None:
        SB = QtWidgets.QMessageBox.StandardButton
        r = QtWidgets.QMessageBox.question(
            ws, "Export PCMFlash file",
            "Put the EEPROM in the file too, behind the internal flash?"
            "\n\nPCMFlash's own flash files hold the external and internal flash "
            "only.", SB.No | SB.Yes | SB.Cancel, SB.No)
        if r == SB.Cancel:
            return
        with_ee = r == SB.Yes
    try:
        data = _ex.export_pcmflash(ref.doc.project, s.id, branch=ref.bid,
                                   with_eeprom=with_ee)
    except _ex.ExportRefused as ex:
        QtWidgets.QMessageBox.information(ws, "Export PCMFlash file", str(ex))
        return
    _write_export(ws, "%s %s flash.bin" % (ref.doc.title, s.name),
                  "Binary files (*.bin)", data)


def export_original(ws) -> None:
    ref = ws.project_ref
    if not _saved_first(ws):
        return
    s = ref.set
    origs = [o for o in s.originals]
    if not origs:
        return
    o = origs[0]
    if len(origs) > 1:
        names = ["%s (%s)" % (x.filename, x.format) for x in origs]
        pick, ok = QtWidgets.QInputDialog.getItem(
            ws, "Export original", "Which original?", names, 0, False)
        if not ok:
            return
        o = origs[names.index(pick)]
    try:
        data = _ex.export_original(ref.doc.project, s.id, o.id, branch=ref.bid)
    except _ex.ExportRefused as ex:
        QtWidgets.QMessageBox.information(ws, "Export original", str(ex))
        return
    ext = os.path.splitext(o.filename)[1] or "." + o.format
    _write_export(ws, os.path.splitext(o.filename)[0] + " (%s)%s" % (
        ref.branch.name, ext), "%s files (*%s)" % (o.format.upper(), ext), data)


def _saved_first(ws) -> bool:
    """Exports are of the saved branch: offer to save the tab first."""
    if not ws.is_dirty():
        return True
    SB = QtWidgets.QMessageBox.StandardButton
    r = QtWidgets.QMessageBox.question(
        ws, "Export", "Exports are made from the last saved version. Save "
        "this tab first, so its current edits are included?",
        SB.Save | SB.Ignore | SB.Cancel, SB.Save)
    if r == SB.Cancel:
        return False
    if r == SB.Save:
        return save(ws, tab_only=True)
    return True


def _write_export(ws, name, filt, data):
    path = _write_export_from(ws, name, filt, data)
    if path:
        ws.statusBar().showMessage("Exported %s" % os.path.basename(path), 6000)
    return bool(path)


def _write_export_from(parent, name, filt, data) -> Optional[str]:
    """Ask where to export ``data`` (starting at ``name``) and write it.
    Returns the path, or None (cancelled, or it failed -- said)."""
    from .recent import get_last_dir, set_last_dir
    path, _f = QtWidgets.QFileDialog.getSaveFileName(
        parent, "Export", os.path.join(get_last_dir(), name),
        filt + ";;All files (*)")
    if not path:
        return None
    try:
        with open(path, "wb") as fh:
            fh.write(data)
    except OSError as ex:
        QtWidgets.QMessageBox.critical(parent, "Export", str(ex))
        return None
    set_last_dir(path)
    return path


def export_version(parent, doc, sid, cid) -> Optional[str]:
    """Project panel > a version > Export this version...: one part of the
    set as it was at checkpoint ``cid`` (raw), or the set's original file
    rebuilt with that version's content. Returns the path written."""
    proj = doc.project
    s = proj.set(sid)
    c = s.checkpoint(cid)
    if c is None:
        return None
    try:
        state = proj.state(sid, cid)
    except Exception as ex:
        QtWidgets.QMessageBox.critical(parent, "Export version",
                                       "That version could not be rebuilt: %s"
                                       % ex)
        return None
    ver = ("as read" if c.kind == "read" and c.parent is None
           else c.label or c.kind)
    choices = [("raw", m) for m in s.members if state.get(m.id) is not None]
    choices += [("orig", o) for o in s.originals]
    if not choices:
        return None
    pick = choices[0]
    if len(choices) > 1:
        names = ["%s (.bin)" % x.label if k == "raw" else
                 "Original file: %s" % x.filename for k, x in choices]
        got, ok = QtWidgets.QInputDialog.getItem(
            parent, "Export version", "What of %s @ %s?" % (s.name, ver),
            names, 0, False)
        if not ok:
            return None
        pick = choices[names.index(got)]
    kind, x = pick
    safe = "".join(ch if ch not in '\\/:*?"<>|' else "_" for ch in ver)
    try:
        if kind == "raw":
            data = _ex.export_raw(proj, sid, x.id, checkpoint=cid)
            return _write_export_from(
                parent, "%s %s %s (%s).bin" % (doc.title, s.name, x.label, safe),
                "Binary files (*.bin)", data)
        data = _ex.export_original(proj, sid, x.id, checkpoint=cid)
    except _ex.ExportRefused as ex:
        QtWidgets.QMessageBox.information(parent, "Export version", str(ex))
        return None
    ext = os.path.splitext(x.filename)[1] or "." + x.format
    return _write_export_from(
        parent, "%s (%s)%s" % (os.path.splitext(x.filename)[0], safe, ext),
        "%s files (*%s)" % (x.format.upper(), ext), data)


# ---------------------------------------------------- project information
#: QSettings key: ask for the project information when a project is created
ASK_INFO_KEY = "projects/ask_info"


class ProjectInfoDialog(QtWidgets.QDialog):
    """What a project is about: its name, and the vehicle and control units
    it belongs to (make, model, chassis code, model year, VIN ...). Every
    field is optional. Shown from the Project panel and File > Project
    information..., and when a project is created (``new``), where it can
    be skipped -- and turned off."""

    def __init__(self, name: str, info: dict, parent=None, new: bool = False,
                 project=None):
        from .project.model import INFO_FIELDS, INFO_LABELS
        super().__init__(parent)
        self.setWindowTitle("New project" if new else "Project information")
        self.setMinimumWidth(460)
        lay = QtWidgets.QVBoxLayout(self)
        if new:
            hint = QtWidgets.QLabel(
                "Describe the vehicle this project is for. Everything is "
                "optional; you can change it later with <b>File &gt; Project "
                "information...</b>")
            hint.setWordWrap(True)
            lay.addWidget(hint)
        form = QtWidgets.QFormLayout()
        form.setFieldGrowthPolicy(
            QtWidgets.QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.name = QtWidgets.QLineEdit(name)
        self.name.setPlaceholderText("Untitled project")
        form.addRow("Project name:", self.name)
        self.fields = {}
        for key, label, hint in INFO_FIELDS:
            if key == "notes":
                continue
            ed = QtWidgets.QLineEdit(info.get(key, ""))
            if hint:
                ed.setPlaceholderText("e.g. " + hint if key != "vin" else hint)
            self.fields[key] = ed
            form.addRow(label + ":", ed)
        # keys this version does not know (a later version's, or an import's)
        for key, value in info.items():
            if key not in INFO_LABELS:
                ed = QtWidgets.QLineEdit(value)
                self.fields[key] = ed
                form.addRow(key + ":", ed)
        vin = self.fields["vin"]
        vin.setMaxLength(17)
        vin.textEdited.connect(self._vin_edited)
        self.vin_note = QtWidgets.QLabel("")
        self.vin_note.setStyleSheet("color: #b36b00;")
        self.vin_note.setVisible(False)
        form.addRow("", self.vin_note)
        self.notes = QtWidgets.QPlainTextEdit(info.get("notes", ""))
        self.notes.setPlaceholderText("Anything else: what was done, by whom, "
                                      "what to watch for ...")
        self.notes.setFixedHeight(80)
        form.addRow("Notes:", self.notes)
        lay.addLayout(form)
        #: what is fitted to the car (gui_hardware): an existing project's
        self.hw = None
        if project is not None and not new and project.sets:
            from .gui_hardware import HardwareBox
            self.hw = HardwareBox(project, self)
            lay.addWidget(self.hw)
        self.ask = None
        if new:
            self.ask = QtWidgets.QCheckBox("Ask when a new project is created")
            self.ask.setChecked(True)
            lay.addWidget(self.ask)
        bb = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok
            | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        if new:
            bb.button(QtWidgets.QDialogButtonBox.StandardButton.Cancel).setText(
                "Skip")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self._vin_edited(vin.text())
        (self.fields["make"] if new and name else self.name).setFocus()

    def _vin_edited(self, text):
        up = text.upper()
        if up != text:
            ed = self.fields["vin"]
            pos = ed.cursorPosition()
            ed.setText(up)
            ed.setCursorPosition(pos)
        bad = sorted(set(c for c in up if c in "IOQ" or not c.isalnum()))
        note = ""
        if up and len(up) != 17:
            note = "A VIN has 17 characters (this one has %d)." % len(up)
        if bad:
            note = (note + " " if note else "") + \
                "A VIN never contains %s." % ", ".join(
                    "'%s'" % c if c != " " else "spaces" for c in bad)
        self.vin_note.setText(note)
        self.vin_note.setVisible(bool(note))

    def values(self):
        """``(name, info)`` as entered."""
        info = {k: ed.text().strip() for k, ed in self.fields.items()}
        info["vin"] = info.get("vin", "").upper()
        info["notes"] = self.notes.toPlainText().strip()
        return self.name.text().strip(), info


def ask_info_enabled() -> bool:
    if os.environ.get("OVT_NO_INFO_PROMPT", "").strip() not in ("", "0"):
        return False                    # unattended runs (the test suite)
    v = _settings().value(ASK_INFO_KEY, True)
    return v not in (False, "false", "0", 0)


def ask_new_info(win, name: str, info: Optional[dict] = None):
    """The information prompt for a project being created: ``(name, info)``,
    or None when skipped (or turned off). Unticking "Ask ..." turns it off;
    File > Project information... still works."""
    if not ask_info_enabled():
        return None
    dlg = ProjectInfoDialog(name, info or {}, win, new=True)
    ok = dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted
    if dlg.ask is not None and not dlg.ask.isChecked():
        _settings().setValue(ASK_INFO_KEY, False)
    return dlg.values() if ok else None


def _apply_info(project, values) -> bool:
    if not values:
        return False
    name, info = values
    changed = project.set_info(info, replace=True)
    if name and name != project.name:
        project.name = name
        project._touch()
        changed = True
    return changed


def edit_info(win, doc, new: bool = False) -> bool:
    """Edit a project's information (File > Project information..., the
    Project panel). True when anything changed (the project is then unsaved)."""
    if new:
        values = ask_new_info(win, doc.title if doc.project.name else "",
                              doc.project.info)
    else:
        dlg = ProjectInfoDialog(doc.project.name or doc.title,
                                doc.project.info, win, project=doc.project)
        values = dlg.values() if dlg.exec() == \
            QtWidgets.QDialog.DialogCode.Accepted else None
    doc.info_asked = True
    hw = bool(values) and not new and dlg.hw is not None and dlg.hw.write()
    if not _apply_info(doc.project, values) and not hw:
        return False
    for t in doc.tabs(win):
        win._workspace_changed(t)
    refresh_panel(win)
    return True


def edit_current_info(win) -> bool:
    ref = getattr(win.current, "project_ref", None)
    return edit_info(win, ref.doc) if ref is not None else False


# --------------------------------------------------------- File menu
def fill_open_menu(win, menu) -> None:
    """File > Open from project ▸: every branch of every open project that
    has no tab, to open (or bring forward)."""
    menu.clear()
    any_ = False
    for d in docs(win):
        open_ = {(t.project_ref.sid, t.project_ref.bid) for t in d.tabs(win)}
        for s in d.project.sets:
            for b in s.branches:
                a = menu.addAction("%s ▸ %s · %s%s" % (
                    d.title, s.name, b.name,
                    "   (open)" if (s.id, b.id) in open_ else ""))
                a.triggered.connect(
                    lambda _c=False, d=d, sid=s.id, bid=b.id:
                        open_branch(win, d, sid, bid))
                any_ = True
        menu.addSeparator()
    if not any_:
        a = menu.addAction("(no project open)")
        a.setEnabled(False)


# ------------------------------------------------- logs, patches, files
def _att(doc, kind, aid):
    lst = {"log": doc.project.logs, "patch": doc.project.patches,
           "attachment": doc.project.attachments}[kind]
    a = next(x for x in lst if x.id == aid)
    raw = {"log": doc.project.log_bytes, "patch": doc.project.patch_bytes,
           "attachment": doc.project.attachment_bytes}[kind](aid)
    return a, raw


def export_attachment(parent, doc, kind, aid) -> Optional[str]:
    """A log, patch or attachment kept in the project, written to a file
    (Project panel > Export...). Returns the path written."""
    a, raw = _att(doc, kind, aid)
    if kind == "log":
        # a log: Export As... -- the OVT-Suite layout as kept, or VCDS (advanced / classic)
        from .datalog import gui_export
        return gui_export.export_stored_log(parent, a.filename, raw)
    from .recent import get_last_dir, set_last_dir
    dkind = {"log": "log", "patch": "patch"}.get(kind)
    filt = {"log": "CSV data log (*.csv);;All files (*)",
            "patch": "Patch files (*.patch);;All files (*)"}.get(
                kind, "All files (*)")
    path, _f = QtWidgets.QFileDialog.getSaveFileName(
        parent, "Export %s" % a.filename,
        os.path.join(get_last_dir(dkind), a.filename), filt)
    if not path:
        return None
    with open(path, "wb") as fh:
        fh.write(raw)
    set_last_dir(path, dkind)
    return path


def kept(doc, kind) -> list:
    """The logs / patches / attachments kept in ``doc``."""
    return {"log": doc.project.logs, "patch": doc.project.patches,
            "attachment": doc.project.attachments}[kind]


def newest_first(items) -> list:
    """Kept logs / patches / attachments for display: newest first (by when
    they were added, then by their place in the list). The stored lists keep
    their order -- the log cap relies on it."""
    return [a for _i, a in sorted(enumerate(items),
                                  key=lambda p: (p[1].added or "", p[0]),
                                  reverse=True)]


def export_kept(win, kind) -> Optional[str]:
    """File > Export > Data log / Patch / Attachment: pick one of the
    project's, write it to a file."""
    ref = getattr(win.current, "project_ref", None)
    if ref is None:
        return None
    items = newest_first(kept(ref.doc, kind))
    if not items:
        return None
    a = items[0]
    if len(items) > 1:
        names = ["%s   (%s)" % (x.filename, x.added.replace("T", " ")[:16])
                 for x in items]
        pick, ok = QtWidgets.QInputDialog.getItem(
            win, "Export", "Which %s of %s?" % (kind, ref.doc.title), names,
            0, False)
        if not ok:
            return None
        a = items[names.index(pick)]
    return export_attachment(win, ref.doc, kind, a.id)


def keep_log(win, ws, path) -> bool:
    """A finished data log goes into the project of tab ``ws`` (for its
    set). The file at ``path`` is a working copy."""
    ref = getattr(ws, "project_ref", None)
    if ref is None or not path or not os.path.exists(path):
        return False
    with open(path, "rb") as fh:
        data = fh.read()
    ref.doc.project.add_log(os.path.basename(path), data, set_id=ref.sid)
    for t in ref.doc.tabs(win):
        win._workspace_changed(t)
    refresh_panel(win)
    autosave_soon(win, ref.doc)         # safe before the project is saved
    return True


def keep_patch(ws, pt, filename) -> bool:
    """A generated patch kept in tab ``ws``'s project."""
    import json
    ref = getattr(ws, "project_ref", None)
    if ref is None:
        return False
    data = json.dumps(pt.to_dict(), indent=1).encode("utf-8")
    ref.doc.project.add_patch(filename, data, set_id=ref.sid)
    for t in ref.doc.tabs(ws.win):
        ws.win._workspace_changed(t)
    refresh_panel(ws.win)
    return True


def apply_project_patch(ws, doc, pid) -> bool:
    """Apply a patch kept in ``doc`` to tab ``ws`` (Edit > Apply patch, or
    the Project panel)."""
    import json
    from . import patch as _patch
    a, raw = _att(doc, "patch", pid)
    try:
        pt = _patch.Patch.from_dict(json.loads(raw.decode("utf-8")))
    except ValueError as ex:
        QtWidgets.QMessageBox.warning(ws, "Apply Patch",
                                      "Could not read this patch: %s" % ex)
        return False
    from .gui import PatchApplyDialog
    PatchApplyDialog(ws.primary, pt, a.filename, ws).exec()
    ws.model.refresh()
    ws._status()
    return True


# --------------------------------------------------------------- panel
_PROJECT_ICON = None


def project_icon():
    """The .ovt file icon (data/ovt_project.svg; the small drawing at list
    sizes), for projects in lists -- the Project panel, the start page."""
    global _PROJECT_ICON
    if _PROJECT_ICON is None:
        from PySide6 import QtGui
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
        icon = QtGui.QIcon()
        for name, sizes in (("ovt_project_small.svg", (16, 24, 32)),
                            ("ovt_project.svg", (48, 64, 128, 256))):
            path = os.path.join(base, name)
            if os.path.exists(path):
                for n in sizes:
                    icon.addFile(path, QtCore.QSize(n, n))
        _PROJECT_ICON = icon
    return _PROJECT_ICON


def show_panel(win, focus=False):
    """Show the Project panel. ``focus`` (the menu): give it the keyboard --
    when it is collapsed, it flies out until the focus leaves it."""
    dock = panel(win)
    first = not dock.isVisible() and not dock.__dict__.get("_shown_once")
    dock.show()
    if first:
        dock.__dict__["_shown_once"] = True
        dock.restore_state()
    dock.refresh()
    if focus:
        dock.show_and_focus(dock.tree)


def toggle_panel(win):
    """View > Project panel (and its toolbar button): collapsed to its strip
    (or not shown yet) -> expanded, to stay (and given the keyboard);
    expanded -> collapsed to the strip again. The panel is never closed."""
    dock = panel(win)
    if dock.isVisible() and not dock.is_collapsed():
        dock.collapse()
        return
    show_panel(win)
    dock.expand()                       # (out of a flyout too)
    dock.raise_()
    dock.tree.setFocus()


def refresh_panel(win):
    dock = win.__dict__.get("_ovt_panel")
    if dock is not None and dock.isVisible():
        dock.refresh()


def panel(win) -> "ProjectPanel":
    dock = win.__dict__.get("_ovt_panel")
    if dock is None:
        dock = ProjectPanel(win)
        win.addDockWidget(QtCore.Qt.DockWidgetArea.LeftDockWidgetArea, dock)
        dock.hide()
        win.__dict__["_ovt_panel"] = dock
        win.tabs.currentChanged.connect(lambda _i: refresh_panel(win))
    return dock


_ROLE = QtCore.Qt.ItemDataRole.UserRole
#: True on the branch row whose tab is the current one (see _ActiveTabDelegate)
ACTIVE_ROLE = QtCore.Qt.ItemDataRole.UserRole + 1
#: width of the accent bar at the left of that row
ACTIVE_BAR_PX = 3


def active_colours(palette: QtGui.QPalette, dark: bool):
    """(bar, tint, text) for the Project panel's current-tab row: the accent
    (the palette's selection colour) as a bar, a light wash of it behind the
    row and the text in a shade of it that stays legible on that wash in
    either theme. Distinct from the selection, which is a solid fill."""
    accent = palette.color(QtGui.QPalette.ColorRole.Highlight)
    tint = QtGui.QColor(accent)
    tint.setAlpha(70 if dark else 40)
    text = accent.lighter(165) if dark else accent.darker(135)
    return accent, tint, text


class _ActiveTabDelegate(QtWidgets.QStyledItemDelegate):
    """Draws the accent bar at the left of the current tab's branch row (its
    wash, bold and colour are the item's own background, font and
    foreground)."""

    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        if index.data(ACTIVE_ROLE):
            from . import gui_theme as _th
            bar, _t, _x = active_colours(option.palette, _th.is_dark())
            r = option.rect
            painter.fillRect(QtCore.QRect(r.left(), r.top(), ACTIVE_BAR_PX, r.height()), bar)


#: the Project panel's lists of files kept with a project
_ATT_TITLE = {"logs": "Logs", "patches": "Patches", "attachments": "Attachments"}


def _att_text(a) -> str:
    """A kept item's line: a fault-code read (``dtc_report``) by when and
    how many codes, anything else by its file name."""
    from . import dtc_report as _dr
    return _dr.label(a) if _dr.is_read(a) else a.filename


def _is_kept_read(d, aid) -> bool:
    from . import dtc_report as _dr
    return any(a.id == aid and _dr.is_read(a) for a in d.project.attachments)


def _view_kept_read(win, data) -> bool:
    """Open the fault code report of a kept read; False if it is not one."""
    from . import gui_dtc_report as _gr
    return _gr.open_kept(win, data[1], data[2])
_ATT_ITEM = {"logs": "log", "patches": "patch", "attachments": "attachment"}


class ProjectPanel(AutoHideDock):
    """Every open project: its sets and branches (double-click opens one in a
    tab), each branch's history, the logs and the attachments. Right-click
    for what can be done with an item. Resizable, and collapsible to a strip
    that shows the panel when the mouse rests on it (gui_autohide)."""

    settings_key = "projects/panel"

    def __init__(self, win):
        super().__init__("Project", win)
        self.setObjectName("ProjectPanel")
        from .gui_patchdrop import DragTree
        self.tree = DragTree()      # kept files can be dragged out
        self.tree.setHeaderHidden(True)
        # several versions can be picked (Ctrl/Shift-click) to merge them
        self.tree.setSelectionMode(
            QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._menu)
        self.tree.itemDoubleClicked.connect(self._double)
        # the branch the current tab edits: accent bar, wash and an "editing" tag
        self.tree.setItemDelegate(_ActiveTabDelegate(self.tree))
        f2 = QtGui.QShortcut(QtGui.QKeySequence(QtCore.Qt.Key.Key_F2), self.tree)
        f2.setContext(QtCore.Qt.ShortcutContext.WidgetShortcut)
        f2.activated.connect(self._f2)
        # Delete: the selected logs, patches and attachments (fault-code
        # reads among them), as the menu's Remove does
        dl = QtGui.QShortcut(QtGui.QKeySequence(QtCore.Qt.Key.Key_Delete), self.tree)
        dl.setContext(QtCore.Qt.ShortcutContext.WidgetShortcut)
        dl.activated.connect(self._delete_key)
        # "Removed ... [Undo]": offered after a log, patch or attachment is
        # removed (also on the menu, as long as the project can undo it)
        self._undo_doc = None
        self._steps = {}        # id(removal batch) -> (batch, its history step)
        self._undo_bar = QtWidgets.QFrame()
        self._undo_bar.setFrameShape(QtWidgets.QFrame.Shape.StyledPanel)
        ul = QtWidgets.QHBoxLayout(self._undo_bar)
        ul.setContentsMargins(6, 2, 4, 2)
        self._undo_label = QtWidgets.QLabel()
        self._undo_label.setWordWrap(True)
        ul.addWidget(self._undo_label, 1)
        self._undo_btn = QtWidgets.QPushButton("Undo")
        self._undo_btn.clicked.connect(self._undo_remove)
        ul.addWidget(self._undo_btn)
        hide = QtWidgets.QToolButton()
        hide.setText("\u00d7")
        hide.setAutoRaise(True)
        hide.setToolTip("Dismiss (Remove can still be undone from the menu)")
        hide.clicked.connect(self._undo_bar.hide)
        ul.addWidget(hide)
        self._undo_bar.hide()
        self._undo_timer = QtCore.QTimer(self)
        self._undo_timer.setSingleShot(True)
        self._undo_timer.setInterval(45000)
        self._undo_timer.timeout.connect(self._undo_bar.hide)
        body = QtWidgets.QWidget()
        bl = QtWidgets.QVBoxLayout(body)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(2)
        bl.addWidget(self.tree, 1)
        bl.addWidget(self._undo_bar)
        self.set_body(body)
        self.setMinimumWidth(self.minimum_body_width())

    # -- building -------------------------------------------------------
    def refresh(self):
        from .gui import platform_badge
        expanded = self._expanded()
        self._active_item = None
        self.tree.clear()
        cur = self.win.current
        cur_ref = getattr(cur, "project_ref", None)
        for d in docs(self.win):
            top = QtWidgets.QTreeWidgetItem(
                ["%s%s" % (d.title, "*" if d.is_dirty(self.win) else "")])
            top.setData(0, _ROLE, ("doc", d))
            top.setIcon(0, project_icon())
            tip = [d.path or "not saved yet"]
            tip += ["%s: %s" % (k, v.replace("\n", " / "))
                    for k, v in d.project.info_rows()]
            tip.append("Double-click for the project information")
            top.setToolTip(0, "\n".join(tip))
            f = top.font(0)
            f.setBold(True)
            top.setFont(0, f)
            self.tree.addTopLevelItem(top)
            open_ = {(t.project_ref.sid, t.project_ref.bid): t
                     for t in d.tabs(self.win)}
            for s in d.project.sets:
                badge, long_name, col = platform_badge(s.platform)
                si = QtWidgets.QTreeWidgetItem(["%s  %s" % (badge, s.name)])
                tip = "%s -- %s" % (long_name, ", ".join(m.label for m in s.members))
                mm = _sb._main_member(d.project, s.id)
                if mm is not None and mm.definition:
                    tip += "\nDefinition: %s (%s)" % (
                        os.path.basename(mm.definition.get("path", "")),
                        str(mm.definition.get("type", "")).upper())
                ft = flashed_text(d.project, s.id)
                if ft:
                    tip += "\n" + ft
                si.setToolTip(0, tip)
                si.setData(0, _ROLE, ("set", d, s.id))
                if col is not None:
                    pm = QtGui.QPixmap(10, 10)
                    pm.fill(col)
                    si.setIcon(0, QtGui.QIcon(pm))
                top.addChild(si)
                self._hardware_item(d, s, si, open_)
                bad = set()
                if d.project.report.damaged or d.project.report.missing:
                    bad = set(d.project.unreadable_checkpoints(s.id))
                for b in s.branches:
                    tab = open_.get((s.id, b.id))
                    star = "★ " if s.active is not None and b.id == s.active.id else ""
                    editing = tab is not None and tab is cur
                    bi = QtWidgets.QTreeWidgetItem(["%s%s%s%s" % (
                        star, b.name, "*" if tab is not None and tab.is_dirty() else "",
                        "   · editing" if editing else "   (open)" if tab else "")])
                    bi.setData(0, _ROLE, ("branch", d, s.id, b.id))
                    bi.setToolTip(0, "The tab you are editing" if editing
                                  else "Double-click to open in a tab")
                    if editing:
                        self._mark_active(bi)
                    si.addChild(bi)
                    flashed = d.project.last_flashed(s.id) or {}
                    for c in s.lineage(b.head):
                        text = _ck_text(c)
                        is_flashed = flashed.get("checkpoint") == c.id
                        badge = setup_badge(d.project, s.id, c.id)
                        if badge:
                            text += "   " + badge
                        ci = QtWidgets.QTreeWidgetItem([text])
                        ci.setData(0, _ROLE, ("ck", d, s.id, b.id, c.id))
                        # the flag leads the row, in a column of its own that
                        # every version keeps, so it shows however long the
                        # name is and the names stay in line
                        ci.setIcon(0, flashed_icon(is_flashed))
                        # the whole row, so a long name can be read
                        tips = [text]
                        if is_flashed:
                            tips.append("Flashed to the ECU %s" % (
                                flashed.get("ts") or "").replace("T", " ")[:16])
                        ci.setToolTip(0, "\n".join(tips))
                        if c.id in bad:
                            ci.setForeground(0, QtGui.QBrush(QtGui.QColor("red")))
                        bi.addChild(ci)
            for kind, lst in (("logs", d.project.logs),
                              ("patches", d.project.patches),
                              ("attachments", d.project.attachments)):
                li = QtWidgets.QTreeWidgetItem(["%s (%d)%s" % (
                    _ATT_TITLE[kind], len(lst),
                    "  -- keeps %d" % d.project.max_logs
                    if kind == "logs" and d.project.max_logs else "")])
                li.setData(0, _ROLE, (kind, d))
                top.addChild(li)
                for a in newest_first(lst):
                    from . import gui_external as _ext
                    ai = QtWidgets.QTreeWidgetItem(["%s%s%s%s" % (
                        "📌 " if a.pinned else "", _att_text(a),
                        "  (VCDS)" if kind == "logs"
                        and (a.extra or {}).get("layout") == "vcds" else "",
                        _ext.badge(self.win, d, _ATT_ITEM[kind], a.id))])
                    where = ""
                    if a.set:
                        try:
                            where = "\n" + d.project.set(a.set).name
                        except KeyError:
                            pass
                    ai.setToolTip(0, "%s%s%s\nRight-click to export" % (
                        a.added.replace("T", " "), where,
                        ("\n" + a.note) if a.note else ""))
                    ai.setData(0, _ROLE, (_ATT_ITEM[kind], d, a.id))
                    li.addChild(ai)
            top.setExpanded(True)
            for i in range(top.childCount()):
                ch = top.child(i)
                key = self._key(ch)
                if key in expanded or (expanded == set() and
                                       ch.data(0, _ROLE)[0] == "set"):
                    ch.setExpanded(True)
                for j in range(ch.childCount()):
                    if self._key(ch.child(j)) in expanded:
                        ch.child(j).setExpanded(True)
            act = getattr(self, "_active_item", None)
            if act is not None and act.parent() is not None:
                act.parent().setExpanded(True)
            if cur_ref is not None and cur_ref.doc is d:
                self.tree.setCurrentItem(top)

    def _mark_active(self, item) -> None:
        """The current tab's branch row: bold, in the accent's shade, on a
        wash of it, with the delegate's accent bar (option A of the panel's
        current-tab marking). Its set is expanded so the row is in view."""
        from . import gui_theme as _th
        _bar, tint, text = active_colours(self.tree.palette(), _th.is_dark())
        item.setData(0, ACTIVE_ROLE, True)
        item.setBackground(0, QtGui.QBrush(tint))
        item.setForeground(0, QtGui.QBrush(text))
        f = item.font(0)
        f.setBold(True)
        item.setFont(0, f)
        self._active_item = item

    def _hardware_item(self, d, s, si, open_):
        """The set's "Fitted: ..." line: what the project records as fitted
        against what the active branch (with its tab's unsaved edits) is set
        up for. None when nothing is recorded."""
        b = s.active
        tab = open_.get((s.id, b.id)) if b is not None else None
        line, tip = hardware_text(d.project, s.id, b.head if b is not None else None,
                                  tab is not None and tab.is_dirty())
        if not line:
            return None
        hi = QtWidgets.QTreeWidgetItem(["\U0001f527 " + line])
        hi.setData(0, _ROLE, ("hardware", d, s.id))
        hi.setToolTip(0, "%s\n(\"This version\": the head of branch %s.)\n"
                         "Double-click to edit the records (Project information)"
                      % (tip, b.name if b is not None else "?"))
        if "\u2014" in line:                     # set up for something else
            hi.setForeground(0, QtGui.QBrush(QtGui.QColor("#c07000")))
        si.addChild(hi)
        return hi

    @staticmethod
    def _key(item):
        data = item.data(0, _ROLE)
        if not data:
            return None
        return tuple(x if isinstance(x, str) else id(x) for x in data)

    def _expanded(self):
        out = set()

        def walk(it):
            for i in range(it.childCount()):
                ch = it.child(i)
                if ch.isExpanded():
                    out.add(self._key(ch))
                walk(ch)
        walk(self.tree.invisibleRootItem())
        return out

    # -- acting -----------------------------------------------------------
    def _double(self, item, _col=0):
        data = item.data(0, _ROLE)
        if not data:
            return
        if data[0] in ("doc", "hardware"):
            edit_info(self.win, data[1])
        elif data[0] == "branch":
            open_branch(self.win, data[1], data[2], data[3])
        elif data[0] == "ck":
            ws = self._tab_for(data[1], data[2], data[3]) or \
                open_branch(self.win, data[1], data[2], data[3])
            if ws is not None:
                compare_with_checkpoint(ws, data[4])
        elif data[0] == "patch":
            self._apply_patch(data)
        elif data[0] == "log":
            self._view_log(data)            # view it; Export... is on the menu
        elif data[0] == "attachment":
            if not _view_kept_read(self.win, data):     # a fault-code read: its report
                self._open_external(data)

    #: tree items that Remove takes away (a log, a patch, an attachment)
    _REMOVABLE = ("log", "patch", "attachment")

    def _picked_items(self, item, d):
        """The selected logs, patches and attachments of ``d`` (just ``item``
        when it is not among the selected), as their item data."""
        sel = self.tree.selectedItems()
        if item not in sel:
            return [item.data(0, _ROLE)]
        out, seen = [], set()
        for it in sel:
            x = it.data(0, _ROLE)
            if x and x[0] in self._REMOVABLE and x[1] is d and (x[0], x[2]) not in seen:
                seen.add((x[0], x[2]))
                out.append(x)
        return out

    def _remove_items(self, d, picked):
        """Remove ``picked`` (item data of logs, patches, attachments) from
        ``d``; several are confirmed first."""
        if not picked:
            return
        if len(picked) > 1:
            names = {"log": "log", "patch": "patch", "attachment": "attachment"}
            kinds = sorted({names[x[0]] for x in picked})
            what = ("%d %ss" % (len(picked), kinds[0]) if len(kinds) == 1
                    else "%d items" % len(picked))
            if QtWidgets.QMessageBox.question(
                    self, "Remove", "Remove %s from the project?" % what)                     != QtWidgets.QMessageBox.StandardButton.Yes:
                return

        gone = []

        def run():
            from . import gui_external as _ext
            for x in picked:
                _ext.erase_item(self.win, d, x[0], x[2])    # its open copy goes
            # one step, which Undo puts back
            gone.extend(d.project.take_attachments([(x[0], x[2]) for x in picked]))
            # ... also in the undo history of the project's tab (Ctrl+Z)
            from . import gui_removeundo as _ru
            batch = d.project.last_removed_batch()
            self._steps[id(batch)] = (batch, _ru.record(self, d, batch))
        self._do(d, run)
        if gone:
            self._offer_undo(d, gone)

    def _offer_undo(self, d, gone):
        """Show "Removed ... Undo" for what was just removed from ``d``."""
        name = gone[0][1].filename
        if len(name) > 40:
            name = name[:37] + "..."
        self._undo_doc = d
        self._undo_label.setText("Removed %s." % (
            "\"%s\"" % name if len(gone) == 1 else "%d items" % len(gone)))
        self._undo_bar.show()
        self._undo_timer.start()

    def _undo_remove(self, d=None):
        """Put back what the last Remove took out of ``d`` (the project the
        bar is about when not given)."""
        d = d if isinstance(d, ProjectDoc) else self._undo_doc
        self._undo_bar.hide()
        self._undo_timer.stop()
        if d is None:
            return
        back = []

        def run():
            from . import gui_removeundo as _ru
            batch = d.project.last_removed_batch()
            held = self._steps.get(id(batch)) if batch is not None else None
            if held is not None and held[0] is batch and held[1] is not None \
                    and _ru.take_back(held[1]):
                back.extend((k, a) for k, a, _d, _i in batch)
            else:
                back.extend(d.project.restore_removed())
        self._do(d, run)
        if back:
            self.win.statusBar().showMessage(
                "Restored %s." % ("\"%s\"" % back[0][1].filename
                                 if len(back) == 1 else "%d items" % len(back)), 6000)
        if d.project.last_removed():            # an earlier removal is still undoable
            self._offer_undo(d, d.project.last_removed())

    def after_removal_step(self, d, removed):
        """A removal was undone (``removed`` False) or redone from the undo
        history: show the project as it is now, and the bar for what can still
        be undone."""
        self._changed(d)
        last = d.project.last_removed()
        if last:
            self._offer_undo(d, last)
        elif self._undo_doc is d:
            self._undo_bar.hide()
            self._undo_timer.stop()

    def _delete_key(self):
        item = self.tree.currentItem()
        sel = self.tree.selectedItems()
        if item not in sel:
            item = sel[0] if sel else None
        data = item.data(0, _ROLE) if item is not None else None
        if not data or data[0] not in self._REMOVABLE:
            return
        self._remove_items(data[1], self._picked_items(item, data[1]))

    def _picked_versions(self, item, d, sid):
        """The selected versions of the same set as ``item`` (just ``item``
        when it is not among the selected)."""
        sel = self.tree.selectedItems()
        if item not in sel:
            return [item.data(0, _ROLE)[4]]
        out = []
        for it in sel:
            x = it.data(0, _ROLE)
            if x and x[0] == "ck" and x[1] is d and x[2] == sid and x[4] not in out:
                out.append(x[4])
        return out

    def _merge(self, d, sid, cids):
        s = d.project.set(sid)
        names = [s.checkpoint(c).label for c in cids if s.checkpoint(c)]
        name, ok = QtWidgets.QInputDialog.getText(
            self, "Merge versions",
            "Merge %d versions into one? The newest keeps its place; reverting "
            "to it still gives the same bytes.\n\nName for the merged version:"
            % len(cids), QtWidgets.QLineEdit.EchoMode.Normal,
            "; ".join(n for n in names if n))
        if not ok:
            return
        try:
            merge_versions(self.win, d, sid, cids, name.strip())
        except (ValueError, KeyError) as ex:
            QtWidgets.QMessageBox.information(self, "Merge versions", str(ex))

    def _tab_for(self, d, sid, bid):
        for t in d.tabs(self.win):
            if t.project_ref.sid == sid and t.project_ref.bid == bid:
                return t
        return None

    def _undo_menu_action(self, m, d):
        """Add "Undo remove" to menu ``m`` when project ``d`` has a removal to undo."""
        last = d.project.last_removed()
        if last:
            names = last[0][1].filename if len(last) == 1 else "%d items" % len(last)
            if m.actions():
                m.addSeparator()
            m.addAction("Undo remove (%s)" % names, lambda: self._undo_remove(d))

    def _menu(self, pos):
        item = self.tree.itemAt(pos)
        if item is None:
            m = QtWidgets.QMenu(self)           # empty space: only the undo, if any
            for d in docs(self.win):
                self._undo_menu_action(m, d)
            if m.actions():
                m.exec(self.tree.viewport().mapToGlobal(pos))
            return
        data = item.data(0, _ROLE)
        if not data:
            return
        kind, d = data[0], data[1]
        m = QtWidgets.QMenu(self)
        if kind == "doc":
            m.addAction("Project information...", lambda: edit_info(self.win, d))
            m.addAction("Add files to the project...", lambda: add_files(self.win, d))
            m.addAction("Save project", lambda: self._save_doc(d))
            m.addAction("Rename project...", lambda: self._rename_doc(d))
            m.addAction("Keep at most ... logs", lambda: self._log_cap(d))
            m.addSeparator()
            m.addAction("Close project", lambda: close_project(self.win, d))
            self._undo_menu_action(m, d)
        elif kind == "set":
            sid = data[2]
            m.addAction("Rename...", lambda: self._rename_set(d, sid))
            from . import gui_original as _orig
            io_ = m.addAction("Import a new original...",
                              lambda: _orig.import_original(self.win, d, sid))
            io_.setToolTip("Make another file of the same software the "
                           "original of this binary; the original it has "
                           "becomes a version based on it.")
            from . import platforms as _pf
            if d.project.set(sid).platform in _pf.COMPANION_OF:
                m.addSeparator()
                pw = m.addAction("Pair with a flash...", lambda: self._pair_eeprom(d, sid))
                pw.setToolTip("Link this EEPROM / internal flash to a flash of "
                              "the project: that flash follows its latest "
                              "version, and it keeps its own versions and tab")
                from .project import companions as _co
                for fs in _co.flashes_using(d.project, sid):
                    role = next((r for r, c in _co.links(d.project, fs.id).items()
                                 if c.id == sid), None)
                    if role is None:        # a link that no longer matches
                        continue
                    m.addAction("Unlink from %s" % fs.name,
                                lambda _c=False, f=fs.id, r=role:
                                (_co.unlink(d.project, f, r), self.refresh()))
            else:
                from .project import companions as _co
                for role, c in _co.links(d.project, sid).items():
                    m.addAction("Open %s (%s)" % (c.name, role.upper() if role == "mpc" else "EEPROM"),
                                lambda _c=False, cid=c.id: open_branch(
                                    self.win, d, cid, d.project.set(cid).active.id))
            main = _sb._main_member(d.project, sid)
            if main is not None:
                m.addSeparator()
                m.addAction("Attach a definition (XDF, A2L, KP, OLS, DAM)...",
                            lambda: self._attach_def(d, sid))
                pa = m.addAction("Definition placement...",
                                 lambda: self._place_def(d, sid))
                pa.setEnabled(bool(main.definition))
                if main.definition and module_defines(self.win, d, sid):
                    hb = m.addAction("Hide the module's built-in maps")
                    hb.setCheckable(True)
                    hb.setChecked(main.definition.get("use") == "instead")
                    hb.setToolTip("Show only the attached definition's maps. The "
                                  "module still corrects the checksums.")
                    hb.toggled.connect(
                        lambda on: self._hide_builtin(d, sid, on))
                rm = m.addAction("Remove the definition",
                                 lambda: self._remove_def(d, sid))
                rm.setEnabled(bool(main.definition))
            m.addSeparator()
            rb = m.addAction("Remove from the project...",
                             lambda: remove_binary(self.win, d, sid))
            rb.setEnabled(len(d.project.sets) > 1)
            if len(d.project.sets) < 2:
                rb.setToolTip("A project keeps at least one binary")
        elif kind == "branch":
            sid, bid = data[2], data[3]
            m.addAction("Open in a tab", lambda: open_branch(self.win, d, sid, bid))
            m.addAction("Make it the active branch",
                        lambda: self._do(d, lambda: d.project.set_active(sid, bid)))
            m.addAction("Rename...", lambda: self._rename_branch(d, sid, bid))
            from . import gui_projcompare as _gpc  # another project's version
            _gpc.add_menu(m, self.win, d, sid, bid)
            m.addAction("New branch from here...",
                        lambda: self._new_branch(d, sid, d.project.set(sid)
                                                 .branch(bid).head))
            m.addSeparator()
            de = m.addAction("Delete branch...",
                             lambda: self._delete_branch(d, sid, bid))
            de.setEnabled(len(d.project.set(sid).branches) > 1
                          and self._tab_for(d, sid, bid) is None)
            if self._tab_for(d, sid, bid) is not None:
                de.setToolTip("Close its tab first")
        elif kind == "ck":
            sid, bid, cid = data[2], data[3], data[4]
            picked = self._picked_versions(item, d, sid)
            if len(picked) >= 2:
                m.addAction("Merge %d versions into one..." % len(picked),
                            lambda: self._merge(d, sid, picked))
                m.addSeparator()
            m.addAction("Compare with this version",
                        lambda: self._double(item))
            from . import gui_projcompare as _gpc  # another project's version
            _gpc.add_menu(m, self.win, d, sid, bid)
            m.addAction("Revert the branch to this version...",
                        lambda: self._revert(d, sid, bid, cid))
            m.addAction("New branch from this version...",
                        lambda: self._new_branch(d, sid, cid))
            from . import gui_original as _orig    # a file into the history
            ia = m.addAction("Insert a file as a version after this...",
                             lambda: _orig.insert_version(self.win, d, sid, bid, cid))
            ia.setToolTip("Put another file of the same software into the "
                          "history right after this version; the versions "
                          "after it keep their bytes.")
            ib = m.addAction("Insert a file as a version before this...",
                             lambda: _orig.insert_version(self.win, d, sid, bid,
                                                          cid, before=True))
            ib.setToolTip("Right before this version (before the original: "
                          "the file becomes the new original).")
            m.addSeparator()
            m.addAction("Open this version (read-only)",
                        lambda: self._view_version(d, sid, bid, cid))
            m.addAction("Export this version...",
                        lambda: export_version(self, d, sid, cid))
            m.addSeparator()
            rn = m.addAction("Rename...", lambda: self._rename_version(d, sid, cid))
            rn.setShortcut(QtGui.QKeySequence(QtCore.Qt.Key.Key_F2))
        elif kind == "hardware":
            m.addAction("Fitted hardware (Project information)...",
                        lambda: edit_info(self.win, d))
        elif kind in ("logs", "patches", "attachments"):
            m.addAction("Add %s..." % _ATT_ITEM[kind],
                        lambda: self._add_att(d, kind))
            if kind == "logs":
                m.addAction("Keep at most ... logs", lambda: self._log_cap(d))
            self._undo_menu_action(m, d)
        elif kind in ("log", "patch", "attachment"):
            aid = data[2]
            if kind == "patch":
                ap = m.addAction("Apply to this tab...",
                                 lambda: self._apply_patch(data))
                cur = self.win.current
                ap.setEnabled(cur is not None and cur.primary is not None)
            elif kind == "log":
                m.addAction("Open in Data logging", lambda: self._view_log(data))
                from . import gui_ai as _ga
                m.addAction("Summarise with AI...",
                            lambda: _ga.summarise_log(self.win, d, aid))
            elif _is_kept_read(d, aid):
                m.addAction("View fault code report",
                            lambda: _view_kept_read(self.win, data))
            m.addAction("Open externally", lambda: self._open_external(data))
            from . import gui_external as _ext
            _a, _raw = _att(d, kind, aid)
            _prog = _ext.program_for(_a.filename)
            if _prog:
                m.addAction("Open with %s" % os.path.basename(_prog.rstrip("/")),
                            lambda: _ext.open_with(self.win, d, kind, aid, False))
            m.addAction("Open with...", lambda: _ext.open_with(
                self.win, d, kind, aid))
            m.addAction("Show copy in folder", lambda: _ext.reveal(
                self.win, d, kind, aid))
            m.addAction("Export...", lambda: self._export_att(data))
            rn = m.addAction("Rename...", lambda: self._rename_att(data))
            rn.setShortcut(QtGui.QKeySequence(QtCore.Qt.Key.Key_F2))
            if kind == "log":
                a = next(x for x in d.project.logs if x.id == aid)
                m.addAction("Unpin" if a.pinned else "Pin (never auto-deleted)",
                            lambda: self._do(d, lambda: d.project.pin_log(
                                aid, not a.pinned)))
            m.addSeparator()
            picked = self._picked_items(item, d)
            rm = m.addAction("Remove %d items" % len(picked) if len(picked) > 1
                             else "Remove", lambda: self._remove_items(d, picked))
            rm.setShortcut(QtGui.QKeySequence(QtCore.Qt.Key.Key_Delete))
            self._undo_menu_action(m, d)
        m.exec(self.tree.viewport().mapToGlobal(pos))

    def _do(self, d, fn):
        try:
            fn()
        except Exception as ex:
            QtWidgets.QMessageBox.warning(self, "Project", str(ex))
        self._changed(d)

    def _changed(self, d):
        for t in d.tabs(self.win):
            self.win._workspace_changed(t)
        self.refresh()

    def _save_doc(self, d):
        tabs = d.tabs(self.win)
        if tabs:
            save(tabs[0])
        elif d.path:
            from . import gui_disksync as _dsg
            _dsg.write(self.win, d)
        self.refresh()

    def _rename_doc(self, d):
        name, ok = QtWidgets.QInputDialog.getText(
            self, "Rename project", "Name:", text=d.title)
        if ok and name.strip():
            d.project.name = name.strip()
            d.project._touch()
            self._changed(d)

    def _pair_eeprom(self, d, sid):
        from . import gui_eeprompair as _pair
        if _pair.pair_with_flash(self.win, d, sid):
            self.refresh()

    def _rename_set(self, d, sid):
        s = d.project.set(sid)
        name, ok = QtWidgets.QInputDialog.getText(
            self, "Rename", "Name:", text=s.name)
        if ok and name.strip():
            self._do(d, lambda: d.project.rename_set(sid, name.strip()))

    def _f2(self):
        """F2: rename the selected version (or set, or branch)."""
        item = self.tree.currentItem()
        data = item.data(0, _ROLE) if item is not None else None
        if not data:
            return
        if data[0] == "ck":
            self._rename_version(data[1], data[2], data[4])
        elif data[0] == "set":
            self._rename_set(data[1], data[2])
        elif data[0] == "branch":
            self._rename_branch(data[1], data[2], data[3])
        elif data[0] in self._REMOVABLE:
            self._rename_att(data)

    def _rename_att(self, data):
        """Rename a kept log, patch or attachment (F2 / right-click)."""
        kind, d, aid = data[0], data[1], data[2]
        try:
            a, _raw = _att(d, kind, aid)
        except (KeyError, StopIteration):
            return
        from . import dtc_report as _dr
        if _dr.is_read(a):
            prompt = "Title:"
        else:
            ext = os.path.splitext(a.filename)[1]
            prompt = "Name%s:" % (" (typed without an extension it keeps %s)"
                                  % ext if ext else "")
        name, ok = QtWidgets.QInputDialog.getText(
            self, "Rename %s" % kind, prompt, text=_att_text(a))
        if ok and name.strip() and name.strip() != _att_text(a):
            self._do(d, lambda: d.project.rename_attachment(kind, aid, name))

    def _view_version(self, d, sid, bid, cid):
        from . import gui_viewonly as _vo
        _vo.open_version(self.win, d, sid, bid, cid)

    def _rename_version(self, d, sid, cid):
        c = d.project.set(sid).checkpoint(cid)
        if c is None:
            return
        name, ok = QtWidgets.QInputDialog.getText(
            self, "Rename version",
            "Name (leave it empty for the automatic name):", text=c.label)
        if ok:
            rename_version(self.win, d, sid, cid, name)

    def _rename_branch(self, d, sid, bid):
        b = d.project.set(sid).branch(bid)
        name, ok = QtWidgets.QInputDialog.getText(
            self, "Rename branch", "Name:", text=b.name)
        if ok and name.strip():
            self._do(d, lambda: d.project.rename_branch(sid, bid, name.strip()))

    def _new_branch(self, d, sid, cid):
        name, ok = QtWidgets.QInputDialog.getText(
            self, "New branch", "Name of the new branch (e.g. Stage 1, Economy):")
        if not ok or not name.strip():
            return
        try:
            b = d.project.fork(sid, name.strip(), at=cid)
        except Exception as ex:
            QtWidgets.QMessageBox.warning(self, "New branch", str(ex))
            return
        self._changed(d)
        open_branch(self.win, d, sid, b.id)

    def _delete_branch(self, d, sid, bid):
        b = d.project.set(sid).branch(bid)
        if QtWidgets.QMessageBox.question(
                self, "Delete branch",
                "Delete the branch \"%s\"? Its history stays in the project "
                "(and the as-read original always does)." % b.name) \
                != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        self._do(d, lambda: d.project.delete_branch(sid, bid))

    def _revert(self, d, sid, bid, cid):
        tab = self._tab_for(d, sid, bid)
        if tab is not None and tab.is_dirty():
            QtWidgets.QMessageBox.information(
                self, "Revert", "That branch's tab has unsaved changes. Save or "
                "undo them first.")
            return
        c = d.project.set(sid).checkpoint(cid)
        if QtWidgets.QMessageBox.question(
                self, "Revert", "Make \"%s\" the branch's current version? "
                "This adds a new version to the history; nothing is lost."
                % (c.label or c.kind)) != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        try:
            d.project.revert(sid, bid, cid)
        except Exception as ex:
            QtWidgets.QMessageBox.warning(self, "Revert", str(ex))
            return
        if tab is not None:
            reload_tab(tab)
        self._changed(d)

    def _add_att(self, d, kind):
        from .recent import get_last_dir, set_last_dir
        dkind = {"logs": "log", "patches": "patch"}.get(kind)
        filt = {"logs": "Logs (*.csv *.log *.txt);;All files (*)",
                "patches": "Patch files (*.patch);;All files (*)"}.get(
                    kind, "All files (*)")
        paths, _f = QtWidgets.QFileDialog.getOpenFileNames(
            self, "Add to project", get_last_dir(dkind), filt)
        cur = self.win.current
        sid = cur.project_ref.sid if getattr(cur, "project_ref", None) is not None \
            and cur.project_ref.doc is d else None
        for p in paths:
            with open(p, "rb") as fh:
                data = fh.read()
            if kind == "logs":
                d.project.add_log(os.path.basename(p), data, set_id=sid)
            elif kind == "patches":
                d.project.add_patch(os.path.basename(p), data, set_id=sid)
            else:
                d.project.add_attachment(os.path.basename(p), data, set_id=sid)
            set_last_dir(p, dkind)
        if paths:
            self._changed(d)

    def _open_external(self, data):
        from . import gui_external as _ext
        _ext.open_default(self.win, data[1], data[0], data[2])

    def _export_att(self, data):
        kind, d, aid = data[0], data[1], data[2]
        export_attachment(self, d, kind, aid)

    def _apply_patch(self, data):
        _kind, d, aid = data[0], data[1], data[2]
        cur = self.win.current
        if cur is None or cur.primary is None:
            return
        apply_project_patch(cur, d, aid)

    def _view_log(self, data):
        _kind, d, aid = data[0], data[1], data[2]
        a = next(x for x in d.project.logs if x.id == aid)
        path = os.path.join(d.tmpdir, "logs", a.id, a.filename)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(d.project.log_bytes(aid))
        self.win.open_datalog()
        dlg = self.win.__dict__.get("_datalog_dlg")
        if dlg is not None and hasattr(dlg, "view_file"):
            dlg.view_file(path)             # in the Log file tab, brought forward
        elif dlg is not None and hasattr(dlg, "_load_view"):
            dlg._load_view(path)

    def _attach_def(self, d, sid):
        from .definitions import FILTER
        from .recent import get_last_dir, set_last_dir
        path, _f = QtWidgets.QFileDialog.getOpenFileName(
            self, "Attach a definition", get_last_dir("definition"), FILTER)
        if not path:
            return
        set_last_dir(path, "definition")
        attach_definition(self.win, d, sid, path)
        self._changed(d)

    def _hide_builtin(self, d, sid, on):
        if hide_builtin_maps(self.win, d, sid, on):
            self._changed(d)

    def _place_def(self, d, sid):
        if definition_placement(self.win, d, sid):
            self._changed(d)

    def _remove_def(self, d, sid):
        main = _sb._main_member(d.project, sid)
        self._do(d, lambda: d.project.remove_definition(sid, main.id))
        self._reload_set(d, sid)

    def _reload_set(self, d, sid):
        reload_set(self.win, d, sid)

    def _log_cap(self, d):
        n, ok = QtWidgets.QInputDialog.getInt(
            self, "Logs kept", "Keep at most this many logs (0 = no limit). The "
            "oldest unpinned logs are deleted first; pinned logs are always "
            "kept.", d.project.max_logs, 0, 10000)
        if ok:
            self._do(d, lambda: setattr(d.project, "max_logs", n))


__all__ = ["open_project", "open_branch", "load_ref", "save", "save_as",
           "save_as_project", "is_project", "parse_ref", "exists", "show_panel",
           "session_groups", "session_project",
           "offer_recovery", "install_autosave", "install_disk_watch",
           "shutdown"]
