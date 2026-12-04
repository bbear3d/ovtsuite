# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""VDO cluster EEPROM: the format-defined layout anchors.

Base-app knowledge (no definitions): the physical layouts, the checksum each
cluster enforces, the immobilizer-ID field, the patch-module header and the
ROM version encoding. Enough to say "this 2 KB file is a VWK503-layout VDO
cluster EEPROM", and for the flasher to refuse a file it must not write, with
the VDO module absent. Naming the exact ROM family and building parameters is
the VDO module's job (:mod:`ovtsuite.vdo.identify`,
:mod:`ovtsuite.vdo.defs`).

Two kinds of layout are told apart in two different ways:

* the **ROM-ID layouts** (the older 512 / 1024 / 1280-byte clusters, often
  read as 2 KB, and the PQ24 / T5 generation) store their own part number and
  ROM ID as text at fixed addresses -- both must be there (the first 919
  Passat build has only the ROM ID, in a form no other layout uses);
* the **Mk4 layouts** (VWK501 / VWK503) are known by the gauge checksum and the
  immobilizer-ID field.
"""

import re
from dataclasses import dataclass
from typing import Optional

#: What the Audi 8D / 8L / 8Z / 4B clusters (internally the "C5" family and
#: layout: see :func:`is_c5_cluster`) are called wherever the app names them.
#: The one place the name is spelled; the help pages carry it as text.
AUDI_CLUSTER_NAME = "Audi 8D / 8L / 8Z / 4B cluster (VDO)"

#: The size of the Mk4-era and C5 EEPROMs; the older layouts are smaller (see
#: each layout's ``sizes``).
EEPROM_SIZE = 2048

# A ROM ID: chassis code, V (D on Audi, X on a pre-series unit), two digits --
# "A4V09", "B5D02", "T5X50".
_CAR_ROM = rb"[ABSTM]\d[VDX]\d\d"
# "1J0920821" + a digit: a full part number as the 1 KB and larger clusters
# store it.
_PART = rb"\d[A-Z]\d{7}"
# "1J0861E " -- the 512-byte clusters leave the "919" / "920" digits short.
_SHORT_PART = rb"\d[A-Z]\d{4}[A-Z ]{2}"

#: The physical layouts, keyed by layout name: where the format-defined
#: anchors live. ``checksum`` = (checksum byte, [(region, length), ...]);
#: ``sizes`` the image sizes that layout comes in (the EEPROM's own, plus
#: 2048 where a 2 KB read of it is common); ``ident`` the text anchors
#: ``(address, length, pattern)`` of a ROM-ID layout; ``speedo`` the
#: speedometer map's first row ``(address, points)``.
LAYOUTS = {
    "VWK501": {"checksum": (0x14E, ((0x14F, 8), (0x220, 0x20))),
               "immo_id": 0xA2, "patch": 0x4F4, "sizes": (2048,),
               "speedo": (0x220, 8)},
    "VWK503": {"checksum": (0x190, ((0x191, 8), (0x258, 0x20))),
               "immo_id": 0xE0, "patch": 0x4F6, "sizes": (2048,),
               "speedo": (0x258, 8)},
    # Polo 9N / Fabia / Ibiza 6L (PQ24) and Transporter T5: the immobilizer
    # block sits where VWK503's does, almost everything else somewhere else
    "PQ24": {"checksum": (0x1CA, ((0x1CB, 8), (0x28E, 0x20))),
             "immo_id": 0xE0, "patch": None, "sizes": (2048,),
             "ident": ((0x192, 9, _PART), (0x19E, 5, _CAR_ROM))},
    # immobilizer 2 Mk4 / B5 / T4 / Sharan: VWK501's gauge map with its own
    # identity block
    "VAT500": {"checksum": (0x14E, ((0x14F, 8), (0x220, 0x20))),
               "immo_id": 0x90, "patch": None, "sizes": (1280, 2048),
               "ident": ((0x11C, 9, _PART), (0x128, 5, _CAR_ROM))},
    # 1 KB immobilizer 2 clusters
    "V599": {"checksum": (0x12A, ((0x12B, 5), (0x1C4, 0x20))),
             "immo_id": 0xAC, "immo_stride": 16, "patch": None,
             "sizes": (1024, 2048),
             "ident": ((0x9A, 9, _PART), (0xA6, 5, _CAR_ROM))},
    # 512-byte "919" clusters: two K-value slots, or four on the other builds
    "VW919": {"checksum": (0x90, ((0x91, 5), (0x9A, 0x20))),
              "immo_id": None, "patch": None, "sizes": (512,),
              "ident": ((0x184, 8, _SHORT_PART), (0x18C, 5, _CAR_ROM))},
    "VW919G1": {"checksum": (0x90, ((0x91, 9), (0x9A, 0x20))),
                "immo_id": None, "patch": None, "sizes": (512,),
                "ident": ((0x184, 8, _SHORT_PART), (0x18C, 5, _CAR_ROM))},
    # the first 919 Passat clusters ("B5VDOV11")
    "VW919IMMO1": {"checksum": (0x91, ((0x88, 8), (0xFE, 0x10))),
                   "immo_id": None, "patch": None, "sizes": (512, 2048),
                   "ident": ((0x1A4, 8, rb"[ABSTM]\dVDOV\d\d"),)},
    # Seat Ibiza / Cordoba 6K
    "VDO6K": {"checksum": (0xA4, ((0xA5, 5), (0x124, 0x20))),
              "immo_id": None, "patch": None, "sizes": (512,),
              "ident": ((0x1E8, 8, _SHORT_PART), (0x1F0, 5, rb"\d[A-Z]V\d\d"))},
}

#: Every size an image of some layout can have.
SIZES = tuple(sorted({n for a in LAYOUTS.values() for n in a["sizes"]}))

#: The EEPROM each layout's cluster carries: what the flasher writes. A longer
#: image of a smaller layout (a 2 KB read of a 1 KB cluster) is written up to
#: this length only -- past the end of a serial EEPROM an address can wrap
#: round onto its start.
CLUSTER_SIZE = {lay: min(a["sizes"]) for lay, a in LAYOUTS.items()}
CLUSTER_SIZE["C5"] = EEPROM_SIZE

#: ROM versions (the cluster's ReadSoftwareVersion reply) whose EEPROM size is
#: known from the name alone. Any other cluster is asked through its own
#: EEPROM (:func:`layout_of_head`).
_VERSION_SIZES = (
    (("VAT500",), 1280),
    (("V599", "S599"), 1024),
    (("VWK501", "VWK502", "VWK503", "VMMJ08", "VQMJ07", "KB5M07", "K5MJ07"),
     EEPROM_SIZE),
)

#: How much of a cluster's EEPROM :func:`layout_of_head` needs: every layout's
#: text anchors lie inside it, and the smallest EEPROM is this big.
HEAD_SIZE = 512


def size_of_version(version: str) -> Optional[int]:
    """The EEPROM size ROM ``version`` ("V599HLA  01.00") implies, or None."""
    for names, size in _VERSION_SIZES:
        if (version or "").startswith(names):
            return size
    return None

#: The immobilizer ID's own format: two letters, Z, digit, Z, 0, letter,
#: seven digits -- e.g. VWZ7Z0X0000001 (same pattern kw1281test keys its
#: EEPROM-format detection on).
IMMO_ID_RE = re.compile(rb"[A-Z]{2}Z\dZ0[A-Z]\d{7}")
#: Characters a virgin / blanked immobilizer ID is filled with.
_BLANK_IMMO = (b"X" * 14, b"\xFF" * 14, b"\x00" * 14, b"%" * 14)
#: An ID that was never programmed: the maker's prefix, the rest erased
#: (seen on T4 and Sharan clusters).
_UNSET_IMMO_RE = re.compile(rb"[A-Z]{2}Z\dZ0\xFF{8}")

#: Vehicle-family nibble -> chassis (confirmed on 20 samples; Skoda from the
#: K-value table documentation). These are
#: the families the VWK501/503 (Mk4-layout) clusters are configured for:
#: Golf/Jetta/Bora (the VW "A4" platform, 0x0), Passat B5 (0x1 / 0xA) and
#: Skoda. "A4" here is the VW Mk4 platform, NOT the Audi A4 (B5-platform Audi,
#: which carries C5-family cluster hardware: see :data:`C5_IMMO_ADDR` and
#: :func:`is_c5_cluster`), so nothing in this table is an Audi chassis. The
#: "B5" key is what the definitions' ``options_by_chassis`` is keyed on.
CHASSIS = {0x0: "Golf/Jetta (A4 platform)", 0x1: "B5", 0xA: "B5",
           0x5: "Skoda", 0xB: "Skoda"}

#: Audi C5-family cluster (4B0920/4Z7920/8D0920/8Z0920): an older, structurally
#: different EEPROM this base app does not have a full layout for (no checksum
#: formula, no patch header). Identified instead the same way the module-plan
#: private reference data anchors it and the way Tester.cs's own redundant
#: SKC check does: three identical 14-byte copies of the immobilizer-ID
#: pattern, verified against a real cluster's dump (owner's own bench unit,
#: 2026-11-15) -- at 0x726, 0x734, 0x742, not the Mk4 layouts' single field.
C5_IMMO_ADDR = 0x726
C5_IMMO_STRIDE = 14
C5_IMMO_COPIES = 3
#: ... or, with no immobilizer fitted (or a damaged copy), by its own text: the
#: part number short of its "920" at 0x718 ("8D0980R "), with the car type /
#: ROM at 0x720.
_C5_PART_RE = re.compile(rb"(4B0|4Z7|8D0|8L0|8Z0)\d{3}[A-Z ]{2}")
_C5_CAR_RE = re.compile(rb"[A-Z][A-Z0-9]D\d\d")


def checksum_ok(data: bytes, layout: str) -> bool:
    addr, regions = LAYOUTS[layout]["checksum"]
    s = data[addr] + sum(sum(data[a:a + n]) for a, n in regions)
    return (s & 0xFF) == 0xFF


def _immo_copy(data: bytes, layout: str, i: int) -> bytes:
    a = LAYOUTS[layout]["immo_id"] + i * LAYOUTS[layout].get("immo_stride", 14)
    return bytes(data[a:a + 14])


def immo_id_ok(data: bytes, layout: str) -> bool:
    """Is the layout's immobilizer-ID field one a cluster would carry: an ID,
    a blank, or a never-programmed one? A damaged first copy is forgiven when
    another of the three copies is an ID. False for a layout without the
    field."""
    if LAYOUTS[layout]["immo_id"] is None:
        return False
    first = _immo_copy(data, layout, 0)
    if (IMMO_ID_RE.fullmatch(first) or first in _BLANK_IMMO
            or _UNSET_IMMO_RE.fullmatch(first)):
        return True
    return any(IMMO_ID_RE.fullmatch(_immo_copy(data, layout, i))
               for i in (1, 2))


def _anchors_ok(data: bytes, layout: str) -> bool:
    anchors = LAYOUTS[layout].get("ident")
    return bool(anchors) and all(
        re.fullmatch(pat, bytes(data[a:a + n])) for a, n, pat in anchors)


def ident_ok(data: bytes, layout: str) -> bool:
    """A ROM-ID layout's text anchors are all present in an image of one of
    its sizes (False for a layout that has no anchors)."""
    return len(data) in LAYOUTS[layout]["sizes"] and _anchors_ok(data, layout)


def _speedo_plausible(data: bytes, layout: str) -> bool:
    """The speedometer map's speed points never fall -- true of a real one,
    and not of whatever another cluster keeps at that address."""
    a, n = LAYOUTS[layout]["speedo"]
    row = [data[a + 2 * i] | data[a + 2 * i + 1] << 8 for i in range(n)]
    return all(x <= y for x, y in zip(row, row[1:]))


def _variant_919(data: bytes) -> str:
    """Two or four K-value slots. The checksum says which; when an edit broke
    it, the fourth word does (a K-value is in the thousands, what the two-slot
    build keeps there is not)."""
    ok = [lay for lay in ("VW919", "VW919G1") if checksum_ok(data, lay)]
    if len(ok) == 1:
        return ok[0]
    return "VW919G1" if (data[0x98] | data[0x99] << 8) >= 1000 else "VW919"


def _rom_id_layout(data: bytes, matches=ident_ok) -> Optional[str]:
    """The ROM-ID layout ``data`` names itself as, or None."""
    hits = [lay for lay in ("VW919IMMO1", "VDO6K", "PQ24", "V599", "VW919")
            if matches(data, lay)]
    if len(hits) == 1:
        return _variant_919(data) if hits[0] == "VW919" else hits[0]
    # VAT500 shares VWK501's addresses and text anchors; what sets it apart is
    # its immobilizer ID at 0x90 (the first two copies) and none at VWK501's.
    if (matches(data, "VAT500")
            and not IMMO_ID_RE.fullmatch(_immo_copy(data, "VWK501", 0))):
        copies = [_immo_copy(data, "VAT500", i) for i in range(2)]
        if all(IMMO_ID_RE.fullmatch(c) or _UNSET_IMMO_RE.fullmatch(c)
               for c in copies):
            return "VAT500"
    return None


def c5_part_number(data: bytes) -> str:
    """A C5 cluster's full part number ("4B0920981P"), from the text it keeps
    at 0x718 without the "920" ("4B0981P "); "" when there is none."""
    text = bytes(data[0x718:0x720])
    if len(text) != 8 or not _C5_PART_RE.fullmatch(text):
        return ""
    text = text.decode("latin-1").rstrip()
    return text[:3] + "920" + text[3:]


def clean_ident(text: str) -> str:
    """A cluster identification string without the KW1281 flag bits that
    reads saved before they were stripped still carry on a character."""
    return "".join(chr(ord(c) & 0x7F) for c in text or "")


def is_c5_cluster(data: bytes) -> bool:
    """True when ``data`` carries a C5-family cluster's triple-redundant
    immobilizer-ID pattern (0x726/0x734/0x742: all three copies equal AND a
    well-formed immobilizer ID), or its own part number at 0x718 together with
    either the car type at 0x720 or two agreeing immobilizer copies. Unlike the Mk4 layouts' single field, the blanked-pattern sentinels
    are NOT accepted for the immobilizer test -- they would make an all-0xFF /
    0x00 blob of the right size (no cluster EEPROM at all) match every time
    (three equal copies of anything blank), exactly what :func:`detect`
    promises never to do."""
    if len(data) != EEPROM_SIZE:
        return False
    copies = [bytes(data[C5_IMMO_ADDR + i * C5_IMMO_STRIDE:
                         C5_IMMO_ADDR + i * C5_IMMO_STRIDE + 14])
              for i in range(C5_IMMO_COPIES)]
    if len(set(copies)) == 1 and IMMO_ID_RE.fullmatch(copies[0]):
        return True
    return bool(_C5_PART_RE.fullmatch(bytes(data[0x718:0x720]))
                and (_C5_CAR_RE.fullmatch(bytes(data[0x720:0x725]))
                     or (copies[1] == copies[2]
                         and IMMO_ID_RE.fullmatch(copies[1]))))


def layout_of(data: bytes) -> Optional[str]:
    """The physical layout, or None when ``data`` is not a cluster EEPROM.

    A ROM-ID layout is whatever the EEPROM's own part-number and ROM-ID text
    says (:data:`LAYOUTS`, ``ident``). A Mk4 layout needs BOTH of its anchors
    (checksum valid, immobilizer-ID field well-formed). When an edit has
    broken the checksum, the immobilizer ID and a plausible speedometer map
    decide -- but only if exactly one layout has them, so a file that matches
    neither cleanly is never claimed (saving it would "correct" a byte that
    was never a checksum). A C5-family cluster (:func:`is_c5_cluster`) is
    reported as ``"C5"`` -- not a key in :data:`LAYOUTS`, since this base app
    has no checksum formula or patch-header address for it."""
    if len(data) not in SIZES:
        return None
    found = _rom_id_layout(data)
    if found:
        return found
    if len(data) != EEPROM_SIZE:
        return None
    mk4 = ("VWK501", "VWK503")
    full = [lay for lay in mk4
            if checksum_ok(data, lay) and immo_id_ok(data, lay)]
    if len(full) == 1:
        return full[0]
    if full:
        return None
    immo = [lay for lay in mk4
            if (IMMO_ID_RE.fullmatch(_immo_copy(data, lay, 0))
                or _UNSET_IMMO_RE.fullmatch(_immo_copy(data, lay, 0)))
            and _speedo_plausible(data, lay)]
    if len(immo) == 1:
        return immo[0]
    if is_c5_cluster(data):
        return "C5"
    return None


def layout_of_head(head: bytes) -> Optional[str]:
    """The layout a cluster's first :data:`HEAD_SIZE` bytes name, or None.

    For the flasher, which has to know how big a cluster's EEPROM is before it
    reads past this or writes to it: :func:`layout_of` needs the whole image.
    The Mk4 layouts' checksum reaches past the head, so they are known here by
    their immobilizer ID alone. A C5 cluster is known from its ident and never
    asked."""
    head = bytes(head)
    if len(head) < HEAD_SIZE:
        return None
    found = _rom_id_layout(head, _anchors_ok)
    if found:
        return found
    mk4 = [lay for lay in ("VWK501", "VWK503")
           if IMMO_ID_RE.fullmatch(_immo_copy(head, lay, 0))
           or _UNSET_IMMO_RE.fullmatch(_immo_copy(head, lay, 0))]
    return mk4[0] if len(mk4) == 1 else None


# ---------------------------------------------------------------- ROM versions
def rom_bytes(version: str) -> Optional[bytes]:
    """'VWK501MH 01.10' -> b'VWK501MH' + bytes([0x10, 0x01]) (the 10 bytes the
    cluster's ReadSoftwareVersion returns: 8 ASCII, then minor, then major --
    the sticker prints them major.minor)."""
    m = re.fullmatch(r"(.{8}) ([0-9A-Fa-f]{2})\.([0-9A-Fa-f]{2})", version or "")
    if not m:
        return None
    return m.group(1).encode("latin-1") + bytes([int(m.group(3), 16),
                                                 int(m.group(2), 16)])


def version_string(raw: bytes) -> str:
    """The inverse of :func:`rom_bytes`, for a 10-byte version block."""
    raw = bytes(raw)
    if len(raw) != 10:
        return " ".join("$%02X" % b for b in raw)
    return "%s %02X.%02X" % (raw[:8].decode("latin-1"), raw[9], raw[8])


def header_rom_match(h4: int, h5: int, version: str) -> bool:
    """Does patch header (H4, H5) target ROM ``version``? PatchModule.md."""
    rb = rom_bytes(version)
    if rb is None or h4 != rb[8]:
        return False
    if not h5 & 0x80:
        return h5 == rb[9]
    return h5 == ((sum(rb[:8]) + rb[9]) & 0xFF) | 0x80


@dataclass
class PatchHeader:
    address: int
    h: bytes                  # H0..H5
    code_len: int
    data_len: int
    valid: bool               # H0 verifies and the sizes obey the rules
    computed_h0: int

    @property
    def body_end(self) -> int:
        return self.address + 6 + self.code_len + self.data_len


def patch_checksum(block: bytes) -> int:
    """H0 for a patch block (header + code + data): the byte sum of H1 (low 7
    bits), H2..H5 and the body; complemented when it would equal H1's low 7
    bits (so an empty/erased header can never verify). PatchModule.md;
    verified on every sample and every published needle-sweep patch."""
    h1 = block[1] & 0x7F
    n = (block[2] | (block[3] << 8)) + h1
    s = (h1 + sum(block[2:6]) + sum(block[6:6 + n])) & 0xFF
    return (~s) & 0xFF if s == h1 else s


def patch_header(data: bytes, address: Optional[int],
                 end: int = 0x7E0) -> Optional[PatchHeader]:
    """The patch-module header at ``address``, or None when there is none
    (erased: H0 == H1, the module's own "no patch" test, or sizes that cannot
    fit). ``valid`` means the cluster would load it."""
    if address is None or address + 6 > len(data):
        return None
    h = bytes(data[address:address + 6])
    if h[0] == h[1]:
        return None
    data_len = h[1] & 0x7F
    code_len = h[2] | (h[3] << 8)
    if address + 6 + code_len + data_len > end:
        return None
    total = code_len + data_len
    rules = (total > 0 and total % 2 == 0 and data_len > 3
             and data_len % 4 == 2)
    computed = patch_checksum(bytes(data[address:end]))
    return PatchHeader(address=address, h=h, code_len=code_len,
                       data_len=data_len, valid=rules and computed == h[0],
                       computed_h0=computed)


def detect(data) -> bool:
    """True when ``data`` is a supported VDO cluster EEPROM (one of
    :data:`SIZES`, with one layout's structural anchors present). Never claims
    anything else: every other platform's image is far larger, and an ECU's
    own small EEPROM carries none of the anchors."""
    if data is None or len(data) not in SIZES:
        return False
    return layout_of(bytes(data)) is not None


# ---------------------------------------------------------------- byte order
def swap16(data: bytes) -> bytes:
    """``data`` with the two bytes of every 16-bit word exchanged, as a 16-bit
    bench/EEPROM reader can save a cluster's dump (the chip is read two bytes
    at a time; some readers give the high byte first, others the low one)."""
    out = bytearray(len(data))
    out[0::2], out[1::2] = data[1::2], data[0::2]
    return bytes(out)


def byte_swapped(data: bytes) -> bool:
    """True when ``data`` is a VDO cluster EEPROM read with every 16-bit
    word's two bytes exchanged: it is not itself a recognised layout, but
    swapping it gives one. Checked on every VDO reference image this app
    carries (322, every known layout): none is ever recognised both ways
    round, so this never second-guesses a file that already opens fine."""
    data = bytes(data)
    if len(data) not in SIZES or layout_of(data) is not None:
        return False
    return layout_of(swap16(data)) is not None
