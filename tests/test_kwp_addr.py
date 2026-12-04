# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The K-line addressing data layer: the J2178 class table, the key-byte
decoder, the header-candidate order, the address table's new fields and the
K-line scan scope."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402

from ovtsuite.diag import defs as D  # noqa: E402
from ovtsuite.diag import kwp_addr as A  # noqa: E402
from ovtsuite.diag import scan as SC  # noqa: E402
from ovtsuite.diag.defs import schema  # noqa: E402

# KWP2000 Data Link Layer Recommended Practice v1.5, Table 5.1.5.1.2: every
# valid keyword and what it says (length mode, header, extended timing)
TABLE = {
    2005: (1, 1, True), 2006: (2, 1, True), 2007: (3, 1, True),
    2009: (1, 2, True), 2010: (2, 2, True), 2011: (3, 2, True),
    2013: (1, 3, True), 2014: (2, 3, True), 2015: (3, 3, True),
    2021: (1, 1, False), 2022: (2, 1, False), 2023: (3, 1, False),
    2025: (1, 2, False), 2026: (2, 2, False), 2027: (3, 2, False),
    2029: (1, 3, False), 2030: (2, 3, False), 2031: (3, 3, False),
}


# ------------------------------------------------------------------ classes
def test_j2178_class_table_is_the_recommended_practice_appendix_b():
    c = A.J2178_CLASSES
    assert c["engine"] == (0x10, 0x17)
    assert c["transmission"] == (0x18, 0x1F)
    assert c["brakes"] == (0x28, 0x2F)
    assert c["steering"] == (0x30, 0x37)
    assert c["suspension"] == (0x38, 0x3F)
    assert c["body"] == (0x40, 0x57)
    assert c["restraints"] == (0x58, 0x5F)
    assert c["driver_info"] == (0x60, 0x6F)
    assert c["lighting"] == (0x70, 0x7F)
    assert c["audio"] == (0x80, 0x8F)
    assert c["personal_comm"] == (0x90, 0x97)
    assert c["climate"] == (0x98, 0x9F)
    assert c["convenience"] == (0xA0, 0xBF)
    assert c["security"] == (0xC0, 0xC7)
    assert c["manufacturer"] == (0xD0, 0xEF)


def test_the_classes_tile_the_module_range_without_gaps_or_overlaps():
    covered = []
    for lo, hi in sorted(A.J2178_CLASSES.values()):
        covered += list(range(lo, hi + 1))
    assert covered == list(range(0x00, 0xF0))      # F0-FF is the tester / all nodes / null


def test_class_of_and_range_of():
    assert A.class_of(0x28) == "brakes"
    assert A.class_of(0x1A) == "transmission"
    assert A.class_of(0x10) == "engine"
    assert A.class_of(0xF1) is None                # the tester
    assert A.range_of("brakes") == list(range(0x28, 0x30))
    assert A.range_of("powertrain")[0] == 0x01     # address 0 is never a target
    assert A.range_of("nonsense") == []
    assert all(a < 0xF0 for name in A.J2178_CLASSES for a in A.range_of(name))


def test_the_vag_address_is_not_a_j2178_address():
    # VAG 28 is the rear climate unit, J2178 0x28 is the brake controller;
    # VAG 10 is parking assist, J2178 0x10 is the engine
    res = D.Resolver(D.load_packs([D.bundled_dir()], "bundled"))
    assert A.class_of(0x28) == "brakes" and res.module_address("28")["j2178"] == "climate"
    assert A.class_of(0x10) == "engine" and res.module_address("10")["j2178"] == "chassis"


# ---------------------------------------------------------------- key bytes
def test_the_keyword_table_has_exactly_the_eighteen_values():
    assert A.TABLE_KEYWORDS == tuple(sorted(TABLE))


@pytest.mark.parametrize("kw", sorted(TABLE))
def test_decode_every_table_keyword(kw):
    length, header, extended = TABLE[kw]
    c = A.decode_keyword(kw)
    assert c.known and c.length_mode == length and c.header == header
    assert c.extended_timing is extended
    assert c.allows_addressless == (header in (1, 3))
    assert c.allows_addressed == (header in (2, 3))


@pytest.mark.parametrize("kw", [None, 0, 1281, 2000, 0x2000, 2008, 2016, 2020, 2024, 2028, 2032, 99999])
def test_anything_else_is_unknown_and_restricts_nothing(kw):
    c = A.decode_keyword(kw)
    assert not c.known
    assert c.allows_addressless and c.allows_addressed
    assert c.extended_timing is None


def test_raw_key_bytes_carry_odd_parity_that_is_ignored():
    # 2031 is EF 8F on the wire (0x6F with parity set), 2027 is 6B 8F
    assert A.keyword_of(0xEF, 0x8F) == 2031
    assert A.keyword_of(0x6B, 0x8F) == 2027
    assert A.decode_keybytes(0xEF, 0x8F).header == A.HEADER_BOTH
    assert A.decode_keybytes(0x6B, 0x8F).header == A.HEADER_ADDRESSED
    assert A.decode_keyword(2027).describe().startswith("KW 2027: target+source header")
    assert "not stated" in A.decode_keyword(0x2000).describe()


def test_the_keyword_never_names_an_address():
    # every table keyword has the same key byte 2 (0x8F family) and differs only in
    # length / header / timing bits: there is no field left that could hold an address
    kb2 = {(kw >> 7) for kw in TABLE}
    assert kb2 == {15}
    assert len({A.decode_keyword(kw) for kw in TABLE}) == 18


# --------------------------------------------------------------- candidates
ROW03 = {"addr": "03", "kline": {"address": 3}, "j2178": "brakes", "kwp_header_candidates": [0x28]}


def _cands(row, keyword=None, **kw):
    return A.candidate_list(row, keyword, **kw)


def test_table_candidate_comes_before_the_generic_forms():
    got = _cands(ROW03, 2027)
    assert got[0] == 0x28
    assert got[1] == 0x03                          # the 5-baud address (the standard allows it)
    assert got[2:9] == [0x29, 0x2A, 0x2B, 0x2C, 0x2D, 0x2E, 0x2F]
    assert got[-1] is None                         # KW 2027 forbids no-address: demoted, not dropped


def test_strict_drops_the_forbidden_form():
    got = _cands(ROW03, 2027, strict=True)
    assert None not in got
    assert None in _cands(ROW03, 2027)


def test_a_no_address_keyword_demotes_every_addressed_form():
    got = _cands(ROW03, 2023)
    assert got[0] is None and all(c is not None for c in got[1:])
    assert _cands(ROW03, 2023, strict=True) == [None]


def test_unknown_keyword_keeps_the_natural_order():
    got = _cands(ROW03, 0x2000)
    assert got[0] == 0x28 and got[1] is None and got[2] == 0x03


def test_keyword_table_wins_over_the_single_header():
    row = {"addr": "01", "kline": {"address": 1}, "kwp_header": 0x10, "j2178": "engine",
           "kwp_header_by_keyword": {2031: 0x10, 2027: 0x01}}
    assert _cands(row, 2031)[0] == 0x10
    assert _cands(row, 2027)[0] == 0x01
    assert _cands(row, None)[0] == 0x10
    assert _cands(row, 2025)[0] == 0x10            # a keyword the table does not list
    # a recorded address-less header and string keys (a compiled pack) are understood
    row2 = {"addr": "02", "kwp_header_by_keyword": {"2023": "none"}}
    assert _cands(row2, 2023)[0] is None


def test_learned_header_is_first_and_never_a_tester_address():
    got = _cands(ROW03, 2027, profile={"header": 0x2B})
    assert got[0] == 0x2B and got.count(0x2B) == 1
    for bad in (0, 0xF1, 0xFF, 0x1F0):
        assert bad not in _cands({"addr": "03", "kwp_header_candidates": [bad]}, None)


def test_wake_and_none_words_in_the_table():
    got = _cands({"addr": "17", "kline": {"address": 0x17}, "kwp_header_candidates": ["wake"]}, None)
    assert got[0] == 0x17
    got = _cands({"addr": "02", "kline": {"address": 2}, "kwp_header_candidates": [0x1A, "none"]}, None)
    assert got[:2] == [0x1A, None]


def test_legacy_guesses_survive_at_the_end_for_a_row_without_a_class():
    got = _cands({"addr": "02", "kline": {"address": 2}}, None)
    assert got == [None, 0x02, 0x20, 0x10]         # what header_candidates() did, minus nothing
    from ovtsuite.flash import kwp as K
    assert K.header_candidates(2, 2) == [None, 0x20, 0x02, 0x10]    # unchanged for the flasher


def test_no_duplicates_and_reasons_are_given():
    built = A.build_candidates(ROW03, 2027)
    cands = [c for c, _w in built]
    assert len(cands) == len(set(cands))
    assert dict(built)[0x28] == "table candidate"
    assert dict(built)[0x29] == "J2178 brakes"


# ------------------------------------------------------- the address table
def _res():
    return D.Resolver(D.load_packs([D.bundled_dir()], "bundled"))


def test_the_bundled_table_validates_and_is_broad():
    packs = D.load_packs([D.bundled_dir()], "bundled")
    for p in packs:
        for d in p.docs:
            if d.kind == "addressing":
                errs = [m for m in schema.check_doc(d.body, d.path or "addressing") if not m.startswith("?")]
                assert errs == []
    rows = _res().addressing()
    assert len(rows) >= 60
    kline = [r for r in rows if (r.get("kline") or {}).get("address") is not None]
    assert len(kline) >= 60
    for r in kline:
        k = r["kline"]
        assert k["address"] == int(r["addr"], 16)      # the K-line address IS the VAG address
        assert k.get("scan") in ("common", "known")


def test_engine_row_records_the_keyword_to_header_pairs():
    row = _res().module_address("01")
    assert row["kwp_header"] == 0x10
    assert row["kwp_header_by_keyword"] == {2031: 0x10, 2027: 0x01}
    assert row["j2178"] == "engine"


def test_observed_headers_are_in_the_table_and_everything_else_is_convention():
    res = _res()
    assert res.module_address("03")["kwp_header_candidates"][0] == 0x28
    assert res.module_address("02")["kwp_header_candidates"][:2] == [0x1A, "none"]
    assert res.module_address("17")["kwp_header_candidates"] == ["wake"]
    only_facts = {"01", "02", "03"}
    for r in res.addressing():
        if r["addr"] not in only_facts and (r.get("kline") or {}).get("address") is not None:
            assert r.get("source") in ("convention", "capture"), r["addr"]
            # no header is recorded as confirmed for a module nobody has seen
            assert "kwp_header" not in r or r["addr"] == "01"


def test_only_the_observed_headers_are_marked_as_recorded():
    res = _res()
    marked = {r["addr"]: r["kwp_source"] for r in res.addressing() if r.get("kwp_source")}
    assert marked == {"01": "capture", "02": "bench", "03": "community", "17": "community"}


def test_every_row_names_a_known_j2178_class_or_none():
    for r in _res().addressing():
        if "j2178" in r:
            assert r["j2178"] in A.J2178_CLASSES
        for c in r.get("kwp_header_candidates") or []:
            assert c in ("wake", "none") or 0 < c < 0xF0


def test_the_default_kline_scan_visits_the_common_rows_only():
    rows = _res().addressing()
    common = SC.scannable(rows, "kline")
    allr = SC.scannable(rows, "kline", scope="known")
    assert len(allr) == len(rows)
    assert 10 <= len(common) <= 20
    assert {"01", "02", "03", "08", "09", "15", "17", "19", "25"} <= {r["addr"] for r in common}
    assert all((r.get("kline") or {}).get("scan") != "known" for r in common)
    # a row that does not say counts as common, as every row did before
    assert SC.scannable([{"addr": "99"}], "kline") == [{"addr": "99"}]
    # CAN is unaffected by the scope
    assert SC.scannable(rows, "can") == SC.scannable(rows, "can", scope="known")


def test_the_generic_kwp2000_document_gives_an_unknown_module_defaults():
    res = _res()
    ident = D.Identity(addr="5C", protocol="kwp2000")
    m = res.module(ident)
    assert m["kwp"]["sessions"] == [0x89, 0x81, 0x85]
    assert m["source"] == "convention"
    assert not (m.get("variants") or {})             # no variant is claimed for an unknown module
    # a module with its own document still gets its own variants (the engine)
    eng = res.module(D.Identity(addr="01", protocol="kwp2000"))
    assert eng["variants"]["coding"] == "record_9a"
    assert eng["kwp"]["header"] == 0x10


def test_schema_checks_the_new_fields():
    base = {"kind": "addressing", "modules": [{"addr": "03", "name": "x"}]}

    def errs(**fields):
        body = {"kind": "addressing", "modules": [dict(base["modules"][0], **fields)]}
        return [m for m in schema.check_doc(body, "t") if not m.startswith("?")]

    assert errs(j2178="brakes", kwp_header_candidates=[0x28, "wake", "none", "0x29"],
                kwp_header_by_keyword={2031: 0x10, "2027": "wake"},
                kline={"address": 3, "scan": "known", "parity": "even", "init": "auto", "baud": 4800}) == []
    assert errs(j2178="brakez")
    assert errs(kwp_header_candidates=[0xF1])
    assert errs(kwp_header_candidates=["bogus"])
    assert errs(kwp_header_by_keyword={"x": 0x10})
    assert errs(kline={"address": 3, "scan": "never"})
    assert errs(kline={"address": 3, "parity": "mark"})
    assert errs(kwp_source="rumour") and errs(kwp_source="community") == []
    assert errs(kwp_profile={"header": "none", "session": 0x89, "keyword": 2027, "parity": "even", "init": "fast",
                             "ident": "1a94", "dtc": "13", "caps": {"local_ids": [1]}}) == []
    assert errs(kwp_profile={"header": "wake"}) and errs(kwp_profile={"parity": "mark"}) and errs(kwp_profile={"init": "x"})
    assert errs(kwp_profile={"session": "zz"})


def test_full_range_rows_and_the_scan_estimate():
    table = _res().addressing()
    rows = SC.full_range_rows(table)
    assert [r["addr"] for r in rows] == ["%02X" % n for n in range(0x80)]
    by = {r["addr"]: r for r in table}
    assert rows[0x03] is by["03"]                              # the table's own row where it has one
    assert rows[0x5A]["name"] == "Module 5A" and rows[0x5A]["kline"]["address"] == 0x5A
    assert len(SC.scannable(rows, "kline")) == 0x80 - len([a for a, r in by.items()
                                                           if r["kline"].get("scan") == "known"])
    assert len(SC.scannable(rows, "kline", scope="known")) == 0x80
    assert SC.estimate_kline_seconds(16) == 16 * SC.KLINE_ABSENT_S
    assert SC.estimate_text(75) == "about 1 min 15 s" and SC.estimate_text(300) == "about 5 min"
    assert SC.estimate_text(20) == "about 20 s" and SC.estimate_text(2) == "about 5 s"
