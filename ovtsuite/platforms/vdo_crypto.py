# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The Audi C5-family cluster's EEPROM cipher.

A C5 cluster (:func:`ovtsuite.platforms.vdo.is_c5_cluster`) stores its 2 KB
EEPROM enciphered: a chip read with an EEPROM programmer (desoldered, or
over the 93C86/96C86's own pins) gives 1024 16-bit words in a different
order, each XORed, not the plain values a cable read over OBD returns. Over
OBD the cluster's own firmware does the deciphering, so nothing here is
needed for the K-line flasher's read/write path
(:mod:`ovtsuite.flash.vdo_cluster`) -- it only matters for a file read
straight off the chip.

Verified against two real clusters, each read both ways (OBD and chip),
and the C5-family reference dumps this app carries
(private reference data) -- see ``ovtsuite/vdo/help/read-write.md``'s "These
clusters encipher their EEPROM" for the user-facing side. Nothing here is
specific to any one cluster's own data: the per-cluster parameters are
recovered fresh from each file's own bytes, using structural facts true of
*every* genuine C5 EEPROM, not stored per file.

The cipher
----------
Number the 1024 words of the plain (cable-order) image ``0..1023`` (word
``i`` is cable bytes ``2*i``/``2*i+1``, big-endian). The chip stores::

    chip[addr(mask, i)] = plain[i] ^ i ^ mask.K

where ``addr(mask, i) = shuffle(mask.P, ~i & 0x3FF) ^ mask.axor`` shuffles the
10 address bits per ``mask.P`` (a permutation of the ten bit-values
``1, 2, 4, ..., 512``, self-inverse in every cluster checked) and
``mask.axor`` is a 10-bit XOR. ``mask.K`` is one byte repeated
(``0xABAB``, never a free 16-bit value), fixed per cluster. ``mask.flag``
records which way round a given chip file's own words are byte-ordered
(``0xAAAA``: big-endian, ``0x5555``: little-endian -- a reading convention
of whatever EEPROM programmer made the file, not the cluster; either is a
genuine cluster, and the flasher's own write order is unaffected).

Two regions are the exception, never covered by that formula:

* the one word at cable ``0x7F4`` (:data:`UNENCIPHERED_WORD`) sits on the
  chip unchanged (always ``0x0000`` on every cluster checked, chip and
  cable order both), just moved to its ``addr()``;
* the odometer, cable ``0x42``-``0x51`` (:data:`ODOMETER_WORDS`): its eight
  words move to their ``addr()`` too, but are XORed with a 9-byte stream
  instead (:func:`odometer_stream`). The stream goes with the cluster's mask:
  chip reads that share ``(K, axor, P)`` share it. It is not derived from the
  mask by any known formula; it is found from one chip read plus the true
  reading at that moment, either the same cluster's OBD read or just the
  mileage its dash shows (:func:`odometer_stream_for_km`). Without it a chip
  read's odometer bytes are carried through *raw*. See :func:`odometer_km`
  for what the true 16 bytes mean.

Recovering a mask
------------------
Every genuine C5 dump carries two 16-byte test/padding runs, cable
``0x760``/``0x780`` (:data:`_RAMPS`), each ``10 11 12 ... 1F``: present on
every one of 92 reference C5 dumps checked and on 0 of 183 other VDO
images, so full known plaintext. :func:`recover_mask` finds every
``(K, axor, P, flag)`` the ramps alone admit (fast: a 256-value XOR byte
and up to 9496 self-inverse 10-bit permutations, but almost every
combination fails the ramps' own XOR check before a permutation is even
tried), then narrows the candidates with two more structural facts true of
a genuine EEPROM and never of a lucky coincidence: the triple-redundant
immobilizer ID (cable ``0x726``/``0x734``/``0x742``, already in
:mod:`ovtsuite.platforms.vdo` as
:data:`ovtsuite.platforms.vdo.C5_IMMO_ADDR`) decodes to one well-formed ID,
repeated three times; and the chip's own four always-``0xFFFF`` leak words
(:data:`_LEAK_WORDS`, see below) land on ``0xFFFF`` raw. Every genuine
cluster checked resolves to exactly one mask this way; a file edited or
assembled from more than one cluster's data may not --
:func:`recover_mask` then returns every mask that passes the weaker
ramps+immobilizer test, and the caller decides.

The key leaks over OBD
-----------------------
Four cable words -- ``0x0AE``, ``0x328``, ``0x7DC``, ``0x7DE``
(:data:`_LEAK_WORDS`) -- sit on the chip as raw ``0xFFFF`` on every genuine
EEPROM (an erased/padding region, confirmed on every real chip read
checked). Reading them over OBD (where the cluster's own firmware
deciphers them) gives ``0xFFFF ^ (i // 2) ^ mask.K``: the cluster's OWN
``K``, with no raw EEPROM access at all -- :func:`leak_key` is this one
XOR, run on *any* plain/cable-order C5 image (an OBD read, or an
already-deciphered chip file). The flasher uses this before writing a
cluster (:mod:`ovtsuite.flash.vdo_cluster`): writing a file carrying a
DIFFERENT cluster's ``K`` at these four words makes the target encipher
them with its OWN ``K`` onto what should be the universal ``0xFFFF``
constant, corrupting it -- a plausible cause of a cluster refusing further
writes.
``mask.axor`` and ``mask.P`` do not leak this way (OBD never exposes a raw
chip address, full stop: by the time a cluster answers over OBD everything
is already deciphered), so a key MISMATCH is all this detects; a full mask
for a FILE (to flash to an EEPROM programmer) still needs that cluster's
own chip read, via :func:`recover_mask`. Not a theoretical gap: the two
real clusters read both ways while this was verified have two different
``axor``/``P`` alongside their two different ``K``, so ``mask.P`` genuinely
is a per-cluster property, the same as the key, not some tool-level
convention a byte order (``mask.flag``, which an EEPROM programmer DOES
vary by its own convention -- that one both real clusters happened to
share) could be mistaken for.
"""

from functools import lru_cache
from typing import Dict, List, Optional

from . import vdo as _vdo

#: Where the odometer's eight words sit in the plain/cable image (bytes).
ODOMETER_ADDR = 0x42
ODOMETER_WORDS = tuple(range(ODOMETER_ADDR // 2, ODOMETER_ADDR // 2 + 8))
#: The one word that sits on the chip unenciphered (cable word index).
UNENCIPHERED_WORD = 0x3FA
assert UNENCIPHERED_WORD * 2 == 0x7F4
#: Every word index the main cipher formula does not cover.
_EXCEPT_WORDS = frozenset(ODOMETER_WORDS) | {UNENCIPHERED_WORD}

#: The two known-plaintext test/padding runs (cable word index -> value),
#: present on every genuine C5 dump, on no other VDO layout.
_RAMPS = {0x3B0 + j: ((0x10 + 2 * j) << 8) | (0x11 + 2 * j) for j in range(8)}
_RAMPS.update({0x3C0 + j: ((0x10 + 2 * j) << 8) | (0x11 + 2 * j) for j in range(8)})

#: Cable WORD indices (not byte addresses) that sit on the chip as raw
#: 0xFFFF on every genuine EEPROM (confirmed on all 10 real chip reads this
#: app has seen) -- the pattern :func:`leak_key` reads over OBD (what the
#: flasher reads off a connected cluster, four 2-byte ReadEeprom calls, to
#: check its key against a file before writing it), and a second structural
#: check here.
LEAK_WORDS = _LEAK_WORDS = (0x0AE // 2, 0x328 // 2, 0x7DC // 2, 0x7DE // 2)


def _perm(bits: List[int], x: int) -> int:
    r = 0
    for k in range(10):
        if x >> k & 1:
            r ^= bits[k]
    return r


def _addr(mask: Dict, i: int) -> int:
    """The chip word index ``mask`` maps logical word ``i`` to."""
    return _perm(mask["P"], ~i & 0x3FF) ^ mask["axor"]


@lru_cache(maxsize=1)
def _involutions() -> List[List[int]]:
    """Every self-inverse permutation of the 10 address bits, as the 10
    powers-of-two each bit position swaps to (9496 of them). Cached: built
    once per process, shared by every :func:`recover_mask` call."""
    def rec(items):
        if not items:
            yield {}
            return
        a, rest = items[0], items[1:]
        for r in rec(rest):
            yield {a: a, **r}
        for n, b in enumerate(rest):
            for r in rec(rest[:n] + rest[n + 1:]):
                yield {a: b, b: a, **r}
    return [[1 << d[k] for k in range(10)] for d in rec(list(range(10)))]


def _words(data: bytes, order: str) -> List[int]:
    n = len(data) // 2
    if order == ">":
        return [data[2 * i] << 8 | data[2 * i + 1] for i in range(n)]
    return [data[2 * i + 1] << 8 | data[2 * i] for i in range(n)]


def _unwords(values: List[int], order: str) -> bytes:
    out = bytearray(2 * len(values))
    for i, v in enumerate(values):
        hi, lo = v >> 8 & 0xFF, v & 0xFF
        if order == ">":
            out[2 * i], out[2 * i + 1] = hi, lo
        else:
            out[2 * i], out[2 * i + 1] = lo, hi
    return bytes(out)


def decrypt(chip: bytes, mask: Dict, odometer: Optional[bytes] = None) -> bytes:
    """``chip`` (a raw 2048-byte EEPROM read) deciphered to the plain,
    cable-order image, using ``mask`` (as :func:`recover_mask` returns it).

    ``odometer`` is the cluster's true reading at the time of this chip read
    (16 cable-order bytes, cable ``0x42``-``0x51``, e.g. read over OBD from
    the SAME cluster): with it, the odometer decodes properly
    (:func:`odometer_stream`); without it, those 16 bytes come through raw
    (not the true reading -- see the module docstring)."""
    enc = _words(chip, ">" if mask["flag"] == 0xAAAA else "<")
    raw16 = bytes((enc[_addr(mask, i)] >> 8 & 0xFF, enc[_addr(mask, i)] & 0xFF)[j]
                  for i in ODOMETER_WORDS for j in (0, 1))
    stream = odometer_stream(raw16, odometer) if odometer is not None else None
    plain = [0] * 1024
    for i in range(1024):
        if i == UNENCIPHERED_WORD:
            plain[i] = enc[_addr(mask, i)]
        elif i in ODOMETER_WORDS:
            plain[i] = enc[_addr(mask, i)]          # raw, replaced below
        else:
            plain[i] = enc[_addr(mask, i)] ^ i ^ mask["K"]
    out = bytearray(_unwords(plain, ">"))
    if stream is not None:
        out[ODOMETER_ADDR:ODOMETER_ADDR + 16] = apply_odometer_stream(raw16, stream)
    return bytes(out)


def encrypt(plain: bytes, mask: Dict, odometer_raw: Optional[bytes] = None) -> bytes:
    """The inverse of :func:`decrypt`: ``plain`` (a cable-order image)
    enciphered as ``mask``'s cluster would store it on its chip.

    The odometer (cable ``0x42``-``0x51``) cannot be re-enciphered without
    this mask's odometer stream (the module docstring):
    ``odometer_raw`` supplies it directly -- the SAME cluster's own raw chip
    bytes for that block, from an earlier read of it (round-tripping a chip
    import, or the "change key" tool carrying a target cluster's own
    odometer through unchanged). Without it those 16 bytes are taken from
    ``plain`` as given (correct only if ``plain`` already holds raw,
    undecoded bytes there, as an unmodified :func:`decrypt` without
    ``odometer`` leaves them)."""
    words_ = _words(plain, ">")
    enc = [0] * 1024
    for i in range(1024):
        if i == UNENCIPHERED_WORD:
            enc[_addr(mask, i)] = words_[i]
        elif i in ODOMETER_WORDS:
            enc[_addr(mask, i)] = words_[i]          # placeholder, replaced below
        else:
            enc[_addr(mask, i)] = words_[i] ^ i ^ mask["K"]
    out = bytearray(_unwords(enc, ">" if mask["flag"] == 0xAAAA else "<"))
    if odometer_raw is not None:
        for n, i in enumerate(ODOMETER_WORDS):
            a = _addr(mask, i)
            v = (odometer_raw[2 * n] << 8) | odometer_raw[2 * n + 1]
            hi, lo = v >> 8 & 0xFF, v & 0xFF
            order = ">" if mask["flag"] == 0xAAAA else "<"
            out[2 * a:2 * a + 2] = bytes((hi, lo) if order == ">" else (lo, hi))
    return bytes(out)


# ------------------------------------------------------------------ odometer
def odometer_stream(chip_raw16: bytes, true_km_bytes: bytes) -> Optional[bytes]:
    """The 9-byte stream this cluster's odometer uses, from one pairing of
    its raw chip bytes (``chip_raw16``, 16 bytes, cable order) against the
    true reading at that moment (``true_km_bytes``, 16 cable-order bytes, as
    an OBD read of the SAME cluster gives it) -- or None if the pairing does
    not fit the known chaining (``stream[2j+1] == stream[2j-2]``): wrong
    pairing, or not actually the same cluster.

    Word ``j``'s true value is cable bytes ``(L, H)``; the chip stores
    ``(L ^ g[j+1], H ^ g[j])`` for a 9-byte stream ``g``."""
    g = [chip_raw16[1] ^ true_km_bytes[1]]
    g += [chip_raw16[2 * j] ^ true_km_bytes[2 * j] for j in range(8)]
    if not all(chip_raw16[2 * j + 1] ^ true_km_bytes[2 * j + 1] == g[j]
               for j in range(8)):
        return None
    return bytes(g)


def decode_odometer_block(chip_raw16: bytes,
                          reference_cable16: bytes) -> Optional[bytes]:
    """``chip_raw16`` (this cluster's own raw chip bytes for the odometer,
    16 bytes) decoded to the true cable-order 16 bytes, using
    ``reference_cable16`` (the SAME cluster's true reading at that time, e.g.
    an OBD read taken around when ``chip_raw16`` was read) to derive the
    mask's stream (:func:`odometer_stream`). None when the reference
    does not fit (wrong cluster, or ``chip_raw16`` is not genuine)."""
    g = odometer_stream(chip_raw16, reference_cable16)
    return None if g is None else apply_odometer_stream(chip_raw16, g)


def apply_odometer_stream(chip_raw16: bytes, g: bytes) -> bytes:
    """``chip_raw16`` XORed with the per-cluster stream ``g``
    (:func:`odometer_stream`): the true cable-order 16 bytes, from the raw
    chip bytes -- or, the same transform the other way, the raw chip bytes
    for a (possibly edited) true 16 bytes, since the XOR is its own inverse.
    :meth:`ovtsuite.session.TunerSession.save` uses this second direction to
    put an edited reading back enciphered."""
    out = bytearray(16)
    for j in range(8):
        out[2 * j] = chip_raw16[2 * j] ^ g[j + 1]
        out[2 * j + 1] = chip_raw16[2 * j + 1] ^ g[j]
    return bytes(out)


#: The odometer's mechanic: eight 16-bit words (low byte first), each counting
#: down from 0xFFFF, stepped one after another, word 0 first -- 2 km a step,
#: as on the Mk4 layouts. Their total fall, less a new cluster's own
#: (:data:`_ODOMETER_NEW_FALL`), is the steps driven.
ODOMETER_WORD_COUNT = 8
ODOMETER_STEP_KM = 2
#: The total fall of a new (0 km) cluster: word 0 down 4, the other seven 3.
_ODOMETER_NEW_FALL = 25
#: The dash shows six digits.
ODOMETER_MAX_KM = 999999


def _falls(cable16: bytes) -> List[int]:
    return [0xFFFF - (cable16[2 * j] | cable16[2 * j + 1] << 8)
            for j in range(ODOMETER_WORD_COUNT)]


def odometer_km(cable16: bytes) -> int:
    """The reading the dash shows, in km, for 16 true (decoded) cable-order
    odometer bytes: 2 km a step plus 1, except that a new cluster shows 0.

    Word 0 leads each round of steps, so what counts for each other word is
    only whether it is behind word 0 -- the cluster's own reading of a block
    whose last word lags by two."""
    falls = _falls(cable16)
    lead = falls[0]
    behind = sum(1 for f in falls[1:] if f < lead)
    steps = ODOMETER_WORD_COUNT * lead - behind - _ODOMETER_NEW_FALL
    return ODOMETER_STEP_KM * steps + 1 if steps > 0 else 0


def odometer_consistent(cable16: bytes) -> bool:
    """True when the eight words are as driving leaves them: none ahead of the
    one before it, and the last at most one step behind the first."""
    falls = _falls(cable16)
    return (all(a >= b for a, b in zip(falls, falls[1:]))
            and falls[0] - falls[-1] <= 1)


def odometer_round_km(km: float) -> int:
    """``km`` as the nearest reading the dash can show: 0, or an odd number
    from 3 up (halves go up)."""
    if km < 1.5:
        return 0
    top = (ODOMETER_MAX_KM - 1) // ODOMETER_STEP_KM
    return ODOMETER_STEP_KM * max(1, min(top, int((km - 1) / 2.0 + 0.5))) + 1


def odometer_block_for_km(km: float) -> bytes:
    """16 true cable-order bytes for ``km`` (rounded by
    :func:`odometer_round_km`), spread over the words as real driving leaves
    them -- the inverse of :func:`odometer_km`."""
    km = odometer_round_km(km)
    steps = (km - 1) // ODOMETER_STEP_KM if km else 0
    base, rem = divmod(_ODOMETER_NEW_FALL + steps, ODOMETER_WORD_COUNT)
    return b"".join((0xFFFF - (base + (j < rem))).to_bytes(2, "little")
                    for j in range(ODOMETER_WORD_COUNT))


def odometer_stream_for_km(chip_raw16: bytes, km: int) -> Optional[bytes]:
    """The odometer stream from a chip read's raw bytes and the mileage its
    dash showed when the chip was read -- no OBD read needed. None when
    ``km`` is not a reading the dash can show, or does not fit the bytes.

    The chain check covers all but the last of the stream's nine bytes, so
    most wrong figures are refused, but not all (one a step away can pass,
    and leaves that last byte wrong): it must be the exact figure."""
    km = int(km)
    if odometer_round_km(km) != km:
        return None
    return odometer_stream(bytes(chip_raw16), odometer_block_for_km(km))


def leak_plain_values(k: int) -> Dict[int, int]:
    """The four leak words' (:data:`_LEAK_WORDS`) correct plain/cable-order
    values for a cluster whose key is ``k``: what :func:`leak_key` reads back
    from a genuine image of that cluster, and so what a word at that
    position must show -- in a file about to be written to it, or one being
    re-enciphered for it (:mod:`ovtsuite.vdo.c5_rekey`) -- for the four
    always-``0xFFFF`` chip words to come out right (the module docstring)."""
    return {i: 0xFFFF ^ i ^ k for i in _LEAK_WORDS}


# ------------------------------------------------- one cluster's data, another's
#: Cable bytes that are erased (``0xFF``) on the chip of every genuine
#: cluster, besides the four leak words. Over OBD they read as ``0xFF``
#: crossed with the cluster's own key, like the leak words, so one cluster's
#: values written to another put non-``0xFF`` bytes on its chip.
ERASED_BYTES = (0x01F, 0x106, 0x1D3, 0x725, 0x7E8)
#: Erased on most clusters, not all: the last byte of each of the three
#: copies of the immobilizer data at cable ``0x790``.
MOSTLY_ERASED_BYTES = (0x797, 0x79F, 0x7A7)
#: ``(address, length)`` of what belongs to the cluster's firmware rather
#: than the car: the table at cable ``0x32A`` (addresses in the cluster's
#: own firmware, so it differs between firmware generations) and the byte at
#: ``0x022`` that goes with it. A cluster given another generation's copy
#: loses its driver display and most warning lights; its own copy restores
#: them. A cross-cluster write keeps the target's.
FIRMWARE_RANGES = ((0x022, 1), (0x32A, 0x64))


def erased_plain_byte(addr: int, k: int) -> int:
    """What cable byte ``addr`` reads as over OBD, on a cluster with key ``k``,
    where its chip holds ``0xFF``."""
    w = 0xFFFF ^ (addr // 2) ^ k
    return (w & 0xFF) if addr & 1 else (w >> 8)


def firmware_bytes(plain: bytes) -> Dict[int, bytes]:
    """The :data:`FIRMWARE_RANGES` of a plain/cable-order image."""
    return {a: bytes(plain[a:a + n]) for a, n in FIRMWARE_RANGES}


def match_to_cluster(plain: bytes, k: int,
                     firmware: Optional[Dict[int, bytes]] = None) -> bytes:
    """``plain`` (a plain/cable-order image, maybe of another cluster) made
    fit for the cluster with key ``k``: the four leak words set for ``k``,
    every byte the source's own chip held erased (:data:`ERASED_BYTES`,
    :data:`MOSTLY_ERASED_BYTES`, told by their value under the source's key)
    erased again for ``k``, and the target's own ``firmware`` bytes
    (:func:`firmware_bytes` of its read) put back. Everything else -- the
    car's configuration, the immobilizer, the odometer -- stays the
    source's."""
    out = bytearray(plain)
    src = leak_key(bytes(plain))
    if src is not None:
        for a in ERASED_BYTES + MOSTLY_ERASED_BYTES:
            if out[a] == erased_plain_byte(a, src):
                out[a] = erased_plain_byte(a, k)
    for i, v in leak_plain_values(k).items():
        out[2 * i:2 * i + 2] = v.to_bytes(2, "big")
    for a, b in (firmware or {}).items():
        out[a:a + len(b)] = b
    return bytes(out)


# -------------------------------------------------------------- key over OBD
def leak_key_from_words(values: Dict[int, int]) -> Optional[int]:
    """Like :func:`leak_key`, from a few individual word reads --
    ``{word_index: 16-bit value}`` for one or more of the four leak words
    (:data:`_LEAK_WORDS`) -- rather than a whole plain image: what the
    flasher uses, reading just those few words off a connected cluster
    rather than its whole EEPROM (:mod:`ovtsuite.flash.vdo_cluster`). None if
    none of ``values`` is a leak word, or the ones given disagree."""
    ks = {v ^ i ^ 0xFFFF for i, v in values.items() if i in _LEAK_WORDS}
    if len(ks) != 1:
        return None
    k = next(iter(ks))
    return k if (k >> 8) == (k & 0xFF) else None


def leak_key(plain: bytes) -> Optional[int]:
    """The cluster's own ``K`` (one byte repeated, e.g. ``0xABAB``), read off
    the four always-``0xFFFF``-on-chip words at their plain/cable position
    (the module docstring): works on any plain C5 image, an OBD read or an
    already-deciphered chip file -- never on a raw chip file. None if the
    four words disagree (not a genuine image, or edited)."""
    if len(plain) < 0x7DE + 2:
        return None
    return leak_key_from_words(
        {i: int.from_bytes(plain[2 * i:2 * i + 2], "big") for i in _LEAK_WORDS})


# --------------------------------------------------------------- recovery
def _leak_raw_ok(enc: List[int], mask: Dict) -> bool:
    return all(enc[_addr(mask, i)] == 0xFFFF for i in _LEAK_WORDS)


def _immo_ok(plain: bytes) -> bool:
    copies = [plain[a:a + 14] for a in (_vdo.C5_IMMO_ADDR,
                                        _vdo.C5_IMMO_ADDR + _vdo.C5_IMMO_STRIDE,
                                        _vdo.C5_IMMO_ADDR + 2 * _vdo.C5_IMMO_STRIDE)]
    return len(set(copies)) == 1 and bool(_vdo.IMMO_ID_RE.fullmatch(copies[0]))


def recover_mask(chip: bytes) -> List[Dict]:
    """Every ``{K, axor, P, flag}`` mask the ramps' known plaintext admits for
    ``chip`` (a raw 2048-byte EEPROM read), narrowed by the immobilizer and
    leak-word checks where that leaves more than one (the module docstring).
    Empty when ``chip`` is not 2048 bytes or the ramps do not fit any mask at
    all (not a genuine, undamaged C5 chip read)."""
    if len(chip) != 2048:
        return []
    cands = []
    for flag, order in ((0xAAAA, ">"), (0x5555, "<")):
        enc = _words(chip, order)
        have = set(enc)
        for kb in range(256):
            K = kb * 0x101
            if any((v ^ i ^ K) not in have for i, v in _RAMPS.items()):
                continue
            first = next(iter(_RAMPS))
            starts = [p for p, v in enumerate(enc)
                      if v == _RAMPS[first] ^ first ^ K]
            for P in _involutions():
                base = _perm(P, ~first & 0x3FF)
                for p in starts:
                    ax = p ^ base
                    mask = {"K": K, "axor": ax, "P": P, "flag": flag}
                    if all(enc[_addr(mask, i)] == v ^ i ^ K
                           for i, v in _RAMPS.items()):
                        cands.append(mask)
    immo = [m for m in cands
            if _immo_ok(decrypt(chip, m))]
    if not immo:
        return cands
    leaked = [m for m in immo if _leak_raw_ok(_words(
        chip, ">" if m["flag"] == 0xAAAA else "<"), m)]
    return leaked or immo


def is_encrypted_chip(data: bytes) -> bool:
    """True when ``data`` looks like a raw, undeciphered C5 chip read: the
    right size, not already a recognised plain VDO layout, and the generic
    recovery above finds at least one mask for it. Safe against a false
    positive on an unrelated 2 KB file: the ramps' 32 bytes of known
    plaintext, confirmed on 0 of 183 non-C5 VDO images, already makes that
    astronomically unlikely before the immobilizer/leak checks even run."""
    return (len(data) == 2048 and _vdo.layout_of(bytes(data)) is None
            and bool(recover_mask(bytes(data))))


__all__ = [
    "ODOMETER_ADDR", "ODOMETER_WORDS", "UNENCIPHERED_WORD", "LEAK_WORDS",
    "ODOMETER_STEP_KM", "ODOMETER_MAX_KM", "odometer_round_km",
    "odometer_stream_for_km",
    "decrypt", "encrypt", "odometer_stream", "apply_odometer_stream",
    "decode_odometer_block", "odometer_km", "odometer_consistent",
    "odometer_block_for_km", "leak_key", "leak_key_from_words",
    "leak_plain_values", "recover_mask", "is_encrypted_chip",
    "ERASED_BYTES", "MOSTLY_ERASED_BYTES", "FIRMWARE_RANGES",
    "erased_plain_byte", "firmware_bytes", "match_to_cluster",
]
