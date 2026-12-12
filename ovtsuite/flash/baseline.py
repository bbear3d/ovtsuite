# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""What a "write only the changes" write compares the file with.

A plain file's baseline is the file as it was opened: whatever is edited
after that is a change. A project tab has a better one, because the project
remembers what the control unit was given: its **last flashed version**, else
the **original** (the as-read root of the version history).

The session's own ``original`` is the wrong baseline for a project tab: a tab
is rebuilt from the branch's latest version every time it is opened or
reloaded, so ``original`` is then that version -- and when the latest version
is replaced or inserted from an external file, the tab reloads and the file
"as opened" is the new one. The flasher then sees nothing changed from the
version before it, and "Write only the changes" stays greyed.
"""
from __future__ import annotations

from typing import Optional, Tuple


def _source_tab(window):
    """The tab a write sends (the one marked as flashed afterwards)."""
    d = getattr(window, "__dict__", {})
    return d.get("_flash_source") or getattr(window, "current", None)


def _version_name(c) -> str:
    return (c.label or c.kind or c.id) if c is not None else ""


def project_baseline(window, size: Optional[int] = None
                     ) -> Optional[Tuple[bytes, str]]:
    """``(bytes, description)`` of the version of the project in front that
    the control unit holds -- the last flashed one, else the original -- as
    the tab's main image; None when the tab is not a project's, the version
    cannot be read, or it is not ``size`` bytes (the tab's image)."""
    tab = _source_tab(window)
    ref = getattr(tab, "project_ref", None)
    if ref is None:
        return None
    try:
        from ..project import sessionbridge as _sb
        proj, s = ref.doc.project, ref.set
        main = _sb._main_member(proj, s.id)
        head = ref.branch.head
        flashed = proj.last_flashed(s.id) or {}
        c = s.checkpoint(flashed.get("checkpoint") or "")
        if c is not None:
            what = "the version last flashed (%s)" % _version_name(c)
        else:
            c = s.root_of(head)
            what = "the original (%s)" % _version_name(c)
        if c is None or main is None:
            return None
        data = proj.state(s.id, c.id).get(main.id)
    except Exception:                                   # noqa: BLE001
        return None
    if data is None or (size is not None and len(data) != size):
        return None
    return bytes(data), what


def changes_baseline(window, prim) -> Tuple[bytes, str]:
    """``(bytes, description)`` that ``prim`` (the open session) is compared
    with: the project's flashed version or original for a project tab
    (:func:`project_baseline`), else the file as it was opened."""
    own = bytes(prim.original)
    found = project_baseline(window, len(bytes(prim.binfile.data)))
    if found is not None:
        return found
    return own, "the file was opened"


def _set_version(proj, s, head, member, size):
    """``(bytes, description)`` of ``member`` of set ``s`` in the version the
    control unit holds -- the last flashed one, else the original of the
    branch whose head is ``head``; None when it cannot be read or is not
    ``size`` bytes."""
    try:
        flashed = proj.last_flashed(s.id) or {}
        c = s.checkpoint(flashed.get("checkpoint") or "")
        if c is not None:
            what = "the version last flashed (%s)" % _version_name(c)
        else:
            c = s.root_of(head)
            what = "the original (%s)" % _version_name(c)
        if c is None or member is None:
            return None
        data = proj.state(s.id, c.id).get(member.id)
    except Exception:                                   # noqa: BLE001
        return None
    if data is None or (size is not None and len(data) != size):
        return None
    return bytes(data), what


def eeprom_baseline(window, size: int = 512) -> Optional[Tuple[bytes, str]]:
    """``(bytes, description)`` the EEPROM the tab holds is compared with by a
    "write only the changes" EEPROM write, or None when the tab has no baseline
    for it (the changes cannot then be told from the rest).

    * a project tab: the EEPROM's own set (a linked companion, an EEPROM
      read open on its own, or the flash set's own EEPROM member) in the
      version last flashed, else its original;
    * a backup read or opened: the EEPROM as it was read;
    * an EEPROM image or a container's EEPROM: the file as it was opened."""
    tab = getattr(window, "__dict__", {}).get("_flash_source") or window
    ref = getattr(tab, "project_ref", None)
    if ref is not None:
        try:
            from ..project import companions as _co
            proj, s = ref.doc.project, ref.set
            if getattr(tab, "is_eeprom_image", lambda: False)():
                return project_baseline(tab, size)
            comp = _co.links(proj, s.id).get("eeprom")
            if comp is not None and comp.active is not None:
                return _set_version(proj, comp, comp.active.head,
                                    _co.main_member(comp), size)
            m = s.member("eeprom")
            if m is not None:
                return _set_version(proj, s, ref.branch.head, m, size)
        except Exception:                               # noqa: BLE001
            return None
        return None
    held = getattr(tab, "_eeprom", None)
    if held is not None:
        orig = getattr(tab, "_eeprom_orig", None)
        return ((bytes(orig), "the EEPROM was read or opened")
                if orig is not None and len(orig) == size else None)
    prim = getattr(tab, "primary", None)
    if prim is None:
        return None
    try:
        if getattr(tab, "is_eeprom_image", lambda: False)():
            data = bytes(prim.original)
        else:
            data = dict(prim._container_regions()).get(prim.EEPROM_REGION)
    except Exception:                                   # noqa: BLE001
        return None
    if data is None or len(data) != size:
        return None
    return bytes(data), "the file was opened"
