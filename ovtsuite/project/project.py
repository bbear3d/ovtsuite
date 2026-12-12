# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The in-memory ``.ovt`` project and every operation on it.

See docs/OVT_CONTAINER.md. A :class:`Project` holds the structural records
(:mod:`.model`) plus a path -> bytes blob store mirroring the archive. All
history is append-only: checkpoints are never modified, and the as-read root
of a set can never be deleted.
"""

from __future__ import annotations

import copy
import os
import posixpath
import threading
from collections import deque
from typing import Dict, Iterable, List, Optional, Tuple

from . import archive as _ar
from . import delta as _d
from . import disksync as _ds
from .model import (Attachment, BinarySet, Branch, Checkpoint, INFO_FIELDS,
                    INFO_LABELS, Member, Original, PLATFORM_SET_KIND, ROLE_BASE,
                    ROLE_NAMES, new_id, now)

Images = Dict[str, bytes]

FORMAT_VERSION = 1


class HistoryError(ValueError):
    """A history state cannot be reconstructed (damaged/missing data)."""


def _safe_name(filename: str) -> str:
    """A filename safe as the last component of an archive path."""
    base = os.path.basename(filename.replace("\\", "/")) or "file"
    return "".join(c if c not in '<>:"|?*\x00' else "_" for c in base)


def _app_string() -> str:
    try:
        from .. import branding
        return "%s %s" % (branding.APP_NAME, branding.__version__)
    except Exception:                                    # pragma: no cover
        return ""


class Project:
    """An ``.ovt`` project in memory."""

    def __init__(self, name: str = ""):
        self.name = name
        #: stable identity of the project across saves, copies and renames
        #: (the app keys per-user state -- which tabs were open -- on it)
        self.uid = new_id()
        self.created = now()
        self.modified = self.created
        self.app = _app_string()
        self.settings: Dict[str, object] = {}
        #: what the project is about -- make, model, chassis, VIN ...
        #: (:data:`.model.INFO_FIELDS`); strings, empty ones left out
        self.info: Dict[str, str] = {}
        self.sets: List[BinarySet] = []
        self.logs: List[Attachment] = []
        self.attachments: List[Attachment] = []
        #: patches kept with the project (``.patch`` JSON, ovtsuite.patch)
        self.patches: List[Attachment] = []
        self.extra: Dict[str, object] = {}
        self.path: Optional[str] = None
        self.report = _ar.LoadReport()
        self._blobs: Dict[str, bytes] = {}
        #: each blob as last stored in the zip: a save copies the unchanged
        #: ones instead of hashing and compressing them again
        self._zcache: _ar.PackCache = {}
        self._damaged: set = set()
        #: logs, patches and attachments taken out with :meth:`take_attachments`,
        #: newest batch last, so the removal can be undone. In memory only: a
        #: saved project does not carry them (see :meth:`restore_removed`).
        self._removed: List[List[Tuple[str, Attachment, bytes, int]]] = []
        self._states: Dict[Tuple[str, str], Images] = {}
        self._dirty = False
        #: the file as it was when loaded / last saved (:mod:`.disksync`)
        self._disk: Optional[_ds.DiskState] = None
        #: held while the file is written (a save, or :mod:`.cachewrite`
        #: writing definition caches on another thread)
        self._io_lock = threading.RLock()
        #: bumped on every structural change (crash recovery uses it to
        #: decide when the project itself needs re-snapshotting)
        self.revision = 0

    # ================================================================ paths
    @staticmethod
    def _img_path(sid, cid, mid):
        return "sets/%s/images/%s/%s.bin" % (sid, cid, mid)

    @staticmethod
    def _delta_path(sid, cid):
        return "sets/%s/deltas/%s.ovd" % (sid, cid)

    @staticmethod
    def _orig_path(sid, oid, filename):
        return "sets/%s/originals/%s/%s" % (sid, oid, _safe_name(filename))

    @staticmethod
    def _cache_path(sid, bid):
        return "sets/%s/cache/%s.defn" % (sid, bid)

    @property
    def modified_since_save(self) -> bool:
        return self._dirty

    def _touch(self):
        self._dirty = True
        self.revision += 1
        self.modified = now()

    # ================================================================= sets
    def set(self, sid_or_name: str) -> BinarySet:
        for s in self.sets:
            if s.id == sid_or_name:
                return s
        for s in self.sets:
            if s.name.lower() == (sid_or_name or "").lower():
                return s
        raise KeyError("no binary set %r" % sid_or_name)

    def add_set(self, name: str, platform: str = "unknown",
                kind: Optional[str] = None,
                identity: Optional[dict] = None) -> BinarySet:
        name = self._unique_set_name(name or "Binary")
        s = BinarySet(id=new_id(), name=name, platform=platform or "unknown",
                      kind=kind or PLATFORM_SET_KIND.get(platform, "other"),
                      identity=dict(identity or {}))
        self.sets.append(s)
        self._touch()
        return s

    def _unique_set_name(self, name):
        taken = {s.name.lower() for s in self.sets}
        if name.lower() not in taken:
            return name
        i = 2
        while ("%s %d" % (name, i)).lower() in taken:
            i += 1
        return "%s %d" % (name, i)

    def rename_set(self, sid: str, name: str) -> None:
        s = self.set(sid)
        if name and name != s.name:
            s.name = self._unique_set_name(name)
            self._touch()

    def remove_set(self, sid: str) -> None:
        s = self.set(sid)
        self.sets.remove(s)
        prefix = "sets/%s/" % s.id
        for p in [p for p in self._blobs if p.startswith(prefix)]:
            del self._blobs[p]
        for lst in (self.logs, self.attachments, self.patches):
            for a in lst:
                if a.set == s.id:
                    a.set = None
        self._states = {k: v for k, v in self._states.items() if k[0] != s.id}
        self._touch()

    def add_member(self, sid: str, member: Member) -> Member:
        s = self.set(sid)
        if s.member(member.id) is not None:
            raise ValueError("set %s already has a member %r" % (s.name, member.id))
        if not member.name:
            member.name = ROLE_NAMES.get(member.role, member.id)
        if not member.base and member.role in ROLE_BASE:
            member.base = ROLE_BASE[member.role]
        s.members.append(member)
        self._touch()
        return member

    def update_member(self, sid: str, mid: str, **fields) -> Member:
        """Change a member's structural description (name, base, endian,
        word, platform, module, meta)."""
        m = self.set(sid).member(mid)
        if m is None:
            raise KeyError(mid)
        for k, v in fields.items():
            if k in ("id",) or not hasattr(m, k):
                raise AttributeError(k)
            setattr(m, k, v)
        self._touch()
        return m

    def adopt_platform(self, sid: str, platform: str) -> BinarySet:
        """A set stored as ``unknown`` (imported by an app that had no
        detector for it) that the base app now identifies as ``platform``:
        describe it as an import would today -- the set's platform and kind,
        its unidentified members', and a ``raw`` main image becomes ``flash``
        (``eeprom`` when the platform is an ECU EEPROM's).

        It is a correction, not an edit, so the project is NOT marked
        modified: it is written with the next save, and until then every
        open simply identifies the set again."""
        from .importers import _endian, _module_ref
        from .model import PLATFORM_SET_KIND
        s = self.set(sid)
        old = s.platform
        s.platform = platform
        if s.kind == PLATFORM_SET_KIND.get(old, "other"):
            s.kind = PLATFORM_SET_KIND.get(platform, s.kind)
        for m in s.members:
            if m.platform in ("", "unknown", old):
                m.platform = platform
                m.module = _module_ref(platform)
                m.endian = _endian(platform)
        raw = next((m for m in s.members if m.role == "raw"), None)
        if raw is not None and not any(m.role == "flash" for m in s.members):
            from ..platforms import is_eeprom
            raw.role = "eeprom" if is_eeprom(platform) else "flash"
        return s

    # ============================================================== history
    def _check_images(self, s: BinarySet, images: Images):
        for mid in images:
            if s.member(mid) is None:
                raise KeyError("set %s has no member %r (add it first)"
                               % (s.name, mid))

    def _store_images(self, s: BinarySet, cid: str, images: Images):
        for mid, data in images.items():
            self._blobs[self._img_path(s.id, cid, mid)] = bytes(data)

    def add_root(self, sid: str, images: Images, *, kind: str = "import",
                 label: str = "", source: Optional[dict] = None,
                 branch: str = "Stock") -> Tuple[Checkpoint, Branch]:
        """A new independent root (full image stored) and a branch on it.

        The first root of a set is normally the as-read original. A later
        root is e.g. a stock file imported next to a read of a tuned car."""
        s = self.set(sid)
        self._check_images(s, images)
        c = Checkpoint(id=new_id(), parent=None, kind=kind, ts=now(),
                       label=label or ("Read" if kind == "read" else "Imported"),
                       source=dict(source or {}),
                       sizes={m: len(b) for m, b in images.items()})
        s.checkpoints.append(c)
        self._store_images(s, c.id, images)
        self._states[(s.id, c.id)] = {k: bytes(v) for k, v in images.items()}
        b = self._new_branch(s, branch, c.id)
        if s.active_branch is None:
            s.active_branch = b.id
        self._touch()
        return c, b

    def _original_of(self, s: BinarySet, root: Optional[str] = None):
        old = s.checkpoint(root) if root else (
            s.root_of(s.active.head) if s.active is not None else
            (s.roots()[0] if s.roots() else None))
        return old if old is not None and old.parent is None else None

    def original_problem(self, sid: str, images: Images,
                         root: Optional[str] = None,
                         embed: Optional[Dict[str, int]] = None) -> str:
        """Why ``images`` cannot be the set's new original (:meth:`
        rebase_original`), or "" when they can: the same members and sizes
        as the current original, and not the same bytes -- or, for a member
        in ``embed`` (``{member: offset}``), an image the current original
        fits into at that offset."""
        embed = embed or {}
        s = self.set(sid)
        old = self._original_of(s, root)
        if old is None:
            return "%s has no original to replace." % s.name
        if set(images) != set(old.sizes):
            return ("The file holds %s; the original of %s holds %s."
                    % (", ".join(sorted(images)) or "nothing", s.name,
                       ", ".join(sorted(old.sizes))))
        for mid, data in images.items():
            if mid in embed:
                at = int(embed[mid])
                if at < 0 or at + old.sizes[mid] > len(data):
                    return ("The original of %s (%d bytes) does not fit in "
                            "the file's %d at 0x%X."
                            % (s.name, old.sizes[mid], len(data), at))
                continue
            if len(data) != old.sizes[mid]:
                m = s.member(mid)
                return ("The file's %s is %d bytes; the original's is %d. A "
                        "file of another size is usually another software, "
                        "not another copy of this one."
                        % (m.label if m else mid, len(data), old.sizes[mid]))
        cur = self.state(s.id, old.id)
        if not embed and all(bytes(images[m]) == cur[m] for m in images):
            return "The file is the same as the original already."
        return ""

    def _widen_versions(self, s: BinarySet, old: Checkpoint,
                        new_images: Images, embed: Dict[str, int]) -> None:
        """The old original and every version after it, in the sizes
        ``new_images`` has: the deltas' offsets move by ``embed``, the sizes
        change. All checked before anything is changed."""
        ids, stack = [], [old.id]
        while stack:
            cid = stack.pop()
            ids.append(cid)
            stack += [c.id for c in s.children(cid)]
        moved = {}
        for cid in ids:
            if cid == old.id:
                continue
            recs = self._delta_of(s, cid)
            if recs is None:
                raise ValueError("The history of %s is damaged; its versions "
                                 "cannot be moved." % s.name)
            for r in recs:
                if r.member in embed and r.op != _d.OP_PATCH:
                    raise ValueError(
                        "\"%s\" changes the size of %s, so the history "
                        "cannot move into a larger image."
                        % (s.checkpoint(cid).label or cid, r.member))
            moved[cid] = recs
        for cid, recs in moved.items():
            for r in recs:
                if r.member in embed:
                    r.offset += embed[r.member]
            self._blobs[self._delta_path(s.id, cid)] = _d.encode(recs)
        for cid in ids:
            c = s.checkpoint(cid)
            for mid in embed:
                if mid in c.sizes:
                    c.sizes[mid] = len(new_images[mid])
            self._states.pop((s.id, cid), None)
        branches = {b.id for b in s.branches if b.head in set(ids)}
        for bid in branches:                    # located on the old image
            self._blobs.pop(self._cache_path(s.id, bid), None)
        for mid, at in embed.items():
            m = s.member(mid)
            base = ((m.definition or {}).get("place") or {}).get("base") \
                if m is not None else None
            if base is not None:
                m.definition["place"]["base"] = base - at

    def rebase_original(self, sid: str, images: Images, *, label: str = "",
                        source: Optional[dict] = None, kind: str = "import",
                        root: Optional[str] = None,
                        branch: str = "",
                        embed: Optional[Dict[str, int]] = None) -> Checkpoint:
        """Make ``images`` the set's original: a new root with the full
        images, and the current original (``root``, default the root of the
        active branch) becomes a version based on it -- its parent is the new
        root, held as the delta between the two. Every version after it, every
        branch head, comparison and flash record stays as it is: only what
        the history starts from changes, so "compare with the original" is
        now the new file.

        Same members and sizes as the current original are required (a file
        of another size is another software, not another copy of this one);
        ``ValueError`` otherwise, or when the file is the original already.
        ``branch`` names a branch to put on the new original (none by
        default).

        ``embed`` -- ``{member: offset}`` -- lets a member of the new original
        be larger than the old one's: the old original (and every version
        after it) then sits at that offset in the new image, the rest of each
        version being the new original's (an EDC16 calibration-only original
        replaced by the 2 MB image it is a window of). Every version's size
        and delta moves with it; a version that changed the member's size
        cannot move (ValueError). Returns the new root."""
        s = self.set(sid)
        old = self._original_of(s, root)
        embed = {m: int(at) for m, at in (embed or {}).items()}
        why = self.original_problem(sid, images, root, embed)
        if why:
            raise ValueError(why)
        new_images = {k: bytes(v) for k, v in images.items()}
        old_images = self.state(s.id, old.id)
        if embed:
            widened = dict(old_images)
            for mid, at in embed.items():
                base = bytearray(new_images[mid])
                base[at:at + len(old_images[mid])] = old_images[mid]
                widened[mid] = bytes(base)
            self._widen_versions(s, old, new_images, embed)
            old_images = widened
        recs = _d.diff(new_images, old_images)
        c = Checkpoint(id=new_id(), parent=None, kind=kind, ts=now(),
                       label=label or "Imported original",
                       source=dict(source or {}),
                       sizes={m: len(b) for m, b in new_images.items()})
        s.checkpoints.append(c)
        self._store_images(s, c.id, new_images)
        self._states[(s.id, c.id)] = dict(new_images)
        # the old original: a version on top of the new one, held as a delta
        self._blobs[self._delta_path(s.id, old.id)] = _d.encode(recs)
        for mid in old.sizes:
            p = self._img_path(s.id, old.id, mid)
            self._blobs.pop(p, None)
            self._damaged.discard(p)
        old.parent = c.id
        old.n_bytes = _d.changed_bytes(recs)
        if not old.label.startswith("Previous original"):
            old.label = "Previous original: %s" % (old.label or old.kind)
        self._states[(s.id, old.id)] = dict(old_images)
        if branch:
            self._new_branch(s, branch, c.id)
        self._touch()
        return c

    def _new_branch(self, s: BinarySet, name: str, head: str) -> Branch:
        name = name or "Branch"
        taken = {b.name.lower() for b in s.branches}
        base, i = name, 2
        while name.lower() in taken:
            name = "%s %d" % (base, i)
            i += 1
        b = Branch(id=new_id(), name=name, head=head, created=now())
        s.branches.append(b)
        return b

    def head(self, sid: str, branch: Optional[str] = None) -> Checkpoint:
        s = self.set(sid)
        return s.checkpoint(self._branch(s, branch).head)

    def _branch(self, s: BinarySet, branch: Optional[str]) -> Branch:
        b = s.branch(branch) if branch else s.active
        if b is None:
            raise KeyError("set %s has no branch %r" % (s.name, branch))
        return b

    def _write_checkpoint(self, s: BinarySet, b: Branch, new: Images, *,
                          label: str, kind: str, source: Optional[dict],
                          log=None) -> Optional[Checkpoint]:
        """Make ``new`` (the complete member set) the head of ``b``."""
        parent = self.state(s.id, b.head)
        recs = _d.diff(parent, new)
        if not recs:
            return None
        c = Checkpoint(id=new_id(), parent=b.head, kind=kind, ts=now(),
                       label=label or kind, source=dict(source or {}),
                       sizes={m: len(v) for m, v in new.items()},
                       n_bytes=_d.changed_bytes(recs), log=list(log or []))
        self._blobs[self._delta_path(s.id, c.id)] = _d.encode(recs)
        s.checkpoints.append(c)
        b.head = c.id
        self._states[(s.id, c.id)] = dict(new)
        self._touch()
        return c

    def commit(self, sid: str, branch: Optional[str], images: Images, *,
               label: str = "", kind: str = "save",
               source: Optional[dict] = None, log=None) -> Optional[Checkpoint]:
        """Record ``images`` as the new head of ``branch`` (default: the
        active branch). Members left out of ``images`` keep their current
        content. Returns None when nothing changed."""
        s = self.set(sid)
        b = self._branch(s, branch)
        self._check_images(s, images)
        new = self.state(s.id, b.head)
        new.update({k: bytes(v) for k, v in images.items()})
        return self._write_checkpoint(s, b, new, label=label, kind=kind,
                                      source=source, log=log)

    def insert_version(self, sid: str, after: str, images: Images, *,
                       branch: Optional[str] = None, label: str = "",
                       kind: str = "import",
                       source: Optional[dict] = None) -> Checkpoint:
        """Put ``images`` into the history as a new version straight after
        checkpoint ``after``, on the line of ``branch`` (default: the active
        branch) -- anywhere, not only at the end.

        The version that followed ``after`` on that line (if any) is now
        based on the new one: its delta is re-derived from the new version,
        so its bytes -- and every version after it, every branch head,
        comparison and flash record -- stay exactly as they were. A branch
        whose head is ``after`` (the one named) moves to the new version, as
        a save would. Members left out of ``images`` keep ``after``'s
        content. Another branch that forks from ``after`` is not touched.
        ValueError when the file is the same as ``after`` already."""
        s = self.set(sid)
        if s.checkpoint(after) is None:
            raise KeyError("no checkpoint %r in set %s" % (after, s.name))
        self._check_images(s, images)
        b = self._branch(s, branch)
        base = self.state(s.id, after)
        new = dict(base)
        new.update({k: bytes(v) for k, v in images.items()})
        recs = _d.diff(base, new)
        if not recs:
            raise ValueError("The file is the same as \"%s\" already."
                             % (s.checkpoint(after).label or after))
        line = {c.id for c in s.lineage(b.head)}
        kids = [c for c in s.children(after) if c.id in line]
        # rebuild what follows before changing anything: a history that
        # cannot be rebuilt refuses here (HistoryError), untouched
        kid_states = {k.id: self.state(s.id, k.id) for k in kids}
        c = Checkpoint(id=new_id(), parent=after, kind=kind, ts=now(),
                       label=label or "Imported", source=dict(source or {}),
                       sizes={m: len(v) for m, v in new.items()},
                       n_bytes=_d.changed_bytes(recs))
        self._blobs[self._delta_path(s.id, c.id)] = _d.encode(recs)
        s.checkpoints.append(c)
        self._states[(s.id, c.id)] = new
        for k in kids:
            krecs = _d.diff(new, kid_states[k.id])
            self._blobs[self._delta_path(s.id, k.id)] = _d.encode(krecs)
            k.parent = c.id
            k.n_bytes = _d.changed_bytes(krecs)
            self._states[(s.id, k.id)] = kid_states[k.id]
        if b.head == after:
            b.head = c.id
        self._touch()
        return c

    def remove_member_from_branch(self, sid: str, branch: Optional[str],
                                  mid: str, label: str = "") -> Optional[Checkpoint]:
        """A checkpoint in which member ``mid`` no longer exists."""
        s = self.set(sid)
        b = self._branch(s, branch)
        new = {k: v for k, v in self.state(s.id, b.head).items() if k != mid}
        return self._write_checkpoint(s, b, new, kind="save", source=None,
                                      label=label or "removed %s" % mid)

    def revert(self, sid: str, branch: Optional[str], to: str,
               label: str = "") -> Optional[Checkpoint]:
        """A new checkpoint on ``branch`` whose content equals checkpoint
        ``to`` exactly (history stays append-only)."""
        s = self.set(sid)
        b = self._branch(s, branch)
        return self._write_checkpoint(
            s, b, self.state(s.id, to), kind="revert", source={"to": to},
            label=label or "revert to %s" % self._ck_label(s, to))

    def merge_checkpoints(self, sid: str, cids, label: str = "") -> Checkpoint:
        """Merge adjacent saved versions into one: ``cids`` must be a run of
        consecutive checkpoints on one line of history (none of them a root
        -- the original stays as it is). The newest keeps its id (branch
        heads, comparisons and flash records that name it stay valid) and
        now holds the net change from the oldest one's parent; the others
        go. Refused (ValueError) when a checkpoint inside the run is a
        branch head, has another branch forking from it, is what an original
        file refers to, or is the version last written to the ECU (the car
        has it): removing it would lose a version something else points at.
        An EARLIER flash (the history kept in ``set.extra["flash_log"]``) does
        not stop a merge: its record keeps its time and sha1 and loses its
        version (``checkpoint`` None, ``merged_into`` the newest), as a flash of
        unsaved edits has none -- every save of a bring-up is flashed, and a
        history that can never be tidied is no use. A hardware record on a version
        merged away moves to the newest (:meth:`_hardware_after_merge`);
        refused only when that would change what a version is set up for."""
        s = self.set(sid)
        picked = []
        for cid in cids:
            c = s.checkpoint(cid)
            if c is None:
                raise KeyError(cid)
            if c not in picked:
                picked.append(c)
        if len(picked) < 2:
            raise ValueError("Pick at least two versions to merge.")
        if any(c.parent is None for c in picked):
            raise ValueError("The original (the first version) cannot be "
                             "merged with later ones.")
        ids = {c.id for c in picked}
        # the newest: the one no other picked version descends from
        newest = next((c for c in picked
                       if not any(o.parent == c.id and o.id in ids
                                  for o in picked)), None)
        chain = []
        for c in s.lineage(newest.id):
            if c.id not in ids:
                break
            chain.append(c)
        if len(chain) != len(picked):
            raise ValueError("Only versions that follow each other on one "
                             "branch can be merged.")
        chain.reverse()                          # oldest first
        inner = chain[:-1]
        heads = {b.head: b.name for b in s.branches}
        refs = {o.checkpoint for o in s.originals}
        last = s.extra.get("flashed")
        last = last if isinstance(last, dict) else None
        earlier = [r for r in (s.extra.get("flash_log") or []) if isinstance(r, dict)]
        hw = self._hardware_after_merge(s, chain)
        for c in inner:
            if c.id in heads:
                raise ValueError("\"%s\" is the latest version of branch %s; "
                                 "it cannot be merged into a later one."
                                 % (c.label or c.kind, heads[c.id]))
            kids = s.children(c.id)
            if len(kids) != 1:
                raise ValueError("Another branch starts at \"%s\"; it cannot "
                                 "be merged away." % (c.label or c.kind))
            if c.id in refs:
                raise ValueError("\"%s\" is the version an original file "
                                 "refers to; it cannot be merged away."
                                 % (c.label or c.kind))
            if last is not None and last.get("checkpoint") == c.id:
                raise ValueError(
                    "\"%s\" is the version last written to the ECU (flashed "
                    "%s), so it cannot be merged into a later one. Merge up to "
                    "it instead -- it can be the newest of the run -- or flash "
                    "the newer version first." % (
                        c.label or c.kind,
                        (last.get("ts") or "").replace("T", " ")[:16]))
        if hw is None:
            raise ValueError("Hardware records of the same kind are set up on "
                             "more than one of these versions; merged, which "
                             "one the merged version is set up for could "
                             "change, so they are not merged.")
        base = self.state(s.id, chain[0].parent)
        top = self.state(s.id, newest.id)
        recs = _d.diff(base, top)
        self._blobs[self._delta_path(s.id, newest.id)] = _d.encode(recs)
        log = []
        for c in chain:
            log.extend(c.log)
        # every version that went into this one, those merged earlier into
        # any of the run included
        merged_from = []
        for c in chain:
            for x in (list(c.extra.get("merged_from") or [])
                      + ([c.id] if c is not newest else [])):
                if x not in merged_from:
                    merged_from.append(x)
        newest.parent = chain[0].parent
        newest.n_bytes = _d.changed_bytes(recs)
        newest.log = log
        newest.kind = "merge"
        newest.extra["merged_from"] = merged_from
        # the earliest time any of them was saved
        newest.extra["ts_from"] = min(
            (c.extra.get("ts_from") or c.ts) for c in chain
            if (c.extra.get("ts_from") or c.ts))
        if label:
            newest.label = label
            newest.extra.pop("auto_label", None)    # the merge's own name
        gone = {c.id for c in inner}
        for r in earlier:                    # an earlier flash loses its version
            if r.get("checkpoint") in gone:
                r["merged_into"] = newest.id
                r["checkpoint"] = None
            elif r.get("merged_into") in gone:      # merged away earlier too
                r["merged_into"] = newest.id
        for c in inner:
            s.checkpoints.remove(c)
            self._blobs.pop(self._delta_path(s.id, c.id), None)
            self._states.pop((s.id, c.id), None)
        if hw is not False:
            s.extra["hardware"] = hw
        self._states[(s.id, newest.id)] = top
        self._touch()
        return newest

    @staticmethod
    def _hardware_after_merge(s: BinarySet, chain):
        """The set's hardware records once ``chain`` (oldest first) is merged
        into its newest: a record on a version merged away moves to the
        newest, not pending. That keeps its meaning exactly -- "C and later"
        and "after C" both become "the newest and later", the only versions
        left that descend from C (merged versions have one child each and
        are no branch head). False: no record to move. None: moving them
        would change which record the newest (or a version after it) is set
        up for -- two of one kind in the run, now on one version, where the
        tie is decided by when they were recorded instead of by order."""
        import dataclasses
        from types import SimpleNamespace
        from . import hardware as _hw
        raw = s.extra.get(_hw.KEY)
        gone = {c.id for c in chain[:-1]}
        if not isinstance(raw, list) or not any(
                isinstance(d, dict) and d.get("checkpoint") in gone for d in raw):
            return False
        newest = chain[-1]
        out = [dict(d, checkpoint=newest.id, pending=False)
               if isinstance(d, dict) and d.get("checkpoint") in gone else d
               for d in raw]
        after = copy.copy(s)
        after.extra = dict(s.extra, **{_hw.KEY: out})
        after.checkpoints = [dataclasses.replace(c, parent=chain[0].parent)
                             if c.id == newest.id else c
                             for c in s.checkpoints if c.id not in gone]
        was = SimpleNamespace(set=lambda _sid: s)
        will = SimpleNamespace(set=lambda _sid: after)

        def picks(p, unsaved):
            return {r.kind: r.id for r in _hw.for_checkpoint(
                p, s.id, newest.id, unsaved=unsaved)}
        # the newest itself, and (unsaved: a record pending on it counts)
        # every version after it
        if any(picks(was, u) != picks(will, u) for u in (False, True)):
            return None
        return out

    def set_checkpoint_label(self, sid: str, cid: str, label: str) -> None:
        """Name a checkpoint (its content never changes; its name may). ""
        gives it back its automatic label -- the one it was made with
        (kept in ``extra["auto_label"]`` while it has a name of the user's)."""
        c = self.set(sid).checkpoint(cid)
        if c is None:
            raise KeyError(cid)
        label = (label or "").strip()
        auto = c.extra.get("auto_label", c.label)
        if not label or label == auto:
            changed = "auto_label" in c.extra or c.label != auto
            c.extra.pop("auto_label", None)
            label = auto
        else:
            changed = label != c.label
            c.extra.setdefault("auto_label", c.label)
        if changed:
            c.label = label
            self._touch()

    @staticmethod
    def checkpoint_renamed(c) -> bool:
        """True when checkpoint ``c`` carries a name the user gave it."""
        return "auto_label" in (c.extra or {})

    def delta_records(self, sid: str, cid: str):
        """The decoded delta of checkpoint ``cid`` (None for a root, or one
        whose delta is damaged)."""
        s = self.set(sid)
        if s.checkpoint(cid) is None or s.checkpoint(cid).parent is None:
            return None
        return self._delta_of(s, cid)

    @staticmethod
    def _ck_label(s, cid):
        c = s.checkpoint(cid)
        return "%s (%s)" % (c.label, c.ts) if c else cid

    def fork(self, sid: str, name: str, at: Optional[str] = None) -> Branch:
        """A new branch whose head is checkpoint ``at`` (default: the active
        branch's head). No checkpoint is created."""
        s = self.set(sid)
        if at is None:
            at = s.active.head
        if s.checkpoint(at) is None:
            raise KeyError("no checkpoint %r" % at)
        self.state(s.id, at)               # refuse a state that can't be rebuilt
        # the definition cache of the branch it comes from goes with it, so
        # the new branch opens without matching (its own save replaces it)
        src = next((o for o in s.branches if o.head == at
                    and o.id == s.active_branch), None) or next(
            (o for o in s.branches if o.head == at), s.active)
        defn = self.best_cache(s.id, src.id) if src is not None else None
        b = self._new_branch(s, name, at)
        if defn is not None:
            self.set_cache(s.id, b.id, defn)
        self._touch()
        return b

    def rename_branch(self, sid: str, branch: str, name: str) -> None:
        s = self.set(sid)
        b = s.branch(branch)
        if b is None:
            raise KeyError(branch)
        if name and name.lower() != b.name.lower():
            if any(o.name.lower() == name.lower() for o in s.branches):
                raise ValueError("there is already a branch called %r" % name)
            b.name = name
            self._touch()

    def delete_branch(self, sid: str, branch: str) -> None:
        """Remove a branch pointer. Its checkpoints stay in the history (and
        every root, including the as-read original, stays forever)."""
        s = self.set(sid)
        b = s.branch(branch)
        if b is None:
            raise KeyError(branch)
        if len(s.branches) == 1:
            raise ValueError("a set needs at least one branch")
        s.branches.remove(b)
        self._blobs.pop(self._cache_path(s.id, b.id), None)
        if s.active_branch == b.id:
            s.active_branch = s.branches[0].id
        self._touch()

    def set_active(self, sid: str, branch: str) -> Branch:
        s = self.set(sid)
        b = s.branch(branch)
        if b is None:
            raise KeyError(branch)
        if s.active_branch != b.id:
            s.active_branch = b.id
            self._touch()
        return b

    def _image_points(self, s: BinarySet) -> set:
        """Where full images are kept: the roots only (spec 2.2)."""
        return {c.id for c in s.roots()}

    # ------------------------------------------------------- reconstruction
    def _image_at(self, s: BinarySet, c: Checkpoint) -> Optional[Images]:
        out = {}
        for mid in c.sizes:
            p = self._img_path(s.id, c.id, mid)
            data = self._blobs.get(p)
            if data is None or p in self._damaged or len(data) != c.sizes[mid]:
                return None
            out[mid] = data
        return out

    def _delta_of(self, s: BinarySet, cid: str):
        p = self._delta_path(s.id, cid)
        data = self._blobs.get(p)
        if data is None or p in self._damaged:
            return None
        try:
            return _d.decode(data)
        except _d.DeltaError:
            return None

    def state(self, sid: str, cid: str) -> Images:
        """Every member's bytes at checkpoint ``cid`` (spec 4.2)."""
        s = self.set(sid)
        key = (s.id, cid)
        if key in self._states:
            return dict(self._states[key])
        if s.checkpoint(cid) is None:
            raise KeyError("no checkpoint %r in set %s" % (cid, s.name))
        bad_edges: set = set()
        while True:
            path = self._find_path(s, cid, bad_edges)
            if path is None:
                raise HistoryError(
                    "the state '%s' of %s can't be rebuilt -- the data it needs"
                    " is damaged or missing" % (self._ck_label(s, cid), s.name))
            src, steps = path
            images = self._states.get((s.id, src)) or \
                self._image_at(s, s.checkpoint(src))
            try:
                for frm, to in steps:
                    tc = s.checkpoint(to)
                    if tc.parent == frm:                 # parent -> child
                        images = _d.apply_forward(images, self._delta_of(s, to))
                    else:                                # child -> parent
                        images = _d.apply_backward(images, self._delta_of(s, frm))
                    self._states.setdefault((s.id, to), dict(images))
                return dict(images)
            except _d.DeltaError:
                # the path crossed a delta that does not fit: try another
                bad_edges.add(frozenset((frm, to)))

    def _find_path(self, s: BinarySet, target: str, bad_edges: set):
        """Nearest checkpoint (by edges) with an intact full image, and the
        steps from it to ``target``; None when none is reachable."""
        def usable(a, b):
            if frozenset((a, b)) in bad_edges:
                return False
            child = b if s.checkpoint(b).parent == a else a
            return self._delta_of(s, child) is not None

        prev = {target: None}
        q = deque([target])
        while q:
            cur = q.popleft()
            c = s.checkpoint(cur)
            if (s.id, cur) in self._states or self._image_at(s, c) is not None:
                steps = []
                n = cur
                while prev[n] is not None:
                    steps.append((n, prev[n]))
                    n = prev[n]
                return cur, steps
            nbrs = [x.id for x in s.children(cur)]
            if c.parent:
                nbrs.append(c.parent)
            for nb in nbrs:
                if nb not in prev and usable(cur, nb):
                    prev[nb] = cur
                    q.append(nb)
        return None

    def head_state(self, sid: str, branch: Optional[str] = None) -> Images:
        return self.state(sid, self.head(sid, branch).id)

    def member_bytes(self, sid: str, mid: str, *, branch: Optional[str] = None,
                     checkpoint: Optional[str] = None) -> Optional[bytes]:
        cid = checkpoint or self.head(sid, branch).id
        return self.state(sid, cid).get(mid)

    def unreadable_checkpoints(self, sid: str) -> List[str]:
        """Checkpoints whose state can't be rebuilt from intact data."""
        s = self.set(sid)
        bad = []
        for c in s.checkpoints:
            try:
                self.state(s.id, c.id)
            except HistoryError:
                bad.append(c.id)
        return bad

    # ============================================================ originals
    def add_original(self, sid: str, filename: str, fmt: str, data: bytes, *,
                     checkpoint: Optional[str] = None,
                     members: Iterable[str] = ()) -> Original:
        s = self.set(sid)
        o = Original(id=new_id(), filename=_safe_name(filename), format=fmt,
                     checkpoint=checkpoint, members=list(members))
        s.originals.append(o)
        self._blobs[self._orig_path(s.id, o.id, o.filename)] = bytes(data)
        self._touch()
        return o

    def original_bytes(self, sid: str, oid: str) -> bytes:
        s = self.set(sid)
        o = s.original(oid)
        if o is None:
            raise KeyError(oid)
        return self._blobs[self._orig_path(s.id, o.id, o.filename)]

    # ========================================================== definitions
    def add_definition(self, sid: str, mid: str, filename: str, data: bytes,
                       type_: Optional[str] = None,
                       instead_of_module: bool = False) -> Member:
        """Package a third-party definition (XDF / A2L / KP / OLS / DAM) with
        a member. A raw member with a definition opens in the main view; a
        member a module defines keeps the module's definition unless
        ``instead_of_module`` (``definition["use"] == "instead"``)."""
        s = self.set(sid)
        m = s.member(mid)
        if m is None:
            raise KeyError(mid)
        name = _safe_name(filename)
        path = "sets/%s/defs/%s/%s" % (s.id, m.id, name)
        if m.definition and m.definition.get("path") != path:
            self._blobs.pop(m.definition.get("path"), None)
        if m.definition and m.definition.get("reference"):
            # another definition: the image the old one was made for goes too
            self._blobs.pop(m.definition["reference"], None)
        self._blobs[path] = bytes(data)
        m.definition = {"path": path,
                        "type": (type_ or posixpath.splitext(name)[1][1:]).lower()}
        if instead_of_module:
            m.definition["use"] = "instead"
        self._touch()
        return m

    def definition_bytes(self, sid: str, mid: str) -> Optional[bytes]:
        m = self.set(sid).member(mid)
        if m is None or not m.definition:
            return None
        return self._blobs.get(m.definition.get("path", ""))

    def remove_definition(self, sid: str, mid: str) -> None:
        m = self.set(sid).member(mid)
        if m is not None and m.definition:
            self._blobs.pop(m.definition.get("path", ""), None)
            if m.definition.get("reference"):
                self._blobs.pop(m.definition["reference"], None)
            m.definition = None
            self._touch()

    def set_definition_options(self, sid: str, mid: str, options: Optional[dict]) -> None:
        """How the member's definition is placed on its image
        (``definition["place"]``, see :func:`ovtsuite.xdf_session.
        placed_definition`): ``base``, ``relocate``, ``unverified``."""
        m = self.set(sid).member(mid)
        if m is None or not m.definition:
            raise KeyError(mid)
        opts = {k: v for k, v in (options or {}).items() if v is not None}
        if opts:
            m.definition["place"] = opts
        else:
            m.definition.pop("place", None)
        self._touch()

    def set_definition_use(self, sid: str, mid: str, instead: bool) -> None:
        """Whether the member's definition is shown instead of the maps a
        module defines (``definition["use"] == "instead"``: the module's
        built-in maps are hidden) or beside them."""
        m = self.set(sid).member(mid)
        if m is None or not m.definition:
            raise KeyError(mid)
        if bool(instead) == (m.definition.get("use") == "instead"):
            return
        if instead:
            m.definition["use"] = "instead"
        else:
            m.definition.pop("use", None)
        self._touch()

    def set_definition_reference(self, sid: str, mid: str, filename: Optional[str],
                                 data: Optional[bytes]) -> None:
        """The image the member's definition was made for (an A2L's HEX):
        what places its tables on another software. ``data`` None removes it."""
        s = self.set(sid)
        m = s.member(mid)
        if m is None or not m.definition:
            raise KeyError(mid)
        old = m.definition.pop("reference", None)
        if old:
            self._blobs.pop(old, None)
        if data is not None:
            path = "sets/%s/defs/%s/reference/%s" % (s.id, m.id, _safe_name(filename or "reference"))
            self._blobs[path] = bytes(data)
            m.definition["reference"] = path
        self._touch()

    def definition_reference(self, sid: str, mid: str) -> Optional[bytes]:
        m = self.set(sid).member(mid)
        if m is None or not m.definition or not m.definition.get("reference"):
            return None
        return self._blobs.get(m.definition["reference"])

    # ==================================================== user parameters
    @staticmethod
    def _user_params_path(sid):
        return "sets/%s/user/params.json" % sid

    def user_params(self, sid: str) -> list:
        """The parameters the user defined for set ``sid``
        (:mod:`ovtsuite.userparams` specs); ``[]`` when none."""
        from .. import userparams as _up
        s = self.set(sid)
        return _up.loads(self._blobs.get(self._user_params_path(s.id)))

    def set_user_params(self, sid: str, specs) -> None:
        """Keep ``specs`` as set ``sid``'s user parameters (none: removed)."""
        from .. import userparams as _up
        s = self.set(sid)
        p = self._user_params_path(s.id)
        data = _up.dumps(specs) if specs else None
        if self._blobs.get(p) == data:
            return
        if data is None:
            self._blobs.pop(p, None)
        else:
            self._blobs[p] = data
        self._touch()

    # ================================================== layout modifiers
    @staticmethod
    def _layout_path(sid):
        return "sets/%s/user/layout.json" % sid

    def layout_mods(self, sid: str) -> list:
        """The tables resized in set ``sid`` (:mod:`ovtsuite.resize`
        modifiers); ``[]`` when none."""
        from .. import resize as _rz
        s = self.set(sid)
        return _rz.loads(self._blobs.get(self._layout_path(s.id)))

    def set_layout_mods(self, sid: str, mods) -> None:
        """Keep ``mods`` as set ``sid``'s layout modifiers, MERGED with what
        is already kept: a modifier lists every size its table has had, so
        any version of the set opens at the size its bytes hold, and none is
        ever dropped by saving a version that predates it."""
        from .. import resize as _rz
        s = self.set(sid)
        p = self._layout_path(s.id)
        merged = _rz.merge(_rz.loads(self._blobs.get(p)), mods or [])
        data = _rz.dumps(merged) if merged else None
        if self._blobs.get(p) == data:
            return
        if data is None:
            self._blobs.pop(p, None)
        else:
            self._blobs[p] = data
        self._touch()

    # ================================================== definition cache
    def set_cache(self, sid: str, branch: str, data: Optional[bytes]) -> None:
        """Advisory definition snapshot for a branch (``ovtsuite.defn``)."""
        s = self.set(sid)
        b = s.branch(branch)
        p = self._cache_path(s.id, b.id)
        if data is None:
            self._blobs.pop(p, None)
        else:
            self._blobs[p] = bytes(data)

    def cache(self, sid: str, branch: str) -> Optional[bytes]:
        s = self.set(sid)
        b = s.branch(branch)
        p = self._cache_path(s.id, b.id)
        return None if p in self._damaged else self._blobs.get(p)

    def cache_candidates(self, sid: str, branch: str) -> List[bytes]:
        """Definition caches that may serve ``branch``: its own first, then
        the other branches' of the same set, the most recently saved head
        first. Every branch of a set is the same software, so another
        branch's snapshot usually fits; ``ovtsuite.defn``'s checks (image
        structure included) still decide whether it is used."""
        s = self.set(sid)
        b = s.branch(branch)
        own = self.cache(s.id, b.id)
        out = [own] if own is not None else []

        def ts(o):
            c = s.checkpoint(o.head)
            return c.ts if c is not None else ""
        for o in sorted((o for o in s.branches if o.id != b.id),
                        key=ts, reverse=True):
            d = self.cache(s.id, o.id)
            if d is not None and d not in out:
                out.append(d)
        return out

    def best_cache(self, sid: str, branch: str) -> Optional[bytes]:
        """The branch's own definition cache, else a sibling branch's
        (:meth:`cache_candidates`), else None."""
        c = self.cache_candidates(sid, branch)
        return c[0] if c else None

    # =================================================== logs, attachments
    @property
    def max_logs(self) -> int:
        try:
            return max(0, int(self.settings.get("max_logs", 0) or 0))
        except (TypeError, ValueError):
            return 0

    @max_logs.setter
    def max_logs(self, n: int) -> None:
        self.settings["max_logs"] = max(0, int(n or 0))
        self.enforce_log_cap()
        self._touch()

    def _att_path(self, kind: str, a: Attachment) -> str:
        return "%s/%s/%s" % (kind, a.id, _safe_name(a.filename))

    def _add_att(self, kind, lst, filename, data, set_id, note, pinned=False):
        if set_id is not None:
            set_id = self.set(set_id).id
        a = Attachment(id=new_id(), filename=_safe_name(filename), added=now(),
                       set=set_id, pinned=pinned, note=note)
        lst.append(a)
        self._blobs[self._att_path(kind, a)] = bytes(data)
        self._touch()
        return a

    def add_log(self, filename: str, data: bytes, *, set_id: Optional[str] = None,
                note: str = "", pinned: bool = False) -> Attachment:
        a = self._add_att("logs", self.logs, filename, data, set_id, note, pinned)
        try:                                # which layout it is, for the project list
            from ..datalog import logfile as _lf
            layout = _lf.sniff(data)
            if layout:
                a.extra["layout"] = layout
        except Exception:                   # noqa: BLE001 -- a label, never a reason to refuse
            pass
        self.enforce_log_cap()
        return a

    def enforce_log_cap(self) -> List[Attachment]:
        """Delete the oldest unpinned logs beyond ``max_logs``; returns them.
        Pinned logs are never deleted and do not count toward the cap."""
        cap = self.max_logs
        if not cap:
            return []
        unpinned = [a for a in self.logs if not a.pinned]
        drop = unpinned[:max(0, len(unpinned) - cap)]       # list order = age
        for a in drop:
            self._remove_att("logs", self.logs, a.id)
        return drop

    def pin_log(self, lid: str, pinned: bool = True) -> None:
        a = next(a for a in self.logs if a.id == lid)
        if a.pinned != pinned:
            a.pinned = pinned
            self._touch()
            if not pinned:
                self.enforce_log_cap()

    def _remove_att(self, kind, lst, aid):
        a = next((a for a in lst if a.id == aid), None)
        if a is None:
            raise KeyError(aid)
        lst.remove(a)
        self._blobs.pop(self._att_path(kind, a), None)
        self._touch()

    def remove_log(self, lid: str) -> None:
        self._remove_att("logs", self.logs, lid)

    #: kind -> (blob folder, the project's list of them)
    def _att_kinds(self):
        return {"log": ("logs", self.logs), "patch": ("patches", self.patches),
                "attachment": ("attachments", self.attachments)}

    #: how much a project keeps to undo removals with: this many batches, and
    #: at most this many bytes of file contents in all (the newest batch is
    #: always kept, however large)
    UNDO_REMOVE_BATCHES = 20
    UNDO_REMOVE_BYTES = 256 * 1024 * 1024

    def take_attachments(self, items) -> List[Tuple[str, Attachment]]:
        """Remove kept logs, patches and attachments, ``items`` being
        ``(kind, id)`` pairs (kind ``"log"``, ``"patch"`` or ``"attachment"``),
        as ONE step that :meth:`restore_removed` puts back, each in the place
        it had, with its contents, pin, note and set. Returns the records
        removed. KeyError for an id that is not there (nothing is removed)."""
        kinds = self._att_kinds()
        batch, gone = [], []
        for kind, aid in items:
            coll, lst = kinds[kind]
            if not any(a.id == aid for a in lst):
                raise KeyError(aid)
        for kind, aid in items:
            coll, lst = kinds[kind]
            a = next(a for a in lst if a.id == aid)
            index = lst.index(a)
            data = self._blobs.get(self._att_path(coll, a), b"")
            batch.append((kind, a, bytes(data), index))
            self._remove_att(coll, lst, aid)
            gone.append((kind, a))
        if batch:
            self._removed.append(batch)
            self._trim_removed()
        return gone

    def _trim_removed(self) -> None:
        while len(self._removed) > self.UNDO_REMOVE_BATCHES:
            self._removed.pop(0)
        total = lambda: sum(len(d) for b in self._removed for _k, _a, d, _i in b)
        while len(self._removed) > 1 and total() > self.UNDO_REMOVE_BYTES:
            self._removed.pop(0)

    def last_removed(self) -> List[Tuple[str, Attachment]]:
        """The ``(kind, record)`` pairs the next :meth:`restore_removed`
        would bring back (empty when there is nothing to undo)."""
        return [(k, a) for k, a, _d, _i in (self._removed[-1] if self._removed else [])]

    def last_removed_batch(self):
        """The newest removal as :meth:`take_attachments` kept it (what
        :meth:`restore_batch` / :meth:`retake_batch` take), or None."""
        return self._removed[-1] if self._removed else None

    def restore_removed(self) -> List[Tuple[str, Attachment]]:
        """Undo the latest :meth:`take_attachments`: every item of it comes
        back where it was. A log is not run through the log cap again (it was
        kept when it was removed). Returns what was restored; empty when there
        was nothing to undo."""
        if not self._removed:
            return []
        return self.restore_batch(self._removed[-1])

    def restore_batch(self, batch) -> List[Tuple[str, Attachment]]:
        """Undo one removal (a batch from :meth:`last_removed_batch`), not
        necessarily the newest: its items come back where they were."""
        for i, b in enumerate(self._removed):
            if b is batch:
                del self._removed[i]
                break
        kinds = self._att_kinds()
        back = []
        for kind, a, data, index in reversed(batch):    # last removed goes in first
            coll, lst = kinds[kind]
            if any(x.id == a.id for x in lst):
                continue                                # something already holds the id
            lst.insert(min(index, len(lst)), a)
            self._blobs[self._att_path(coll, a)] = data
            back.append((kind, a))
        if back:
            self._touch()
        back.reverse()
        return back

    def retake_batch(self, batch) -> List[Tuple[str, Attachment]]:
        """Redo a removal that :meth:`restore_batch` took back: the same items
        go out again, and it is undoable again."""
        kinds = self._att_kinds()
        gone = []
        for kind, a, _data, _index in batch:
            coll, lst = kinds[kind]
            if any(x.id == a.id for x in lst):
                self._remove_att(coll, lst, a.id)
                gone.append((kind, a))
        if not any(b is batch for b in self._removed):
            self._removed.append(batch)
            self._trim_removed()
        return gone

    def log_bytes(self, lid: str) -> bytes:
        a = next(a for a in self.logs if a.id == lid)
        return self._blobs[self._att_path("logs", a)]

    def add_attachment(self, filename: str, data: bytes, *,
                       set_id: Optional[str] = None, note: str = "") -> Attachment:
        return self._add_att("attachments", self.attachments, filename, data,
                             set_id, note)

    def replace_attachment_bytes(self, kind: str, aid: str, data: bytes) -> None:
        """New contents for a kept ``"log"``, ``"patch"`` or ``"attachment"``
        (its file edited in another program). The id, name, set, pin and
        note stay."""
        coll, lst = {"log": ("logs", self.logs), "patch": ("patches", self.patches),
                     "attachment": ("attachments", self.attachments)}[kind]
        a = next((a for a in lst if a.id == aid), None)
        if a is None:
            raise KeyError(aid)
        self._blobs[self._att_path(coll, a)] = bytes(data)
        self._touch()

    def rename_attachment(self, kind: str, aid: str, name: str) -> str:
        """Give a kept ``"log"``, ``"patch"`` or ``"attachment"`` a new file
        name (its contents, id, set, pin and note stay). A name typed without
        an extension keeps the old one, so the file still opens with its
        program. A kept fault-code read is shown by its date and code count
        rather than a file name: renaming it sets the title shown instead.
        Returns the name now held. ValueError for an empty name."""
        coll, lst = {"log": ("logs", self.logs), "patch": ("patches", self.patches),
                     "attachment": ("attachments", self.attachments)}[kind]
        a = next((a for a in lst if a.id == aid), None)
        if a is None:
            raise KeyError(aid)
        name = (name or "").strip()
        if not name:
            raise ValueError("A name is needed.")
        from .. import dtc_report as _dr
        if _dr.is_read(a):
            if (a.extra.get("title") or "") != name:
                a.extra["title"] = name
                self._touch()
            return name
        new = _safe_name(name).strip(" .") or "file"
        old_ext = os.path.splitext(a.filename)[1]
        if old_ext and not os.path.splitext(new)[1]:
            new += old_ext
        if new == a.filename:
            return new
        old_path = self._att_path(coll, a)
        blob = self._blobs.pop(old_path, None)
        a.filename = new
        if blob is not None:
            self._blobs[self._att_path(coll, a)] = blob
        self._touch()
        return new

    def remove_attachment(self, aid: str) -> None:
        self._remove_att("attachments", self.attachments, aid)

    def attachment_bytes(self, aid: str) -> bytes:
        a = next(a for a in self.attachments if a.id == aid)
        return self._blobs[self._att_path("attachments", a)]

    # ======================================================== flashing
    def mark_flashed(self, sid: str, bid: Optional[str], cid: Optional[str], *,
                     unsaved: bool = False, tool: str = "",
                     sha1: str = "") -> dict:
        """Record that set ``sid`` was written to a control unit: from branch
        ``bid`` at version ``cid`` (None when the tab held unsaved edits --
        ``unsaved``). The last write is ``set.extra["flashed"]``; the ten
        before it are kept in ``set.extra["flash_log"]``."""
        s = self.set(sid)
        rec = {"ts": now(), "branch": bid, "checkpoint": cid,
               "unsaved": bool(unsaved), "tool": tool, "sha1": sha1}
        old = s.extra.get("flashed")
        if old:
            s.extra["flash_log"] = ([old] + list(s.extra.get("flash_log") or
                                                 []))[:10]
        s.extra["flashed"] = rec
        self._touch()
        return rec

    def last_flashed(self, sid: str) -> Optional[dict]:
        rec = self.set(sid).extra.get("flashed")
        return dict(rec) if isinstance(rec, dict) else None

    def add_patch(self, filename: str, data: bytes, *,
                  set_id: Optional[str] = None, note: str = "") -> Attachment:
        return self._add_att("patches", self.patches, filename, data,
                             set_id, note)

    def remove_patch(self, pid: str) -> None:
        self._remove_att("patches", self.patches, pid)

    def patch_bytes(self, pid: str) -> bytes:
        a = next(a for a in self.patches if a.id == pid)
        return self._blobs[self._att_path("patches", a)]

    # ============================================================ info
    def set_info(self, info: Dict[str, str], *, replace: bool = False) -> bool:
        """Update the project information (``replace``: the whole of it).
        Values are stripped strings; an empty one removes its key. True when
        anything changed."""
        new = {} if replace else dict(self.info)
        for k, v in (info or {}).items():
            k = str(k).strip()
            v = "" if v is None else str(v).strip()
            if not k:
                continue
            if v:
                new[k] = v
            else:
                new.pop(k, None)
        if new == self.info:
            return False
        self.info = new
        self._touch()
        return True

    def info_rows(self) -> List[Tuple[str, str]]:
        """``[(label, value)]`` of the filled-in information, known fields in
        their usual order, then any others under their own names."""
        known = [k for k, _l, _h in INFO_FIELDS]
        rows = [(INFO_LABELS[k], self.info[k]) for k in known if self.info.get(k)]
        rows += [(k, v) for k, v in self.info.items() if k not in INFO_LABELS and v]
        return rows

    def vehicle(self) -> str:
        """A one-line description from the information ("Volkswagen Golf
        (1K) 2006"), or empty."""
        i = self.info
        parts = [i.get("make", ""), i.get("model", "")]
        if i.get("chassis"):
            parts.append("(%s)" % i["chassis"])
        parts.append(i.get("year", ""))
        return " ".join(p for p in parts if p)

    # ======================================================== serialising
    def manifest(self) -> dict:
        out = dict(self.extra)
        out.update({
            "format": "ovt-project",
            "version": FORMAT_VERSION,
            "id": self.uid,
            "requires": sorted(_ar.FEATURES),
            "app": _app_string(),
            "name": self.name,
            "created": self.created,
            "modified": self.modified,
            "settings": dict(self.settings),
            "info": dict(self.info),
            "sets": [s.to_dict() for s in self.sets],
            "logs": [a.to_dict() for a in self.logs],
            "attachments": [a.to_dict() for a in self.attachments],
        })
        if self.patches:
            out["patches"] = [a.to_dict() for a in self.patches]
        else:
            out.pop("patches", None)
        damaged = sorted(p for p in self._damaged if p in self._blobs)
        if damaged:
            out["damaged"] = damaged
        else:
            out.pop("damaged", None)
        return out

    def snapshot_parts(self) -> Tuple[dict, Dict[str, bytes]]:
        """``(manifest, blobs)`` frozen now, for writing on another thread
        (crash recovery): the blob dict is copied, its bytes are immutable."""
        self._ensure_point_images()
        return self.manifest(), dict(self._blobs)

    def _ensure_point_images(self):
        """A full image at every root -- rebuilt (from a full image elsewhere
        in the tree) only when one is missing. A damaged root image is left in
        place and stays flagged: there is nothing to rebuild it from."""
        for s in self.sets:
            for cid in self._image_points(s):
                c = s.checkpoint(cid)
                if c is None or self._image_at(s, c) is not None:
                    continue
                if any(self._img_path(s.id, cid, m) in self._damaged
                       for m in c.sizes):
                    continue
                try:
                    self._store_images(s, cid, self.state(s.id, cid))
                except HistoryError:
                    pass

    def to_bytes(self, *, sign_key: Optional[str] = None, signer: str = "") -> bytes:
        # A damaged entry is carried as-is but stays listed as damaged, so
        # re-saving never launders corruption into a "good" hash.
        self._ensure_point_images()        # a full image at every root
        return _ar.write(self.manifest(), self._blobs, sign_key=sign_key,
                         signer=signer, cache=self._zcache)

    def save(self, path: Optional[str] = None, *, sign_key: Optional[str] = None,
             signer: str = "", force: bool = False) -> str:
        """Write the project. Over the file it was loaded from or last saved
        to, only while that file is unchanged: if another program changed
        or removed it, :class:`~.disksync.DiskChanged` (nothing written)
        unless ``force``."""
        job = self.prepare_save(path, sign_key=sign_key, signer=signer,
                                force=force)
        job.run()
        return job.finish()

    def prepare_save(self, path: Optional[str] = None, *,
                     sign_key: Optional[str] = None, signer: str = "",
                     force: bool = False) -> "SaveJob":
        """:meth:`save` in three steps, so the slow middle one can run on
        another thread: this one freezes what is written (on the thread that
        owns the project), :meth:`SaveJob.run` writes it (any thread; the
        project must not change meanwhile), :meth:`SaveJob.finish` (back on
        the owning thread) records the save."""
        path = path or self.path
        if not path:
            raise ValueError("no path to save the project to")
        if not path.lower().endswith(_ar.EXT):
            path += _ar.EXT
        self._ensure_point_images()        # a full image at every root
        return SaveJob(self, path, self.manifest(), dict(self._blobs),
                       sign_key, signer, force)

    def changed_on_disk(self, quick: bool = False) -> Optional[str]:
        """None, "changed" or "deleted": the file this project was loaded
        from or last saved to, as it is now. ``quick``: size and time only."""
        return _ds.changed_on_disk(self, quick)

    @classmethod
    def from_bytes(cls, data: bytes) -> "Project":
        cache: _ar.PackCache = {}
        manifest, blobs, report = _ar.read(data, cache=cache)
        p = cls.from_manifest(manifest, blobs, report)
        p._zcache = cache
        return p

    @classmethod
    def from_manifest(cls, manifest: dict, blobs: Dict[str, bytes],
                      report: Optional[_ar.LoadReport] = None) -> "Project":
        report = report if report is not None else _ar.LoadReport()
        p = cls.__new__(cls)
        Project.__init__(p)
        known = {"format", "version", "id", "requires", "app", "name", "created",
                 "modified", "settings", "info", "sets", "logs", "attachments",
                 "patches", "entries", "damaged"}
        p.extra = {k: v for k, v in manifest.items() if k not in known}
        p.name = str(manifest.get("name", ""))
        p.uid = str(manifest.get("id") or p.uid)
        p.created = str(manifest.get("created", ""))
        p.modified = str(manifest.get("modified", ""))
        p.app = str(manifest.get("app", ""))
        p.settings = dict(manifest.get("settings") or {})
        info = manifest.get("info")
        p.info = {str(k): str(v) for k, v in info.items()
                  if isinstance(v, (str, int, float)) and str(v)} \
            if isinstance(info, dict) else {}
        p.sets = [BinarySet.from_dict(d) for d in manifest.get("sets") or []]
        p.logs = [Attachment.from_dict(d) for d in manifest.get("logs") or []]
        p.attachments = [Attachment.from_dict(d)
                         for d in manifest.get("attachments") or []]
        p.patches = [Attachment.from_dict(d)
                     for d in manifest.get("patches") or []]
        p._blobs = blobs
        p._damaged = set(report.damaged) | set(manifest.get("damaged") or [])
        report.damaged = sorted(p._damaged)
        p.report = report
        return p

    @classmethod
    def load(cls, path: str) -> "Project":
        with open(path, "rb") as fh:
            data = fh.read()
        p = cls.from_bytes(data)
        p.path = path
        p._disk = _ds.DiskState.of(p, path, data)
        return p

    # ============================================================ summary
    def summary(self) -> str:
        rows = ["%s  (%d set%s)" % (self.name or "Untitled project", len(self.sets),
                                    "" if len(self.sets) == 1 else "s")]
        for label, value in self.info_rows():
            rows.append("  %s: %s" % (label, value.replace("\n", " / ")))
        for s in self.sets:
            rows.append("  [%s] %s  platform=%s" % (s.kind.upper(), s.name, s.platform))
            for m in s.members:
                size = None
                try:
                    size = len(self.member_bytes(s.id, m.id) or b"")
                except HistoryError:
                    pass
                rows.append("    %-8s %-22s @0x%06X  %s bytes%s" % (
                    m.role, m.label, m.base, size if size is not None else "?",
                    "  def=" + m.definition["type"] if m.definition else ""))
            for b in s.branches:
                star = "*" if s.active and b.id == s.active.id else " "
                depth = len(s.lineage(b.head))
                rows.append("   %sbranch %-16s %d checkpoint%s" % (
                    star, b.name, depth, "" if depth == 1 else "s"))
            for o in s.originals:
                rows.append("    original %s (%s)" % (o.filename, o.format))
        if self.logs:
            rows.append("  logs: %d%s" % (len(self.logs),
                        " (cap %d)" % self.max_logs if self.max_logs else ""))
        if self.attachments:
            rows.append("  attachments: %d" % len(self.attachments))
        return "\n".join(rows)


class SaveJob:
    """A :meth:`Project.save` in progress (:meth:`Project.prepare_save`)."""

    def __init__(self, project, path, manifest, blobs, sign_key, signer, force):
        self.project = project
        self.path = path
        self.manifest = manifest
        self.blobs = blobs
        self.sign_key = sign_key
        self.signer = signer
        self.force = force
        self.revision = project.revision
        self._done = None

    def run(self) -> None:
        """Serialise, check the file on disk, write (fsync'd, atomic). Raises
        :class:`~.disksync.DiskChanged` (nothing written) unless forced.
        Touches nothing of the project but its pack cache and disk record."""
        p = self.project
        data = _ar.write(self.manifest, self.blobs, sign_key=self.sign_key,
                         signer=self.signer, cache=p._zcache)
        with p._io_lock:
            if not self.force:
                _ds.check(p, self.path)    # as late as possible before writing
            _ar.atomic_write(self.path, data)
            self._done = _ds.DiskState.after_write(self.path, data,
                                                   self.manifest, self.blobs)

    def finish(self) -> str:
        """Record the save in the project (its owning thread)."""
        if self._done is None:
            raise RuntimeError("the save was not written")
        p = self.project
        p.path = self.path
        if p.revision == self.revision:
            p._dirty = False
        p._disk = self._done
        return self.path
