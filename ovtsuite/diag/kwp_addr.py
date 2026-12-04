# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Where a KWP2000 module is asked: the J2178 address classes, the key-byte
decoder and the header-candidate order (pure functions, no I/O).

Three address namespaces meet on a K-line and must never be mixed up:

* the VAG diagnostic address -- the 5-baud address (01 engine, 03 ABS, ...);
* the header **target** byte of the ISO 14230 frame, which is the 5-baud
  address for some modules (EDC15, the Bosch RB cluster), a SAE J2178-1
  physical address for others (EDC16 0x10, MK60 ABS 0x28, the Aisin 09D
  transmission 0x1A) and absent for a module that takes an address-less
  header;
* the J2178-1 physical address *class* the target may come from.

The numbers are not related by arithmetic: VAG address 0x28 is the rear
climate unit, J2178 0x28 is the brake controller. So a header is looked up
(table, learned, keyword table), never computed from the 5-baud address.

What the module's **key bytes** carry (KWP2000 Data Link Layer Recommended
Practice v1.5, Table 5.1.5.1.2; ISO 14230-2) is the header *form* it takes,
the length modes and the timing set -- never an address. The low seven bits
of key byte 1 (``kb1 & 0x7F``)::

    bits 1..0   length: 01 in the format byte, 10 extra length byte, 11 both
    bits 3..2   header: 01 format byte only (no address bytes),
                        10 target + source, 11 both
    bits 5..4   timing: 10 normal, 01 extended      (bit 6 always set)

and key byte 2 is 0x8F for the whole family (``keyword = 15 * 128 + kb1``).
That gives exactly the 18 keywords 2005-2007, 2009-2011, 2013-2015,
2021-2023, 2025-2027 and 2029-2031; anything else (1281, the 0x2000 the
J2534 and fast-init paths floor an unreadable keyword to, 2000, a device that
did not surface the key bytes) is *unknown* and decodes to "no restriction".

The observed headers the data records -- EDC16 (5-baud 0x01, KW 2031) asked at
0x10, EDC15 in KWP2000 mode (KW 2027) at its own 0x01, an MK60 ABS woken at 0x03
asked at 0x28, the Bosch RB cluster at its own 0x17 -- are from kw1281test
(MIT, Copyright (c) 2021 Greg Menounos and the kw1281test contributors,
Kwp2000Addressing.cs and PR 225); the Aisin 09D's 0x1A is from this suite's bench.

The J2178-1 class ranges are from the same Recommended Practice
(Appendix B, Table B.1); the individual J2178-1 sub-address assignments are
not public, so only the classes are known. Which class a given VAG module
belongs to is an inference from its function, and the candidate order built
here is a prior for the probe, not a fact: only a successful probe may
record a header.
"""
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .defs import as_int

# ----------------------------------------------------------------- J2178 classes
#: J2178-1 physical address ranges, inclusive (Recommended Practice App. B).
#: The names are the ones the address table's ``j2178`` field uses.
J2178_CLASSES: Dict[str, Tuple[int, int]] = {
    "powertrain": (0x00, 0x0F),       # integration / manufacturer expansion
    "engine": (0x10, 0x17),
    "transmission": (0x18, 0x1F),
    "chassis": (0x20, 0x27),          # integration / manufacturer expansion
    "brakes": (0x28, 0x2F),
    "steering": (0x30, 0x37),
    "suspension": (0x38, 0x3F),
    "body": (0x40, 0x57),             # integration / manufacturer expansion
    "restraints": (0x58, 0x5F),
    "driver_info": (0x60, 0x6F),      # driver information / displays
    "lighting": (0x70, 0x7F),
    "audio": (0x80, 0x8F),            # entertainment / audio
    "personal_comm": (0x90, 0x97),
    "climate": (0x98, 0x9F),          # HVAC
    "convenience": (0xA0, 0xBF),      # doors, seats, windows
    "security": (0xC0, 0xC7),
    "future": (0xC8, 0xCF),
    "manufacturer": (0xD0, 0xEF),
}
#: how a class is named where a person reads it (the module picker's groups)
CLASS_TITLES: Dict[str, str] = {
    "powertrain": "Powertrain", "engine": "Engine", "transmission": "Transmission",
    "chassis": "Chassis", "brakes": "Brakes", "steering": "Steering", "suspension": "Suspension",
    "body": "Body and gateway", "restraints": "Restraints", "driver_info": "Driver information",
    "lighting": "Lighting", "audio": "Audio and entertainment", "personal_comm": "Telephone and voice",
    "climate": "Climate", "convenience": "Doors, seats and comfort", "security": "Security",
    "future": "Other", "manufacturer": "Other",
}
#: the order the picker lists them in (the J2178 order, then what has no class)
CLASS_ORDER = tuple(J2178_CLASSES)


def class_title(name: Optional[str]) -> str:
    """The group heading for a row's ``j2178`` class; ``Other`` when it has none."""
    return CLASS_TITLES.get(str(name or "").lower(), "Other")


#: tester / diagnostic tools (F0-FD), all nodes (FE), null (FF): never a module
TESTER_MIN = 0xF0


def class_of(address: int) -> Optional[str]:
    """The J2178 class a physical address falls in, None for the tester range."""
    for name, (lo, hi) in J2178_CLASSES.items():
        if lo <= address <= hi:
            return name
    return None


def range_of(name: Optional[str], classes: Optional[Dict[str, Tuple[int, int]]] = None) -> List[int]:
    """The addresses of a class a module may answer at, ascending. Address 0 and
    the tester range are never targets. An unknown class is an empty list."""
    table = classes if classes is not None else J2178_CLASSES
    rng = table.get(str(name or "").lower())
    if not rng:
        return []
    lo, hi = rng
    return [a for a in range(int(lo), int(hi) + 1) if 0 < a < TESTER_MIN]


# ------------------------------------------------------------------ key bytes
LENGTH_FORMAT, LENGTH_EXTRA, LENGTH_BOTH = 1, 2, 3
HEADER_NONE, HEADER_ADDRESSED, HEADER_BOTH = 1, 2, 3


@dataclass(frozen=True)
class KeywordCaps:
    """What a keyword says about the header forms and timing a module takes.
    ``known`` is False for anything outside the 18 table values, in which case
    nothing is restricted."""
    keyword: int
    known: bool = False
    length_mode: int = 0                    # LENGTH_*, 0 unknown
    header: int = 0                         # HEADER_*, 0 unknown
    extended_timing: Optional[bool] = None

    @property
    def allows_addressless(self) -> bool:
        return self.header in (0, HEADER_NONE, HEADER_BOTH)

    @property
    def allows_addressed(self) -> bool:
        return self.header in (0, HEADER_ADDRESSED, HEADER_BOTH)

    def describe(self) -> str:
        if not self.known:
            return "KW %d: header form not stated" % self.keyword
        form = {HEADER_NONE: "no address bytes", HEADER_ADDRESSED: "target+source header",
                HEADER_BOTH: "either header form"}[self.header]
        ln = {LENGTH_FORMAT: "length in format byte", LENGTH_EXTRA: "extra length byte",
              LENGTH_BOTH: "either length form"}[self.length_mode]
        return "KW %d: %s, %s, %s timing" % (self.keyword, form, ln,
                                             "extended" if self.extended_timing else "normal")


def _table_keywords() -> Dict[int, Tuple[int, int, bool]]:
    out = {}
    for normal in (False, True):
        for header in (HEADER_NONE, HEADER_ADDRESSED, HEADER_BOTH):
            for length in (LENGTH_FORMAT, LENGTH_EXTRA, LENGTH_BOTH):
                low = 0x40 | (0x20 if normal else 0x10) | (header << 2) | length
                out[15 * 128 + low] = (length, header, not normal)
    return out


_KEYWORDS = _table_keywords()
#: the 18 keywords of Table 5.1.5.1.2, ascending
TABLE_KEYWORDS: Tuple[int, ...] = tuple(sorted(_KEYWORDS))


def keyword_of(kb1: int, kb2: int) -> int:
    """The keyword integer from two raw key bytes (parity bit 7 ignored)."""
    return ((int(kb2) & 0x7F) << 7) | (int(kb1) & 0x7F)


def decode_keyword(keyword: Optional[int]) -> KeywordCaps:
    """Decode a keyword integer (``version`` as the links return it). Unknown for
    None, 1281 (KW1281), the 0x2000 floor and everything else not in the table."""
    if keyword is None:
        return KeywordCaps(0)
    try:
        v = int(keyword)
    except (TypeError, ValueError):
        return KeywordCaps(0)
    hit = _KEYWORDS.get(v)
    if hit is None:
        return KeywordCaps(v)
    length, header, extended = hit
    return KeywordCaps(v, True, length, header, extended)


def decode_keybytes(kb1: int, kb2: int) -> KeywordCaps:
    return decode_keyword(keyword_of(kb1, kb2))


# ------------------------------------------------------------- header candidates
#: a candidate is None (a header with no address bytes) or a target address
Candidate = Optional[int]

_WAKE = "wake"
_NONE = "none"


def _norm_header(v: Any, wake: Optional[int]) -> Tuple[bool, Candidate]:
    """One table entry -> (valid, candidate). Accepts an int / hex string, the
    words ``wake`` (the 5-baud address) and ``none`` (no address bytes)."""
    if v is None:
        return True, None
    if isinstance(v, str):
        s = v.strip().lower()
        if s == _NONE:
            return True, None
        if s == _WAKE:
            return (wake is not None), wake
    n = as_int(v, None)
    if n is None or not 0 < n < TESTER_MIN:
        return False, None
    return True, int(n)


def _own_address(addr: Any) -> Optional[int]:
    """A row's ``addr`` (two hex digits as text, or an int) as the VAG address."""
    if isinstance(addr, bool):
        return None
    if isinstance(addr, int):
        return addr
    try:
        return int(str(addr).strip(), 16)
    except ValueError:
        return None


def header_by_keyword(row: Dict[str, Any], keyword: Optional[int], wake: Optional[int] = None) -> Candidate:
    """The header a row records for the keyword the module reported (the
    verified ``(5-baud address, keyword)`` pairs, e.g. 2031 -> 0x10 for the
    EDC16 and 2027 -> 0x01 for the EDC15); ``False`` when there is none.
    ``None`` is a recorded address-less header."""
    table = (row or {}).get("kwp_header_by_keyword")
    if keyword is None or not isinstance(table, dict):
        return False
    for k, v in table.items():
        if as_int(k, None) == int(keyword):
            ok, cand = _norm_header(v, wake)
            return cand if ok else False
    return False


def build_candidates(row: Optional[Dict[str, Any]], keyword: Optional[int] = None,
                     wake: Optional[int] = None, profile: Optional[Dict[str, Any]] = None,
                     classes: Optional[Dict[str, Tuple[int, int]]] = None,
                     strict: bool = False, legacy: bool = True) -> List[Tuple[Candidate, str]]:
    """The header forms to try for a module, in probe order, with why each is
    there: ``[(candidate, reason), ...]``.

    Order: the learned header (``profile["header"]``), the row's header for the
    keyword the module reported, the row's confirmed ``kwp_header``, the row's
    ordered ``kwp_header_candidates``, the address-less form, the 5-baud address
    as target (the standard allows it), the rest of the module's J2178 class
    (``row["j2178"]``), then the old guesses (the address times 16, the engine's
    0x10). Duplicates keep their first place; address 0 and the tester range are
    never targets.

    The keyword chooses the *form*: a form it does not allow is moved to the end
    rather than dropped (``strict`` drops it). Demoting is the default because a
    module may answer a form its keyword does not state (the Aisin 09D answered
    an address-less header), and a wrong exclusion would make it unreachable.
    """
    row = row or {}
    kline = row.get("kline") or {}
    if wake is None:
        wake = as_int(kline.get("address"), None)
    own = _own_address(row.get("addr"))
    caps = decode_keyword(keyword)
    out: List[Tuple[Candidate, str]] = []
    seen = set()

    def add(cand: Candidate, why: str):
        if cand is not None and not 0 < cand < TESTER_MIN:
            return
        if cand in seen:
            return
        seen.add(cand)
        out.append((cand, why))

    prof = profile or {}
    if "header" in prof:
        ok, c = _norm_header(prof["header"], wake)
        if ok:
            add(c, "learned")
    kc = header_by_keyword(row, keyword, wake)
    if kc is not False:
        add(kc, "table for KW %s" % keyword)
    if row.get("kwp_header") is not None:
        ok, c = _norm_header(row["kwp_header"], wake)
        if ok:
            add(c, "table")
    for v in row.get("kwp_header_candidates") or []:
        ok, c = _norm_header(v, wake)
        if ok:
            add(c, "table candidate")
    add(None, "no address bytes")
    if wake is not None:
        add(wake, "5-baud address")
    for a in range_of(row.get("j2178"), classes):
        add(a, "J2178 %s" % row.get("j2178"))
    if legacy:
        for a in (wake, own):
            if a is not None:
                add((a << 4) & 0xFF, "address x 16")
        add(0x10, "engine")

    if caps.known and caps.header:
        keep = [(c, w) for c, w in out if (caps.allows_addressless if c is None else caps.allows_addressed)]
        if strict:
            out = keep
        else:
            drop = [(c, w + " (KW forbids)") for c, w in out
                    if not (caps.allows_addressless if c is None else caps.allows_addressed)]
            out = keep + drop
    return out


def candidate_list(row: Optional[Dict[str, Any]], keyword: Optional[int] = None,
                   wake: Optional[int] = None, **kw) -> List[Candidate]:
    return [c for c, _w in build_candidates(row, keyword, wake, **kw)]


def header_text(c: Candidate) -> str:
    return "no address bytes" if c is None else "0x%02X" % c


__all__ = ["J2178_CLASSES", "class_of", "range_of", "KeywordCaps", "decode_keyword", "decode_keybytes",
           "keyword_of", "TABLE_KEYWORDS", "build_candidates", "candidate_list", "header_by_keyword",
           "header_text", "HEADER_NONE", "HEADER_ADDRESSED", "HEADER_BOTH", "CLASS_TITLES", "CLASS_ORDER",
           "class_title"]
