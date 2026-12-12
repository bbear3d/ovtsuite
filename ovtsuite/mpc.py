# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Decode / encode the "compressed" .MPC internal-flash images produced by
BDM reads of EDC16 (MPC5xx) ECUs -- e.g. the Dimsport KESS/K-TAG family and
DimExp's own chunk 1 inside a .dim container (see :mod:`ovtsuite.dim`).

FORMAT (derived from a write/readback known-plaintext pair -- see
``docs/CONTAINERS.md``)::

    file = XOR(0xD9, zlib_stream) || trailer[4]

* The whole file is XOR'd byte-wise with the constant 0xD9. De-XOR'd, the
  file starts with ``78 9C`` -- a standard zlib header (CM=8/deflate,
  CINFO=7/32K window, default compression level).
* The payload is therefore a plain RFC1950 zlib stream (RFC1951 deflate
  inside, with the trailing Adler-32 of the decompressed data). No
  proprietary compression, no proprietary cipher.
* 4 bytes follow the end of the zlib stream. Their meaning is not
  identified; they are not needed to decode, and are carried through
  unchanged by :func:`decode`/:func:`encode` so a re-encoded file is
  bit-for-bit interchangeable with the tool that produced the original.

Decoded, the EDC16U31 internal-flash image is ``0x81000`` bytes: a 512 KiB
MPC5xx flash image (PowerPC, vector table at 0) followed by the chip's
**configuration block** padded to 4 KiB with ``0xFF``. That is the same size
``ovtsuite.edc16.checksum16.SIZE_KN`` checks for.

The configuration block is the flash's shadow row: 512 bytes that live in
flash block 0 and are read, programmed and (together with block 0) erased
apart from the array. A BDM tool reads it with the rest, and a ``.dim`` keeps
it behind the flash in chunk 1, so the image is "flash + configuration block".
A unit that was never set up has an erased (all ``0xFF``) row, which is what
every image seen so far holds. Other tools store an internal flash as the bare
0x80000, or with 0x100 / 0x200 bytes of the row behind it, so an image is
padded to 0x81000 when it is exported or written, and the row is kept as it
is, never blanked (see :func:`pad`). The helpers below take it apart and put
it back; the checksums do not cover it.

Verified against ``03G906016KN.MPC`` / ``03G906016KN_acpacker_patch.MPC``
(private reference data): both round-trip through :func:`encode`/:func:`decode`
byte-for-byte, and both carry a valid ``ovtsuite.edc16.checksum16`` internal-flash
checksum once decoded.
"""
import zlib

XOR_KEY = 0xD9

#: the internal flash, then its configuration block, padded out to this size
FLASH_SIZE = 0x80000
CONFIG_SIZE = 0x200             # the shadow row itself
IMAGE_SIZE = 0x81000
BLANK = 0xFF


def config_row(data: bytes) -> bytes:
    """The 512 bytes of configuration row in ``data`` (an image's tail, or the
    4 KB a BDM read returns): the first 512, blank-padded when shorter."""
    row = bytes(data[:CONFIG_SIZE])
    return row + bytes([BLANK]) * (CONFIG_SIZE - len(row))


def config_block(image: bytes) -> bytes:
    """The configuration row an internal-flash ``image`` carries behind its
    0x80000 bytes of flash (blank-padded; all ``0xFF`` when it carries none)."""
    if len(image) < FLASH_SIZE:
        raise ValueError("an internal-flash image is at least 0x%X bytes, not 0x%X"
                         % (FLASH_SIZE, len(image)))
    return config_row(image[FLASH_SIZE:])


def has_config(image: bytes) -> bool:
    """Whether the image's configuration row holds anything (is not erased)."""
    return any(b != BLANK for b in config_block(image))


def flash_part(image: bytes) -> bytes:
    """The 0x80000 bytes of flash of an internal-flash image."""
    if len(image) < FLASH_SIZE:
        raise ValueError("an internal-flash image is at least 0x%X bytes, not 0x%X"
                         % (FLASH_SIZE, len(image)))
    return bytes(image[:FLASH_SIZE])


def join(flash: bytes, config: bytes = b"") -> bytes:
    """The 0x81000 image of ``flash`` (0x80000 bytes) and a configuration row
    (512 bytes, or the longer tail of another image; none means erased)."""
    if len(flash) != FLASH_SIZE:
        raise ValueError("the internal flash is 0x%X bytes, not 0x%X" % (FLASH_SIZE, len(flash)))
    return (bytes(flash) + config_row(config)).ljust(IMAGE_SIZE, bytes([BLANK]))


def pad(image: bytes) -> bytes:
    """``image`` as the 0x81000 working image: what an export or a write wants
    when a tool saved only the flash (0x80000) or the flash and part of the row
    (0x80100, 0x80200). What the image carries behind the flash is kept; the rest
    is blank. Longer than 0x81000 is cut; shorter than the flash comes back
    unchanged for the caller to refuse."""
    if len(image) < FLASH_SIZE:
        return image
    return bytes(image[:IMAGE_SIZE]).ljust(IMAGE_SIZE, bytes([BLANK]))


def describe_config(config: bytes) -> str:
    """One line for a screen or a log: blank, or the row's first bytes."""
    row = config_row(config)
    if all(b == BLANK for b in row):
        return "blank (erased)"
    used = max(i for i, b in enumerate(row) if b != BLANK) + 1
    shown = row[:min(used, 16)].hex(" ")
    return "%d of %d bytes in use: %s%s" % (used, CONFIG_SIZE, shown, " ..." if used > 16 else "")


def _xor(data: bytes, key: int = XOR_KEY) -> bytes:
    return bytes(b ^ key for b in data)


def is_encoded(data: bytes) -> bool:
    """True if ``data`` looks like an XOR-0xD9'd zlib stream."""
    if len(data) < 2:
        return False
    h0, h1 = data[0] ^ XOR_KEY, data[1] ^ XOR_KEY
    return (h0 & 0x0F) == 8 and ((h0 << 8) | h1) % 31 == 0


def decode(data: bytes):
    """Return ``(plain_image, trailer_bytes)``.

    Raises ``ValueError`` if ``data`` does not look like an XOR-0xD9'd zlib
    stream -- callers that accept either compressed or already-plain images
    should check :func:`is_encoded` first (or catch the raw image directly;
    it will not look encoded).
    """
    if not is_encoded(data):
        raise ValueError(
            "not an XOR-0xD9 zlib MPC (first two bytes de-XOR to %02X %02X)"
            % (data[0] ^ XOR_KEY, data[1] ^ XOR_KEY))
    x = _xor(data)
    d = zlib.decompressobj(15)          # 15 = zlib wrapper, checks Adler-32
    out = d.decompress(x)
    out += d.flush()
    return out, d.unused_data


def encode(image: bytes, trailer: bytes = b"", level: int = 6) -> bytes:
    """Rebuild an MPC file. Pass the original trailer back in if you have it
    (from a prior :func:`decode`) so the output matches the source tool's own
    framing; an empty trailer is fine for a freshly-built file.

    The whole file is one XOR-0xD9 layer over ``zlib_stream || trailer``
    (not just over the zlib stream, with the trailer appended raw after --
    a real file's trailer bytes are XOR'd too, e.g. plain 0xDD is stored as
    0x04, per the module docstring), so the trailer is folded into the same
    XOR pass as the compressed stream, keeping this the exact inverse of
    :func:`decode`."""
    return _xor(zlib.compress(image, level) + trailer)


def decode_auto(data: bytes) -> bytes:
    """Return the plain image whether ``data`` is XOR-0xD9'd zlib or already
    plain. Use this where a file might arrive either way (e.g. a chunk 1
    payload already unwrapped from a .dim, or a loose .MPC someone
    hand-decoded already) and only the plain image is wanted."""
    if is_encoded(data):
        img, _trailer = decode(data)
        return img
    return data
