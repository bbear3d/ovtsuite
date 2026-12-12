#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Make the compiled libraries of a macOS build environment universal2.

``pip`` installs, on a Mac, the wheel of that Mac's own architecture, and many
packages publish no universal2 wheel (``cffi``, ``numpy``, ...). A universal2
app (``build_mac.sh --arch universal2``) needs every compiled file in it to
hold both an arm64 and an x86_64 slice, so this tool, run with the build
environment's Python::

    <venv>/bin/python tools/mac_universalize.py [--check]

finds every single-architecture Mach-O file (``.so``, ``.dylib``, executables)
that an installed package owns, downloads the wheel of the same version for
the other architecture (``pip download``, nothing is installed) and joins the
two files with ``lipo -create``. A package with no wheel for the other
architecture is named, and the exit status is 1 (``build_mac.sh`` stops
there). Running it again does nothing: a file that holds both is left alone.

``--check`` only lists what would be joined. macOS only (it uses ``lipo``).
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections import defaultdict
from typing import Dict, Iterable, List, Optional, Tuple

ARCHS = ("arm64", "x86_64")

#: Packages that only run at build time (they compile the closed modules,
#: freeze the app, install things) and are never collected into the app, so
#: their single-architecture libraries are left as they are. Should one of them
#: end up in the bundle anyway, ``build_mac.sh``'s own architecture check names it.
BUILD_TOOLS = frozenset((
    "cython", "setuptools", "pip", "wheel", "pyinstaller", "pyinstaller-hooks-contrib",
    "altgraph", "macholib", "packaging", "pytest", "pluggy", "iniconfig",
))


def is_build_tool(name: str) -> bool:
    return name.lower().replace("_", "-").replace(".", "-") in BUILD_TOOLS

#: the first four bytes of a single-architecture 64-bit Mach-O file (little
#: endian), and of a fat one (big endian, as ``lipo`` writes it)
_THIN_MAGIC = (b"\xcf\xfa\xed\xfe",)
_FAT_MAGIC = (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf")


def other_arch(arch: str) -> str:
    return "x86_64" if arch == "arm64" else "arm64"


def platform_tags(arch: str) -> List[str]:
    """Every macOS platform tag a wheel for ``arch`` may carry (for
    ``pip download --platform``): its own and ``universal2``, for each macOS
    version from 10.4 to 27."""
    versions = [(10, m) for m in range(4, 17)] + [(M, 0) for M in range(11, 28)]
    tags = []
    for a in (arch, "universal2"):
        tags += ["macosx_%d_%d_%s" % (M, m, a) for M, m in versions]
    return tags


def is_thin_macho(path: str) -> bool:
    """``path`` starts like a single-architecture Mach-O file."""
    try:
        with open(path, "rb") as f:
            return f.read(4) in _THIN_MAGIC
    except OSError:
        return False


def is_fat_macho(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(4) in _FAT_MAGIC
    except OSError:
        return False


def lipo_archs(path: str) -> List[str]:
    r = subprocess.run(["lipo", "-archs", path], capture_output=True, text=True)
    return r.stdout.split() if r.returncode == 0 else []


def wheel_member(names: Iterable[str], rel: str) -> Optional[str]:
    """The member of a wheel (``names``) that installs as ``rel``, the path
    relative to site-packages: the same path, or the same one under the
    wheel's ``<name>.data/platlib/`` (or ``purelib``) folder."""
    rel = rel.replace("\\", "/")
    for n in names:
        if n == rel:
            return n
        head, sep, tail = n.partition(".data/")
        if sep and "/" not in head:
            for kind in ("platlib/", "purelib/"):
                if tail == kind + rel:
                    return n
    return None


def owned_files(site: str) -> Dict[str, Tuple[str, str]]:
    """Every installed file as ``{path relative to site-packages: (distribution
    name, version)}``, from the packages' own file lists."""
    from importlib import metadata
    out: Dict[str, Tuple[str, str]] = {}
    for dist in metadata.distributions(path=[site]):
        name = dist.metadata["Name"]
        if not name or not dist.files:
            continue
        for f in dist.files:
            out[str(f).replace("\\", "/")] = (name, dist.version)
    return out


def thin_files(site: str, owners: Dict[str, Tuple[str, str]]):
    """``({distribution: [(relative path, its architecture)]}, [unowned thin
    files])`` for every single-architecture compiled file under ``site``."""
    by_dist: Dict[Tuple[str, str], List[Tuple[str, str]]] = defaultdict(list)
    unowned: List[str] = []
    for root, _dirs, files in os.walk(site):
        for fn in files:
            p = os.path.join(root, fn)
            if os.path.islink(p) or not (
                    fn.endswith((".so", ".dylib")) or os.access(p, os.X_OK)):
                continue
            if not is_thin_macho(p):
                continue
            archs = lipo_archs(p)
            if len(archs) != 1:
                continue
            rel = os.path.relpath(p, site).replace(os.sep, "/")
            if rel in owners:
                by_dist[owners[rel]].append((rel, archs[0]))
            else:
                unowned.append(rel)
    return by_dist, unowned


def download_wheel(name: str, version: str, arch: str, dest: str) -> Optional[str]:
    """The wheel of ``name`` ``version`` for ``arch`` on this interpreter's
    Python (``pip download``, no dependencies), or None when there is none."""
    py = "%d.%d" % sys.version_info[:2]
    cmd = [sys.executable, "-m", "pip", "download", "--quiet", "--no-deps",
           "--only-binary=:all:", "--dest", dest,
           "--python-version", py, "--implementation", "cp",
           "--abi", "cp%d%d" % sys.version_info[:2], "--abi", "abi3", "--abi", "none"]
    for t in platform_tags(arch):
        cmd += ["--platform", t]
    cmd.append("%s==%s" % (name, version))
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        return None
    wheels = [os.path.join(dest, f) for f in os.listdir(dest) if f.endswith(".whl")]
    return wheels[0] if wheels else None


def merge(thin: str, other: str, want: str, work: str) -> None:
    """Replace the single-architecture file ``thin`` by one holding its own
    slice and the ``want`` slice of ``other`` (thin or fat)."""
    slice_ = other
    if len(lipo_archs(other)) > 1:
        slice_ = os.path.join(work, "slice")
        subprocess.run(["lipo", other, "-thin", want, "-output", slice_], check=True)
    out = os.path.join(work, "merged")
    subprocess.run(["lipo", "-create", thin, slice_, "-output", out], check=True)
    shutil.copymode(thin, out)
    os.replace(out, thin)
    # the joined file's old signature no longer matches it
    subprocess.run(["codesign", "--force", "--sign", "-", thin],
                   capture_output=True, text=True)


def universalize(site: str, check: bool = False) -> int:
    owners = owned_files(site)
    by_dist, unowned = thin_files(site, owners)
    if not by_dist and not unowned:
        print("   every compiled library already holds arm64 and x86_64")
        return 0
    failed: List[str] = []
    for (name, version), files in sorted(by_dist.items()):
        have = {a for _r, a in files}
        if len(have) != 1:
            failed.append("%s %s: slices of both kinds in single files" % (name, version))
            continue
        want = other_arch(next(iter(have)))
        if is_build_tool(name):
            print("   %s %s: build tool, not bundled - left as it is" % (name, version))
            continue
        print("   %s %s: %d file(s) %s only -> add %s"
              % (name, version, len(files), next(iter(have)), want))
        if check:
            continue
        with tempfile.TemporaryDirectory(prefix="ovt-univ-") as tmp:
            wheel = download_wheel(name, version, want, os.path.join(tmp, "whl"))
            if wheel is None:
                failed.append("%s %s: no %s wheel of this version for Python %d.%d"
                              % (name, version, want, *sys.version_info[:2]))
                continue
            wname = os.path.basename(wheel)
            with zipfile.ZipFile(wheel) as z:
                names = z.namelist()
                for rel, _a in files:
                    member = wheel_member(names, rel)
                    if member is None:
                        failed.append("%s %s: %s is not in the wheel %s" % (name, version, rel, wname))
                        continue
                    other = os.path.join(tmp, "other-" + os.path.basename(rel))
                    with z.open(member) as src, open(other, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    if want not in lipo_archs(other):
                        failed.append("%s %s: %s has no %s slice in the %s wheel"
                                      % (name, version, rel, want, want))
                        continue
                    target = os.path.join(site, rel)
                    merge(target, other, want, tmp)
                    if sorted(lipo_archs(target)) != sorted(ARCHS):
                        failed.append("%s %s: %s still has only %s after the join"
                                      % (name, version, rel, " ".join(lipo_archs(target))))
    for rel in unowned:
        failed.append("%s: no installed package owns it, so no wheel to take the other slice from" % rel)
    if failed:
        print("   NOT universal2:")
        for f in failed:
            print("     " + f)
        return 1
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true",
                    help="only list what would be joined")
    ap.add_argument("--site", help="the site-packages folder (default: this interpreter's)")
    args = ap.parse_args(argv)
    if sys.platform != "darwin":
        print("mac_universalize: macOS only (it uses lipo)", file=sys.stderr)
        return 2
    import sysconfig
    site = args.site or sysconfig.get_paths()["purelib"]
    return universalize(site, check=args.check)


if __name__ == "__main__":
    sys.exit(main())
