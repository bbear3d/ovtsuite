# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Name any binary: which platform it is, and which module serves it.

The order is the one ``TunerSession`` has always used, and it matters only
where two tests could both pass, which the reference corpus says they never
do (2,000+ images, see docs/MODULES_PLAN.md):

1. a native container's declared kind wins over sniffing the bytes (an
   ``.edc15`` says what it holds) -- except ``.edc16``, which may wrap any
   ECU image; an HVAC container is recognised by the caller, which passes
   ``hvac=True``;
2. VDO -- a cluster EEPROM size (512 bytes to 2 KB) with a cluster layout's
   anchors;
3. EDC15 -- an EDC15 dataset signature;
4. ZF 8HP -- a ZF block descriptor placing itself at a calibration base;
5. ZF 6HP -- ZF ident block or shift-schedule family, EDC16 descriptor absent;
6. Aisin -- the 09D checksum descriptor or the TR-80 block trailers;
7. EDC17 -- the EPK Bosch stamps in the calibration (``35/1/EDC17_CP14/5/P680//C680I3WF///``);
8. EDC16 -- its CAFEAFFE calibration descriptor;
9. an ECU's own EEPROM (512 bytes EDC15, 4 KB EDC16) whose installed module's
   layout finds its structure -- an ``edc15eeprom`` / ``edc16eeprom``
   (never a flash: no module builds a tree from it, the EEPROM editor opens it);
10. otherwise **unknown**.

(The EDC16 internal flash -- ``edc16mpc`` -- is tested just before EDC16: it
carries the same descriptor, but a vector table at 0 and a smaller size.) Nothing is forced into a platform by elimination.
"""

from dataclasses import dataclass, field
from typing import Dict, Optional

from . import (PLATFORMS, MODULES, UNKNOWN, EEPROM_FOR, EEPROM_OF,
               platform as _platform)
from . import aisin as _aisin
from . import edc15 as _edc15
from . import edc16 as _edc16
from . import edc17 as _edc17
from . import vdo as _vdo
from . import zf5hp as _zf5hp
from . import zf6hp as _zf6hp
from . import zf8hp as _zf8hp


@dataclass
class Identity:
    """What the base app can say about a binary without any module."""
    platform: str                        # catalogue id, "unknown" when none
    source: str = "structure"            # "container" | "structure" | "none"
    facts: Dict[str, str] = field(default_factory=dict)

    @property
    def known(self) -> bool:
        return self.platform != UNKNOWN

    @property
    def module(self) -> str:
        """Id of the module that serves this platform ("" for unknown)."""
        return _platform(self.platform).module

    @property
    def module_name(self) -> str:
        m = MODULES.get(self.module)
        return m.name if m else ""

    @property
    def name(self) -> str:
        return _platform(self.platform).name

    def describe(self) -> str:
        """One line: "ZF 8HP Gen2, software ZX8P4000 (8K0927158AD)"."""
        if not self.known:
            return "Unrecognised binary"
        f = self.facts
        head = self.name
        if f.get("family"):
            head = "%s %s" % (head, f["family"])
        bits = []
        if f.get("software"):
            bits.append("software %s" % f["software"])
        if f.get("ident"):
            bits.append("ident %s" % f["ident"])
        if f.get("part"):
            bits.append(f["part"])
        if f.get("variant"):
            bits.append(f["variant"])
        return head + (", " + ", ".join(bits) if bits else "")


def _facts(pid: str, data: bytes) -> Dict[str, str]:
    """Best-effort identity strings; never raises, never changes the verdict."""
    try:
        if pid == "zf8hp":
            ident = _zf8hp.identify(data)
            out = {k: ident[k] for k in ("software", "part") if ident.get(k)}
            out["family"] = "Gen%d" % _zf8hp.generation(data)
            return out
        if pid == "zf6hp":
            m = _zf6hp._IDENT.search(data)
            return {"ident": m.group(0)[3:-2].decode("latin-1")} if m else {}
        if pid == "edc16":
            from ..fileinfo import ident16
            i = ident16(data)
            out = {}
            if i.get("ecu_system"):
                out["family"] = i["ecu_system"].replace("EDC16", "")
            if i.get("part"):
                out["part"] = i["part"]
            if i.get("dataset_id"):
                out["software"] = i["dataset_id"]
            if i.get("system"):
                out["system"] = i["system"]
            return out
        if pid == "edc16mpc":
            i = _edc16.mpc_ident(data)
            return {"part": i["hw"], "software": i["software"]} if i else {}
        if pid == "edc17":
            i = _edc17.ident(data) or {}
            out = {k: i[k] for k in ("software", "part") if i.get(k)}
            if i.get("variant"):
                out["family"] = i["variant"]
            if i.get("project"):
                out["system"] = "DAMOS project " + i["project"]
            return out
        if pid == "edc15":
            out = _edc15.ident(data)
            out["variant"] = "%d dataset(s)" % len(_edc15.datasets(data))
            return out
        if pid == "vdo":
            lay = _vdo.layout_of(bytes(data))
            return {"family": lay + " layout"} if lay else {}
        if pid == "aisin":
            return _aisin.describe(data)
        if pid == "zf5hp":
            return _zf5hp.describe(data)
    except Exception:            # identity strings are decoration only
        pass
    return {}


def identify(data: bytes, container_kind: Optional[str] = None,
             hvac: bool = False) -> Identity:
    """The platform of ``data`` (the flat image a loader produced).

    ``container_kind`` is a native container's declared platform, which wins;
    ``hvac`` says the caller recognised a Climatronic container."""
    data = bytes(data)
    # An .edc16 may legitimately wrap any ECU image (it predates the other
    # containers), so its kind is sniffed rather than trusted.
    if container_kind in PLATFORMS and container_kind not in (UNKNOWN, "edc16"):
        return Identity(container_kind, "container",
                        _facts(container_kind, data))
    if hvac:
        return Identity("hvac", "container")
    # a compressed .MPC (XOR / zlib) is the internal flash, whatever its size
    if _edc16.mpc_format_of(data).get("format") == "encoded":
        return Identity("edc16mpc", "structure",
                        _facts("edc16mpc", _edc16.decode_mpc(data)[0]))
    for pid, test in (("vdo", _vdo.detect), ("edc15", _edc15.detect),
                      ("zf8hp", _zf8hp.detect), ("zf6hp", _zf6hp.detect),
                      ("zf5hp", _zf5hp.detect),
                      ("aisin", _aisin.detect), ("edc17", _edc17.detect),
                      ("edc16mpc", _edc16.is_mpc), ("edc16", _edc16.detect)):
        if test(data):
            return Identity(pid, "structure", _facts(pid, data))
    pid = eeprom_platform(data)
    if pid:
        return Identity(pid, "structure", _eeprom_facts(pid, data))
    return Identity(UNKNOWN, "none")


#: sizes an ECU EEPROM image can have (EDC15 24C04, EDC16 external 4 KB)
_EEPROM_SIZES = (512, 4096)


def eeprom_layout(data: bytes):
    """The EEPROM layout (``ovtsuite.gui_eeprom`` protocol) of the installed
    module that recognises ``data`` -- right size and the layout's own
    structure, whether or not its checksums agree -- or None. Needs the
    module: what an EEPROM holds is the module's."""
    if len(data) not in _EEPROM_SIZES:
        return None
    try:
        from ..modules import registry as _registry
        layouts = [lay for _spec, lay in _registry.eeprom_layouts()]
    except Exception:
        return None
    for lay in layouts:
        try:
            if lay.size == len(data) and int(lay.identify(bytes(data))) >= 1 \
                    and getattr(lay, "platform", "") in EEPROM_FOR:
                return lay
        except Exception:
            continue
    return None


def eeprom_platform(data: bytes) -> str:
    """``"edc15eeprom"`` / ``"edc16eeprom"`` when ``data`` is that ECU's
    EEPROM (see :func:`eeprom_layout`), else ""."""
    lay = eeprom_layout(data)
    return EEPROM_FOR.get(getattr(lay, "platform", ""), "") if lay else ""


def _eeprom_facts(pid: str, data: bytes) -> Dict[str, str]:
    """VIN (when the image holds a printable one) for naming and the
    project's information; never raises."""
    out: Dict[str, str] = {}
    try:
        lay = eeprom_layout(data)
        for f in lay.fields:
            if f.key == "vin":
                vin = str(lay.get(bytes(data), f)).strip()
                if len(vin) == 17 and vin.isalnum():
                    out["vin"] = vin
                    out["variant"] = "VIN " + vin
            elif f.key == "hw_part":
                # the control unit's own part number (EDC16): what names a
                # read that holds only the EEPROM
                hw = " ".join(str(lay.get(bytes(data), f)).split())
                if len(hw.replace(" ", "")) >= 9 and all(
                        c.isalnum() or c == " " for c in hw):
                    out["hw_part"] = hw
    except Exception:
        pass
    return out


def identify_read(data: bytes) -> Identity:
    """A read as a reader hands it over: a flat image, or a native container
    (an EDC16 full read, a cluster read)."""
    from .. import container as _cont
    data = bytes(data)
    if _cont.format_for_magic(data[:0x30]) is not None:
        try:
            c = _cont.Container.from_bytes(data)
            return identify(c.external() or b"", container_kind=c.kind)
        except Exception:
            return Identity(UNKNOWN, "none")
    return identify(data)


def identify_for_name(data: bytes) -> Identity:
    """What names (and describes) a read: :func:`identify_read`, or -- when the
    read has no main image to go by, only the internal flash or the EEPROM (a
    BDM read of one of them) -- what that part says: the MPC's part and
    software, the EEPROM's hardware part number."""
    ident = identify_read(data)
    if read_name(ident, ""):
        return ident
    from .. import container as _cont
    data = bytes(data)
    if _cont.format_for_magic(data[:0x30]) is None:
        return ident
    try:
        c = _cont.Container.from_bytes(data)
        for blob in (c.mpc(), c.eeprom()):
            if blob:
                got = identify(blob)
                if read_name(got, ""):
                    return got
    except Exception:
        pass
    return ident


def read_name(ident: Identity, fallback: str) -> str:
    """A read's name from what it is: platform, part number, software
    ("EDC16 03G906016GC P475AAXQ"), or ``fallback`` when the binary names no
    part."""
    f = ident.facts
    part = f.get("part") or f.get("ident") or f.get("hw_part")
    if not ident.known or not part:
        return fallback
    head = _platform(ident.platform).short + f.get("family", "")
    return " ".join(x for x in (head, part, f.get("software", "")) if x)


def read_info(ident: Identity) -> Dict[str, str]:
    """Project information a read can fill in by itself: the control unit
    and, in the notes, what the binary says of the engine."""
    if not ident.known:
        return {}
    f = ident.facts
    if ident.platform in EEPROM_OF:
        # an EEPROM names the car, not the control unit's part or software
        return {"vin": f["vin"]} if f.get("vin") else {}
    ecu = ident.name + f.get("family", "")
    if f.get("part"):
        ecu += " " + f["part"]
    out = {"ecu": ecu}
    bits = []
    if f.get("software"):
        bits.append("software %s" % f["software"])
    if f.get("system"):
        bits.append(f["system"])
    if bits:
        out["notes"] = "From the read: %s." % ", ".join(bits)
    return out


def identify_file(path: str) -> Identity:
    """Identify a file on disk, unwrapping the containers the base app reads
    (native containers, .sgo, .frf, .dim). Used by the flasher and the CLI."""
    from .. import container as _cont
    with open(path, "rb") as fh:
        raw = fh.read()
    head = raw[:0x30]
    if raw[:8] == b"OVTHVAC\x01":
        return Identity("hvac", "container")
    fmt = _cont.format_for_magic(head)
    if fmt is not None:
        c = _cont.Container.from_bytes(raw)
        ext = c.external() or b""
        return identify(ext, container_kind=c.kind)
    from .. import sgo as _sgo
    if _sgo.detect(head):
        c = _sgo.parse(raw, path)
        from ..flash import hvac_image as _hi
        if _hi.is_hvac_container(c):
            return Identity("hvac", "container")
        got = identify(_sgo.image(c)[1])
        if not got.known and c.needs_module:
            return Identity(c.needs_module, "container")   # EDC16 .sgo, no module
        return got
    from .. import frf as _frf
    if _frf.detect(head):
        c = _frf.parse(raw, path)
        try:
            return identify(_frf.image(c).data)
        except Exception:
            cal = [b for b in c.blocks if getattr(b, "is_calibration", False)]
            return identify(cal[0].plaintext) if cal else Identity(UNKNOWN, "none")
    from .. import dim as _dim
    if head[:4] in _dim.MAGICS:
        return identify(_dim.external_flash(_dim.load(path)))
    return identify(raw)
