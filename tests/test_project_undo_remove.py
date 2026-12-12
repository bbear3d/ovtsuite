# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Removing logs, patches and attachments from a project can be undone: the
items come back where they were, with their contents, pin and note."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from ovtsuite.project import Project


def _proj():
    p = Project("t")
    p.add_attachment("a.json", b"A", note="first")
    p.add_attachment("b.json", b"BB")
    p.add_attachment("c.json", b"CCC")
    p.add_log("one.csv", b"t,rpm\n0,800\n", pinned=True, note="pulled")
    p.add_log("two.csv", b"t,rpm\n0,900\n")
    return p


def test_a_removal_is_undone_in_place_with_its_contents():
    p = _proj()
    ids = [a.id for a in p.attachments]
    gone = p.take_attachments([("attachment", ids[1])])
    assert [a.filename for a in p.attachments] == ["a.json", "c.json"]
    assert gone[0][1].filename == "b.json"
    assert [a.filename for _k, a in p.last_removed()] == ["b.json"]
    back = p.restore_removed()
    assert [a.filename for a in p.attachments] == ["a.json", "b.json", "c.json"]
    assert p.attachment_bytes(ids[1]) == b"BB"
    assert [a.filename for _k, a in back] == ["b.json"]
    assert p.last_removed() == [] and p.restore_removed() == []


def test_several_items_of_mixed_kinds_are_one_step():
    p = _proj()
    a0, a1 = p.attachments[0], p.attachments[1]
    l0 = p.logs[0]
    p.take_attachments([("attachment", a0.id), ("log", l0.id), ("attachment", a1.id)])
    assert [a.filename for a in p.attachments] == ["c.json"]
    assert [a.filename for a in p.logs] == ["two.csv"]
    back = p.restore_removed()
    assert len(back) == 3
    assert [a.filename for a in p.attachments] == ["a.json", "b.json", "c.json"]
    assert [a.filename for a in p.logs] == ["one.csv", "two.csv"]
    log = p.logs[0]
    assert log.pinned and log.note == "pulled"
    assert p.log_bytes(l0.id).startswith(b"t,rpm")
    assert p.attachments[0].note == "first"


def test_steps_undo_newest_first():
    p = _proj()
    p.take_attachments([("attachment", p.attachments[0].id)])
    p.take_attachments([("attachment", p.attachments[0].id)])      # b.json
    assert [a.filename for a in p.attachments] == ["c.json"]
    p.restore_removed()
    assert [a.filename for a in p.attachments] == ["b.json", "c.json"]
    p.restore_removed()
    assert [a.filename for a in p.attachments] == ["a.json", "b.json", "c.json"]


def test_an_unknown_id_removes_nothing():
    p = _proj()
    with pytest.raises(KeyError):
        p.take_attachments([("attachment", p.attachments[0].id), ("log", "nope")])
    assert len(p.attachments) == 3 and p.last_removed() == []


def test_a_restored_log_is_not_dropped_by_the_log_cap():
    p = _proj()
    p.max_logs = 1
    victim = p.logs[1]                  # the unpinned one, the cap's usual victim
    p.take_attachments([("log", victim.id)])
    assert [a.filename for a in p.logs] == ["one.csv"]
    p.restore_removed()
    assert {a.filename for a in p.logs} == {"one.csv", "two.csv"}


def test_the_undo_buffer_is_bounded_and_not_saved(tmp_path):
    p = _proj()
    p.UNDO_REMOVE_BATCHES = 2
    for n in range(4):
        a = p.add_attachment("x%d.bin" % n, b"z")
        p.take_attachments([("attachment", a.id)])
    assert len(p._removed) == 2
    path = str(tmp_path / "t.ovt")
    p.save(path)
    q = Project.load(path)
    assert q.last_removed() == []
    assert [a.filename for a in q.attachments] == ["a.json", "b.json", "c.json"]


def test_the_cap_removals_are_not_undoable():
    p = _proj()
    p.max_logs = 1
    p.add_log("three.csv", b"x")
    assert p.last_removed() == []       # the oldest unpinned went by the cap, for good
