# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The BDM-100 as the flasher's port picker sees it: is one on USB, and can it be opened.

A BDM-100 is listed whenever it is on the bus, whatever driver it has, so that a
user whose Windows has none for it is told so (and offered the fix) instead of
seeing an empty list:

* ``ready``         -- libusb can open it;
* ``needs_driver``  -- Windows: it is on the bus but no WinUSB driver is bound to it
  (libusb cannot open a device on any other driver, and the vendor's own driver
  is 32-bit only);
* ``no_access``     -- Linux/macOS: it is there but this user may not open it (the
  udev rules, ``packaging/linux/70-ovtsuite.rules``, grant that).

On Windows the fix is Microsoft's own WinUSB driver bound to this one device by
the driver script that ships with the OpenPort / SM2 driver add-on
(``packaging/j2534_driver/j2534_driver.ps1 -Only bdm100``): no driver file or
certificate is added. :func:`install_driver` runs it elevated.
"""
import os
import subprocess
import sys
import tempfile
from typing import List, Optional, Tuple

from .. import branding
from . import bdm100 as B

READY, NEEDS_DRIVER, NO_ACCESS = "ready", "needs_driver", "no_access"


class BdmDevice:
    """A port-combo entry for a BDM-100. ``str()`` is stable (the picker keys its
    remembered choice on it), whatever the state."""

    def __init__(self, state: str = READY, detail: str = ""):
        self.state = state
        self.detail = detail

    def __str__(self):
        return "bdm100"

    def __repr__(self):
        return "<BdmDevice %s>" % self.state

    @property
    def ready(self) -> bool:
        return self.state == READY

    @property
    def label(self) -> str:
        return {READY: "BDM-100 (USB)",
                NEEDS_DRIVER: "BDM-100 (USB) - driver needed",
                NO_ACCESS: "BDM-100 (USB) - no permission"}[self.state]


def is_bdm(data) -> bool:
    return isinstance(data, BdmDevice)


def _find():
    try:
        from . import libusb_dll
        libusb_dll.prepare()
        import usb.core
        return usb.core.find(idVendor=B.VID, idProduct=B.PID)
    except Exception:
        return None


def scan() -> Optional[BdmDevice]:
    """The BDM-100 on USB and what state it is in, or None when there is none."""
    seen = None                                         # the OS's own list of what is plugged in
    if os.name == "nt":
        try:
            from . import usbpresent
            usbpresent.invalidate()
            seen = (B.VID, B.PID) in usbpresent.present_ids()
        except Exception:
            seen = None
    dev = _find()
    if dev is None:
        if seen:
            return BdmDevice(NEEDS_DRIVER, "Windows sees a BDM-100 but libusb cannot reach it")
        return None
    if os.name == "nt":
        try:
            dev.get_active_configuration()
        except NotImplementedError:
            return BdmDevice(NEEDS_DRIVER, "no WinUSB driver is bound to the BDM-100")
        except Exception:
            pass
        return BdmDevice(READY)
    try:
        import usb.core
        try:
            dev.get_active_configuration()
        except usb.core.USBError as ex:
            if getattr(ex, "errno", None) in (13, 1):   # EACCES / EPERM
                return BdmDevice(NO_ACCESS, str(ex))
    except Exception:
        pass
    return BdmDevice(READY)


def list_devices() -> List[Tuple[BdmDevice, str]]:
    """(data, label) for the port picker: one entry when a BDM-100 is on USB."""
    dev = scan()
    return [(dev, dev.label)] if dev is not None else []


def no_access_hint() -> str:
    """What to tell a user who cannot open the device, for this platform."""
    if sys.platform.startswith("linux"):
        return ("This user may not open the BDM-100. Install the %s udev rules "
                "(packaging/linux/install-udev-rules.sh) and unplug and replug it."
                % branding.APP_NAME)
    return "This user may not open the BDM-100 (a USB permission problem)."


# ------------------------------------------------------------ the Windows driver

SCRIPT = "j2534_driver.ps1"


def driver_script() -> Optional[str]:
    """Where the driver script is: next to the app, in a source checkout's
    ``packaging/j2534_driver``, or where the OpenPort / SM2 driver add-on installed it."""
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(os.path.dirname(here))
    exe_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else None
    cands = []
    if exe_dir:
        # a frozen app: the PyInstaller data dir (the app's own copy), then beside the exe
        # and the driver add-on's folder
        bundle = getattr(sys, "_MEIPASS", None)
        if bundle:
            cands.append(os.path.join(bundle, "drivers", SCRIPT))
        cands += [os.path.join(exe_dir, "drivers", SCRIPT), os.path.join(exe_dir, SCRIPT),
                  os.path.join(exe_dir, "usbdriver", SCRIPT)]
    cands.append(os.path.join(root, "packaging", "j2534_driver", SCRIPT))
    if os.name == "nt":
        try:
            import winreg
            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                    try:
                        with winreg.OpenKey(hive, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
                                                  "\\" + branding.APP_NAME + ".J2534Driver_is1", 0,
                                                  winreg.KEY_READ | view) as k:
                            cands.append(os.path.join(winreg.QueryValueEx(k, "InstallLocation")[0], SCRIPT))
                    except OSError:
                        pass
        except ImportError:
            pass
    return next((c for c in cands if os.path.isfile(c)), None)


def parse_result(text: str) -> Tuple[bool, str]:
    """(ok, message) from the script's ``-Out`` lines."""
    bound, failed, none = [], [], False
    for line in text.splitlines():
        f = line.strip().split("|")
        if f[0] == "BOUND":
            bound.append(f[1] if len(f) > 1 else "")
        elif f[0] == "FAILED":
            failed.append(f[2] if len(f) > 2 else "unknown reason")
        elif f[0] == "NONE":
            none = True
    if bound and not failed:
        return True, "The driver is installed."
    if failed:
        return False, "Windows would not bind the driver: %s" % "; ".join(failed)
    if none:
        return False, "No BDM-100 is plugged in."
    return False, "The driver script reported nothing to do. The BDM-100 may already be on another driver."


def install_driver() -> Tuple[bool, str]:
    """Bind WinUSB to the BDM-100 (Windows; the user is asked for administrator
    rights). Blocks until the script is done. -> (ok, message for the user)."""
    if os.name != "nt":
        return False, no_access_hint()
    script = driver_script()
    if script is None:
        return False, ("The driver script (%s) was not found. It comes with the %s "
                       "OpenPort / SM2 driver add-on: install that, then try again."
                       % (SCRIPT, branding.APP_NAME))
    # The result file is made here, in the temp folder itself (not in a mkdtemp folder,
    # whose permissions are private to this process): the elevated script rewrites it in
    # place, so this process can still read it afterwards.
    fd, out = tempfile.mkstemp(prefix="ovt-bdm-", suffix=".txt")
    os.close(fd)
    args = ["'-NoProfile'", "'-ExecutionPolicy'", "'Bypass'", "'-File'", "'%s'" % script.replace("'", "''"),
            "'-Action'", "'install'", "'-Only'", "'bdm100'", "'-Out'", "'%s'" % out.replace("'", "''")]
    cmd = ("Start-Process -FilePath powershell -Verb RunAs -Wait -WindowStyle Hidden "
           "-ArgumentList %s" % ",".join(args))
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd],
                           capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.SubprocessError) as ex:
        return False, "Could not run the driver script: %s" % ex
    if r.returncode != 0 and not (os.path.isfile(out) and os.path.getsize(out)):
        try:
            os.remove(out)
        except OSError:
            pass
        return False, "The driver install was cancelled (Windows asks for administrator rights)."
    try:
        with open(out, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return False, "The driver script left no result; the install may have been cancelled."
    finally:
        try:
            os.remove(out)
        except OSError:
            pass
    if not text.strip():
        return False, "The driver install was cancelled (Windows asks for administrator rights)."
    try:
        from . import usbpresent
        usbpresent.invalidate()
    except Exception:
        pass
    return parse_result(text)
