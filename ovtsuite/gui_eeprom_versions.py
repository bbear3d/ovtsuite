# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""What the EEPROM editor can compare the EEPROM with: the saved versions of
the project set that holds it, the tab's own comparison, or what the file was
when it was loaded.

The editor takes ``[(label, bytes, version id or None)]`` (``versions=``), the
original first; this module builds that list for a tab. The editor never reads
a project itself.

The editor's list is short: the original and the :data:`RECENT` newest
versions of the branch. Any older version is chosen the way it is for every
other binary -- in the project panel (double-click it, or **Compare with this
version**) or **File > Compare with saved version** -- which sets the tab's
comparison; the editor then lists and opens on it.
"""
from __future__ import annotations

from typing import List, Optional, Tuple

#: how many of the newest versions the editor's list offers, besides the
#: original
RECENT = 5

Version = Tuple[str, bytes, Optional[str]]
Versions = List[Version]


def _label(c) -> str:
    """How a checkpoint of the EEPROM's set reads in the editor's list."""
    if c.parent is None:
        return "Original (%s)" % ("as read" if c.kind == "read"
                                  else (c.label or "imported"))
    when = (c.ts or "").replace("T", " ")[:16]
    what = c.label or c.kind
    return "%s (%s)" % (what, when) if when else what


def _bytes_at(proj, eeprom_set, member, c) -> Optional[bytes]:
    try:
        data = proj.state(eeprom_set.id, c.id).get(member.id)
    except Exception:                   # a version that cannot be rebuilt
        return None
    return None if data is None else bytes(data)


def _branch_head(eeprom_set, ws=None, own: bool = False) -> Optional[str]:
    if own and ws is not None:
        return ws.project_ref.branch.head
    return eeprom_set.active.head if eeprom_set.active is not None else None


def _set_versions(proj, eeprom_set, head, keep=()) -> Versions:
    """The original, then the :data:`RECENT` newest versions on the branch
    ending at ``head`` (newest first), then any of ``keep`` (version ids the
    tab compares with) that are older than those."""
    from .project import companions as _co
    m = _co.main_member(eeprom_set)
    if m is None or head is None:
        return []
    chain = eeprom_set.lineage(head)                # newest first
    if not chain:
        return []
    root, rest = chain[-1], chain[:-1]
    picked = [root] + rest[:RECENT]
    for cid in keep:
        c = eeprom_set.checkpoint(cid)
        if c is not None and c.id not in {x.id for x in picked}:
            picked.append(c)
    out = []
    for c in picked:
        data = _bytes_at(proj, eeprom_set, m, c)
        if data is not None:
            out.append((_label(c), data, c.id))
    return out


def project_versions(ws) -> Versions:
    """The versions of the EEPROM ``ws`` shows: its own set when the tab is an
    EEPROM, else the EEPROM set a flash is linked to."""
    ref = getattr(ws, "project_ref", None)
    if ref is None:
        return []
    from . import platforms as _pf
    from .project import companions as _co
    proj = ref.doc.project
    try:
        if _pf.is_eeprom(ref.set.platform):
            chosen = (getattr(ws, "cmp_version", None) or {}).get("id")
            return _set_versions(proj, ref.set, ref.branch.head,
                                 keep=[chosen] if chosen else ())
        comp = _co.links(proj, ref.sid).get("eeprom")
        if comp is None:
            return []
        return _set_versions(proj, comp, _branch_head(comp))
    except Exception:
        return []


def chosen_id(ws) -> Optional[str]:
    """The version id the EEPROM tab ``ws`` compares with (chosen in the
    project panel or the File menu, or the original it starts on), or None
    (a flash tab's comparison is its flash's, not the EEPROM's)."""
    ref = getattr(ws, "project_ref", None)
    if ref is None or not getattr(ws, "cmp_version", None):
        return None
    from . import platforms as _pf
    try:
        if not _pf.is_eeprom(ref.set.platform):
            return None
    except Exception:
        return None
    return ws.cmp_version.get("id")


def versions_for(ws, size: int = 0) -> Versions:
    """What the editor of tab ``ws`` offers to compare with, the original
    first. Only images of ``size`` bytes (when given) are offered: the
    comparison is field by field and byte by byte."""
    out = list(project_versions(ws))
    if not out:
        # a backup's EEPROM as it was read, or a container's as it was loaded
        orig = getattr(ws, "_eeprom_orig", None)
        if orig is None and getattr(ws, "primary", None) is not None:
            try:
                p = ws.primary
                if p.has_eeprom():
                    orig = dict(p._container_regions()).get(p.EEPROM_REGION)
            except Exception:
                orig = None
        if orig is not None:
            out.append(("As loaded", bytes(orig), None))
    cmp_ = getattr(ws, "comparison", None)
    if cmp_ is not None and getattr(ws, "primary", None) is not None:
        try:
            from . import platforms as _pf
            if _pf.is_eeprom(ws.primary.platform) \
                    and not getattr(cmp_, "version_of", None):
                out.append(("Tab comparison: %s" % cmp_.binfile.name,
                            bytes(cmp_.binfile.data), None))
        except Exception:
            pass
    return [v for v in out if not size or len(v[1]) == size]
