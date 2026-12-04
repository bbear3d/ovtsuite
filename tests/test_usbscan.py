# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""USB enumerations run one at a time (ovtsuite/flash/usbscan.py): overlapping
ones lost the HEX-USB+CAN from a device picker and crashed in libusb."""
import threading
import time

from ovtsuite.flash import ch34x, ftdi, openport, sm2usb, usbscan


def test_two_scans_never_overlap():
    inside, most = [0], [0]

    @usbscan.one_at_a_time
    def scan():
        inside[0] += 1
        most[0] = max(most[0], inside[0])
        time.sleep(0.02)
        inside[0] -= 1

    threads = [threading.Thread(target=scan) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert most[0] == 1


def test_a_scan_may_call_another():
    inner = usbscan.one_at_a_time(lambda: 7)
    assert usbscan.one_at_a_time(lambda: inner())() == 7


def test_every_enumeration_holds_the_lock():
    wrapper = usbscan.one_at_a_time(lambda: None).__code__
    for fn in (ftdi.list_d2xx_devices, ftdi.list_pyftdi_devices, openport.find_devices,
               openport.explain_absence, sm2usb.find_devices, sm2usb.explain_absence,
               ch34x.list_ch34x_devices):
        assert fn.__code__ is wrapper, fn
