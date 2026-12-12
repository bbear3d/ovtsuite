# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The global option "Override binary detection (expert use only)".

Before a write the flasher checks that the open file is recognisably an image
for the unit, and that it fits the unit. With the option on (Tools > Options >
Flasher; off by default) the write goes ahead without those checks, per unit:

* EDC15, EDC16: the calibration-structure recognition and the "checksums the
  app can correct" refusal.
* Climatronic: the question when no internal checksum is mapped.
* ZF6HP (TP 2.0): the question when the checksum layout cannot be read.
* VDO cluster: that the file is a recognised cluster EEPROM, the
  cluster-type mismatch prompt, and the C5 key-mismatch refusal (unless
  "Convert a file from another cluster" is ticked).

What stays checked, because the writer cannot work without it: file sizes
against the flash (a whole 512 KB / 1 MB / 2 MB image, a cluster EEPROM no
longer than the cluster's), and the variants the flasher cannot write at all
(an MSA15 / EDC15V image, a 1 MB EDC15).

When the file is not recognised its checksums cannot be corrected either, so
it is written exactly as it is. The risk is explained once, where the option
is switched on (the Options dialog), not in the flasher.
"""
from __future__ import annotations

#: the option's settings key (declared in :mod:`ovtsuite.options`)
KEY = "flash/override_detect"

#: the units whose write is guarded by file recognition
ECUS = ("EDC15", "EDC16", "Climatronic", "ZF6HP", "Cluster (VDO K-line)")

#: units with a write and no recognition check of their own to override: the
#: Cluster, ABS and Aisin TRx are read-only in the flasher (a 6HP28 write over
#: UDS has only its size check, which stays)
NO_CHECK = ("Cluster", "ABS", "Aisin TRx")

#: appended to a write confirmation while the option is on
CONFIRM_NOTE = ("\n\nBINARY DETECTION IS OVERRIDDEN (Tools > Options > Flasher): "
                "the file has not been checked to be an image for this control "
                "unit, and its checksums may be written as they are.")


def enabled() -> bool:
    """The global option is on."""
    try:
        from .. import options as _opt
        return bool(_opt.get(KEY))
    except Exception:                       # noqa: BLE001 - off when unreadable
        return False


def applies(ecu: str) -> bool:
    """True when ``ecu``'s write has a recognition check to override."""
    return ecu in ECUS


def active(ecu: str) -> bool:
    """The option is on and ``ecu``'s write has a check it overrides."""
    return enabled() and applies(ecu)


def confirm_note(on: bool) -> str:
    return CONFIRM_NOTE if on else ""
