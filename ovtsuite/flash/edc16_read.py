# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""EDC16 block read over OBD (read session 10 86, requestUpload 0x35).

Reads the blocks the caller picks (the flasher's Boot / Program / Calibration /
MPC boxes) from :mod:`.edc16_blocks`. A block the ECU will not upload is never
asked for: boot is refused over OBD, so ticking Boot fills the boot region from
the boot database (a "virtual boot") instead of reading it.

Each range is read as ``upload_chunk``-byte uploads (64 KB by default; over
CAN/TP 2.0 one large upload drops the session). An upload the ECU refuses
(7F 35 / 7F 36) is split down to 16 KB, so a readable part of a partly refused
chunk is still read, and only the refused remainder is 0xFF. No answer, or an
upload that stays short, fails the read: 0xFF is never put in place of data
that was not read.
"""
from . import edc16_blocks as B
from .edc16 import StopRequested, KLineError, RangeRefused, PacketCorrupt
from .transport import KLineTimeout

#: a refused upload is split down to this before it is padded
_MIN_READ_CHUNK = 0x4000


def _read_one_upload(fl, addr, sz, is_stop):
    """requestUpload(addr, sz) then stream exactly sz bytes. Raises KLineError
    (RangeRefused for a refusal) when it cannot.

    A plain KLineError -- the transport itself dying (the HEX-USB+CAN
    cable's own documented pure-silence stall, or a bare "TP2.0: ECU
    disconnected"), not PacketCorrupt/RangeRefused/KLineTimeout -- is
    recovered here by reconnecting and resuming from the first byte still
    missing (Edc16Flash._reconnect_and_resume), the same mechanism
    Edc16Flash.read_flash uses for its own, separate upload loop. See that
    method's own docstring for why (docs/HEX_USB_CAN_STATUS.md). TP
    2.0-only, for the same reason given there: reconnecting is a no-op
    over K-line."""
    can_reconnect = getattr(fl.k, "is_tp20", False)
    lead = 0                                    # bytes to drop from a resumed stream
    try:
        fl._request_upload(addr, sz)
    except (PacketCorrupt, RangeRefused, KLineTimeout):
        raise
    except KLineError as ex:
        if not can_reconnect:
            raise
        fl.log("Transport error requesting 0x%06X (%s); reconnecting." % (addr, ex))
        lead = fl._reconnect_and_resume(addr, sz, 0, is_stop)
    got = bytearray()
    done = [False]
    while not done[0]:
        if is_stop and is_stop():
            try:
                fl._try_quiet_stop()
            except Exception:
                pass
            raise StopRequested("read stopped")
        try:
            packet = fl._read_flash_packet(done)
        except (PacketCorrupt, RangeRefused, KLineTimeout):
            raise
        except KLineError as ex:
            if not can_reconnect:
                raise
            fl.log("Transport error at 0x%06X (%s); reconnecting and resuming."
                   % (addr + len(got), ex))
            done[0] = False
            lead = fl._reconnect_and_resume(addr, sz, len(got), is_stop)
            continue
        if lead:
            cut = min(lead, len(packet))
            packet = packet[cut:]
            lead -= cut
        got.extend(packet)
    del got[sz:]
    if len(got) < sz:
        # the upload ended early: the rest was never sent, so it is not padded
        raise KLineError("EDC16 upload ended after 0x%X of 0x%X bytes" % (len(got), sz))
    try:
        fl._request_transfer_exit()                 # per-upload exit (as other flashers do)
    except Exception:
        pass
    return bytes(got)


def _dead_link(ex) -> bool:
    """No answer / the channel is gone -- as opposed to a refusal or a damaged
    packet, which another (smaller) upload can get past."""
    return isinstance(ex, KLineTimeout) or "disconnected" in str(ex).lower()


def _read_mpc_head(fl, b, img, on_stage):
    """The internal flash's first 16 KB (0x400000-0x403FFF) is refused by
    requestUpload but readMemoryByAddress (0x23) gives it out on an ECU that
    maps the internal flash there (EDC16U31). Trusted only after 0x23 returns,
    at the start of the part just uploaded, the very bytes the upload gave: an
    ECU whose 0x23 mirrors another memory there (the EDC16U34 shows the external
    flash) fails that and the head stays 0xFF."""
    if b.read[0] != B.MPC_ADDR:
        return
    start, size = B.MPC_VMA, B.MPC_ADDR - B.MPC_VMA
    try:
        off = B.MPC_ADDR - b.base
        probe = fl._read_memory_by_address(B.MPC_ADDR, 0x40)
        if bytes(probe) != bytes(img[off:off + 0x40]):
            on_stage("The head of the internal flash (0x%06X-0x%06X) is not read: "
                     "readMemoryByAddress does not agree with the upload there."
                     % (start, B.MPC_ADDR - 1))
            return
        head = bytearray()
        while len(head) < size:
            n = min(_RMA_CHUNK, size - len(head))
            data = fl._read_memory_by_address(start + len(head), n)
            if len(data) != n:
                raise KLineError("short readMemoryByAddress at 0x%06X"
                                 % (start + len(head)))
            head.extend(data)
    except StopRequested:
        raise
    except KLineError as ex:
        if _dead_link(ex):
            raise
        on_stage("The head of the internal flash was not read (%s)." % ex)
        return
    img[start - b.base:start - b.base + size] = head
    on_stage("The head of the internal flash (0x%06X-0x%06X) is read with "
             "readMemoryByAddress." % (start, B.MPC_ADDR - 1))


#: readMemoryByAddress bytes per request
_RMA_CHUNK = 0xF0


def _read_bisect(fl, addr, sz, on_stage, is_stop, counters):
    """Read [addr, addr+sz), splitting a refused or damaged upload in halves
    (aligned to _MIN_READ_CHUNK). Only a refusal is padded, and only at the
    smallest size; no answer fails at once, and a damaged upload that stays
    damaged at the smallest size fails the read."""
    where = "0x%06X-0x%06X" % (addr, addr + sz - 1)
    try:
        data = _read_one_upload(fl, addr, sz, is_stop)
        counters["ok"] += sz
        return data
    except StopRequested:
        raise
    except RangeRefused as ex:
        # a refusal leaves no upload pending and the session open
        if sz <= _MIN_READ_CHUNK:
            on_stage("The ECU refused %s (%s); it is left blank (0xFF)." % (where, ex))
            counters["refused"] += sz
            counters["padded"].append((addr, sz, str(ex)))
            return b"\xFF" * sz
    except KLineError as ex:
        if _dead_link(ex):
            raise KLineTimeout("EDC16 read stopped: no answer from the ECU at %s (%s); "
                               "the read is incomplete" % (where, ex))
        if sz <= _MIN_READ_CHUNK:
            raise KLineError("EDC16 read stopped: %s could not be read (%s); "
                             "the read is incomplete" % (where, ex))
        on_stage("%s did not read cleanly (%s); reading it in smaller pieces..."
                 % (where, ex))
        try:
            fl._request_transfer_exit()             # end the broken upload first
        except Exception:
            pass
    half = sz // 2
    half -= half % _MIN_READ_CHUNK
    if half <= 0:
        half = _MIN_READ_CHUNK
    left = _read_bisect(fl, addr, half, on_stage, is_stop, counters)
    right = _read_bisect(fl, addr + half, sz - half, on_stage, is_stop, counters)
    return left + right


#: what the status line calls each block
_NAMES = {"boot": "boot block", "program": "program", "cal": "calibration",
          "mpc": "internal flash (MPC)"}


def _name(b) -> str:
    return _NAMES.get(b.key, b.label.lower())


def _resolve(blocks):
    out = []
    for b in blocks:
        out.append(b if isinstance(b, B.Block) else B.get(b))
    order = {blk.key: i for i, blk in enumerate(B.ALL)}
    return sorted(out, key=lambda blk: order.get(blk.key, len(order)))


def _virtual_boot(ext, on_stage):
    """Fill the boot data extent of ``ext`` (a bytearray) from the boot DB.
    Returns the boot_virtual dict, or None when nothing was filled."""
    b0, b1 = B.BOOT.data
    try:
        from .. import bootdb
        if not bootdb.available():
            on_stage("Boot left blank: %s." % bootdb.missing_text())
            return None
        db = bootdb.load()
        did, part, proj = bootdb.identify(bytes(ext))
        vb = db.virtual_boot(dataset_id=did, part=part, project=proj)
    except Exception as ex:
        on_stage("Boot left blank: the boot database could not be used (%s)." % ex)
        return None
    if not vb:
        on_stage("Boot left blank: the boot database has no boot for this ECU "
                 "(dataset %s, part %s)." % (did, part))
        return None
    boot, quality, src = vb
    ext[b0:b1] = boot
    on_stage("Boot 0x%06X-0x%06X filled from the boot database (%s match, %s)."
             % (b0, b1 - 1, quality, src))
    return {"quality": quality, "source": src, "did": did, "part": part}


#: where an ECU that mirrors its external flash into readMemoryByAddress (the
#: EDC16U34) shows it: address + this reads external address
_ALIAS_BASE = 0x200000
#: the boot area, which no ECU uploads (0x35) at its own address
_BOOT_RANGE = (0x000000, 0x040000)


def _soft(ex) -> bool:
    """A failure of one probe or read (a refusal, an unknown service) as
    opposed to a link that is gone."""
    return isinstance(ex, KLineError) and not _dead_link(ex)


def _mpc_present(fl) -> bool:
    """Whether the ECU hands out its internal flash: a small upload at its
    start is granted (and closed again). An ECU without one (EDC16U34)
    refuses it."""
    try:
        fl._request_upload(B.MPC_ADDR, 0x100)
    except KLineError as ex:
        if _soft(ex):
            return False
        raise
    try:
        fl._request_transfer_exit()
    except Exception:
        pass
    return True


def _boot_alias_ok(fl) -> bool:
    """Whether readMemoryByAddress shows the external flash again at
    ``_ALIAS_BASE`` (an EDC16U34 does, a U31 refuses it): the start of the
    program read at its own address and through the alias must be the same,
    non-blank bytes. Only then is the boot area, refused at its own address,
    read there."""
    try:
        a = fl._read_memory_by_address(B.PROGRAM_START, 0x40)
        b = fl._read_memory_by_address(_ALIAS_BASE + B.PROGRAM_START, 0x40)
    except KLineError as ex:
        if _soft(ex):
            return False
        raise
    return bytes(a) == bytes(b) and bytes(a).count(0xFF) != len(a)


def _read_boot_alias(fl, img, on_stage, is_stop, on_bytes) -> bool:
    """Read the boot area through the alias into ``img`` (the 2 MB external
    image). False, and ``img`` untouched, when the ECU stops serving it
    partway; a dead link raises."""
    start, end = _BOOT_RANGE
    got = bytearray()
    try:
        while start + len(got) < end:
            if is_stop and is_stop():
                raise StopRequested("read stopped")
            if len(got) % 0x10000 == 0:
                on_stage("Reading the boot block, part %d of %d (0x%06X-0x%06X)..."
                         % (len(got) // 0x10000 + 1, (end - start) // 0x10000,
                            start + len(got), start + len(got) + 0xFFFF))
            n = min(_RMA_CHUNK, end - start - len(got))
            data = fl._read_memory_by_address(_ALIAS_BASE + start + len(got), n)
            if len(data) != n:
                raise KLineError("short readMemoryByAddress at 0x%06X"
                                 % (start + len(got)))
            got.extend(data)
            on_bytes(n)
    except KLineError as ex:
        if not _soft(ex):
            raise
        on_stage("The boot block could not be read this way (%s)." % ex)
        return False
    img[start:end] = got
    return True


def read_blocks(fl, blocks=("program", "cal", "mpc"), *, upload_chunk=0x10000,
                speed="Medium", allow_fast=True, on_stage=None, on_percent=None,
                is_stop=None):
    """Read ``blocks`` (keys or edc16_blocks.Block) in one read session.

    Every ECU gives out different blocks, so a block is first probed and only
    read where the ECU has it, with no error for one it does not: the MPC when
    a small upload at its start is granted (an EDC16U34 has no internal flash),
    the boot area through readMemoryByAddress when that shows the external
    flash at an alias (the U34; no other ECU gives boot out), else, for boot,
    from the boot database.

    Returns a dict: ``external`` -- the 2 MB external image (0xFF outside the
    blocks read), present when an external block was asked for; ``internal`` --
    the 0x81000 MPC image, when the ECU has one; ``read`` -- the block keys
    that were read; ``unreadable`` -- the ones asked for that this ECU does not
    give out; ``boot_virtual`` -- how the boot was filled, when it came from
    the boot DB; ``padded`` -- the (addr, size, why) ranges the ECU refused
    inside a block it does give out; ``moved`` -- the bytes uploaded (less
    than the images' size when only some blocks were read)."""
    on_stage = on_stage or (lambda _m: None)
    chosen = _resolve(blocks)
    if not chosen:
        raise ValueError("no EDC16 block selected to read")
    chunk = upload_chunk or 0x10000
    images = {}
    for b in chosen:
        if b.chip not in images:
            size = B.MPC_IMAGE_SIZE if b.chip == B.INTERNAL else B.FULL_SIZE
            images[b.chip] = bytearray(b"\xFF" * size)

    want_boot = any(b.key == "boot" for b in chosen)
    mpc_block = next((b for b in chosen if b.key == "mpc"), None)
    want_mpc = mpc_block is not None
    uploads = [b for b in chosen if b.readable and b.key != "mpc"]
    padded = []
    unreadable = []          # keys of blocks this ECU does not give out
    done = []                # keys of blocks read
    boot_read = False
    reads = list(uploads)
    if want_boot or want_mpc or uploads:
        on_stage("Connecting (%s)..." % fl.bus_name())
        fl.open_read_session(speed, allow_fast, is_stop)
        if want_mpc:
            if _mpc_present(fl):
                reads.append(mpc_block)
            else:
                unreadable.append("mpc")
                on_stage("This ECU has no internal flash (MPC) to read.")
        boot_alias = want_boot and _boot_alias_ok(fl)
        order = {blk.key: i for i, blk in enumerate(B.ALL)}
        reads.sort(key=lambda blk: order.get(blk.key, len(order)))
        total = sum(b.read[1] - b.read[0] for b in reads) \
            + ((_BOOT_RANGE[1] - _BOOT_RANGE[0]) if boot_alias else 0)
        done_bytes = [0]

        def _progress(n):
            done_bytes[0] += n
            if on_percent and total:
                on_percent(min(100, done_bytes[0] * 100 // total))

        if boot_alias:
            boot_read = _read_boot_alias(fl, images[B.EXTERNAL], on_stage,
                                         is_stop, _progress)
            if boot_read:
                done.append("boot")
                on_stage("The boot block is read (256 KB).")
            else:
                total[0] -= _BOOT_RANGE[1] - _BOOT_RANGE[0]
                done_bytes[0] = 0
        for b in reads:
            start, end = b.read
            img = images[b.chip]
            counters = {"ok": 0, "refused": 0, "padded": []}
            n = (end - start + chunk - 1) // chunk
            for ci in range(n):
                if is_stop and is_stop():
                    raise StopRequested("read stopped")
                addr = start + ci * chunk
                sz = min(chunk, end - addr)
                on_stage("Reading the %s, part %d of %d (0x%06X-0x%06X)..."
                         % (_name(b), ci + 1, n, addr, addr + sz - 1))
                data = _read_bisect(fl, addr, sz, on_stage, is_stop, counters)
                img[addr - b.base:addr - b.base + sz] = data
                _progress(sz)
            for paddr, psz, why in counters["padded"]:
                on_stage("%s: 0x%06X-0x%06X padded with 0xFF -- the ECU refused it (%s)"
                         % (_name(b).capitalize(), paddr, paddr + psz - 1, why))
            padded.extend(counters["padded"])
            if b.chip == B.INTERNAL and counters["ok"] > 0:
                _read_mpc_head(fl, b, img, on_stage)
            if counters["ok"] == 0 and counters["refused"] > 0:
                # the ECU gave nothing at all: the block is not there to keep
                unreadable.append(b.key)
                on_stage("This ECU does not give out its %s." % _name(b))
            else:
                done.append(b.key)
                on_stage("The %s is read (%d KB)." % (_name(b), (end - start) // 1024))
        try:
            fl._try_quiet_stop()
        except Exception:
            pass

    out = {"padded": padded, "unreadable": unreadable}
    # what was uploaded: the images are padded out to the whole memory, so
    # their size says nothing about a calibration-only read
    out["moved"] = max(0, sum(b.read[1] - b.read[0] for b in reads if b.key in done)
                       + ((_BOOT_RANGE[1] - _BOOT_RANGE[0]) if boot_read else 0)
                       - sum(sz for _a, sz, _w in padded))
    if B.EXTERNAL in images:
        out["external"] = bytes(images[B.EXTERNAL])
    # an internal flash the ECU does not give out is not returned: an all-0xFF
    # image would be stored as if it were the real one (and written back over
    # it). A partly read one is kept, its refused ranges in ``padded``.
    if B.INTERNAL in images and "mpc" not in unreadable:
        out["internal"] = bytes(images[B.INTERNAL])
    if want_boot and not boot_read:
        ext = images[B.EXTERNAL]
        vb = _virtual_boot(ext, on_stage)
        if vb:
            out["external"] = bytes(ext)
            out["boot_virtual"] = vb
            done.append("boot")
        else:
            unreadable.append("boot")
    out["read"] = [b.key for b in chosen if b.key in done]
    on_stage("Read complete.")
    return out
