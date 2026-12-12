#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Publish the open-source parts of this repository, and keep licence headers.

This repository is private and holds everything: the base app (open source,
MPL-2.0), the open-source modules (MPL-2.0, each in its own repository: the
VDO cluster module and the ZF 5HP module) and the closed-source control-unit modules (the module EULA,
``ovtsuite/modules/EULA.txt``). Its history carries all of them, so it is
never pushed anywhere public. This tool copies the open parts into separate
trees whose history starts fresh:

    python tools/export_public.py base DEST [--init] [--force]
        the base app: every file build.ownership() gives the base app, plus
        the root files, packaging, docs, tools and tests listed below

    python tools/export_public.py vdo|zf5hp DEST [--init] [--force]
        an open-source module: its package (ovtsuite/<id>/), the data it owns,
        the files OPEN_MODULES lists for it, and a README and LICENSE

    python tools/export_public.py headers [--check]
        put the SPDX licence header on every source file in THIS tree (MPL-2.0
        for base and open-module files, the EULA for closed-module files);
        --check lists the files that lack the right one and exits 1

    python tools/export_public.py list base|vdo|zf5hp
        print what an export would contain, and nothing else

An export copies the working tree's files (tracked, or new and not ignored),
gives every source file its header, and refuses to finish if anything that
must stay private would go out (see ``_leaks``). DEST must be empty, or an
earlier export (``--force`` replaces everything in it but ``.git``, so the
public clone can be refreshed and its changes reviewed with ``git diff``).
``--init`` makes DEST a new git repository with the export staged; nothing
is committed or pushed.

What to include outside ``ovtsuite/`` is listed here, not guessed: a file a
list does not name stays private. Review the "check before publishing" lines
an export prints; they name base files derived from reference material.
"""

import argparse
import fnmatch
import os
import re
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ovtsuite import branding, credits                          # noqa: E402
from ovtsuite.modules import api, build                         # noqa: E402

PKG = branding.PKG
SRC_PKG = os.path.join(ROOT, PKG)

# --------------------------------------------------------------- what goes out
#: Files outside the package that the base export carries (fnmatch globs on
#: repository paths). The package itself goes by build.ownership().
BASE_FILES = [
    "LICENSE", "LEGAL.md", "README.md", "CONTRIBUTING.md", "AGENTS.md",
    "pyproject.toml", "build.ps1", "build_linux.sh", "build_mac.sh",
    ".gitattributes", ".gitignore", ".github/FUNDING.yml",
    "packaging/*",
    "addons/README.md", "addons/addons.json",
    "docs/HELP.md", "docs/MODULES_PLAN.md", "docs/MODULE_SDK_DESIGN.md",
    "docs/OVT_CONTAINER.md", "docs/CONTAINERS.md", "docs/SEARCH.md",
    "docs/DEFINITION_CACHE.md", "docs/UPDATES.md", "docs/images/*",
    "tools/__init__.py", "tools/build_modules.py", "tools/collect_licenses.py",
    "tools/app_release.py", "tools/build_launchers.py",
    "tools/export_public.py", "tools/rename_package.py",
    "tools/make_file_icons.py", "tools/help_screenshots.py", "tools/help_shots/*",
    "tools/build_wiki.py", "tools/generate_layouts.py", "tools/build_search_index.py",
    "tools/mac_universalize.py",
    "tests/conftest.py", "tests/mock_*.py", "tests/logtune_sim.py",
]

#: Tests the base export leaves out although they import no module package:
#: they need a module's data or behaviour to pass.
BASE_TESTS_EXCLUDE = [
    "tests/test_p350_u8a7_kb.py",
    "tests/test_aisin09d.py",
    "tests/test_datalog_memchan.py",       # reads a private probe tool
    "tests/test_export_public.py",
    "tests/test_edc15_fnw_sets.py",        # private tools/add_soi_set_edc15.py
    "tests/test_eoi16_corrections.py",     # private tools/add_soicor_edc16.py
    "tests/test_eoi16_fuel.py",            # private tools/add_fuelcor_edc16.py
    "tests/_private_refs.py",              # where private reference files are
]

#: Files of the base export that only make sense with the private Reference/
#: folder beside them (a map of its file names).
REFERENCE_FILES_EXCLUDE = [
    "tools/help_shots/refs.json",
]

#: Base-package files that stay private: vendor-device firmware work and
#: research probes built on it. A test that names one is left out too.
PRIVATE_BASE_FILES = [
    "ovtsuite/flash/sm2_patch.py",         # an SM2 firmware patcher
    "ovtsuite/flash/sm2_gpt.py",           # SM2 vendor ioctl, found in its DLL
    "ovtsuite/flash/edc16_probes.py",      # research probes (off), incl. the SM2 test
    "ovtsuite/flash/hexcan.py",            # Ross-Tech HEX-USB+CAN: cipher + framing
    "ovtsuite/flash/hexcan_link.py",       # device discovery for the above
    "ovtsuite/flash/hexcan_kline.py",      # mode switching for the above
    "ovtsuite/flash/hexv2_link.py",        # Ross-Tech HEX-V2: framing + cipher
    "ovtsuite/definitions/olsx.py",        # WinOLS export decryption key
    "tools/sm2_dll_trace.py",              # Scanmatik vendor DLL IAT patch + spoof
]
_PRIVATE_BASE_NAMES = re.compile(
    r"\b(?:%s)\b" % "|".join(os.path.splitext(os.path.basename(p))[0]
                             for p in PRIVATE_BASE_FILES))

#: Lines from ``#<private>`` to ``#</private>`` (each on its own line) are
#: left out of an exported .ps1: the release steps that need the private
#: Reference/ folder (layout catalogue, delta-update and module archives), so
#: the public build script runs without it.
_PRIVATE_BLOCK = re.compile(r"^[ \t]*#<private>[ \t]*\r?\n.*?^[ \t]*#</private>[ \t]*\r?\n",
                            re.S | re.M)

#: A test that reads the private Reference/ folder, directly or through the
#: conftest helpers, or the private ``_private_refs``: the exports leave it
#: out. (Skipping when the files are absent is not enough: the test still
#: names them.)
_REF_TEST_USE = re.compile(
    r"""["']Reference["']|_private_refs|zf6hp_path|ZF6HP_REFERENCE|zf6hp_reference"""
    r"""|\bBINARIES\b|AISIN8_REFERENCE|WINOLS_SAMPLES""")

#: Extensions whose text is scrubbed of ``Reference/...`` mentions. Not .ps1:
#: build.ps1 uses the folder's name as a real path.
SCRUB_EXT = (".py", ".md", ".yaml", ".yml", ".txt", ".sh")
#: What a mention of a private reference file becomes.
SCRUB_TO = "private reference data"
#: ``Reference/Logs/some file.log`` -- the folder and what follows it as one
#: path (a name with spaces is cut at its first space: the words after it
#: stay, which reads acceptably; the check below finds none left).
_SEG = r"[\w\-*%{}$~@+](?:[\w.\-*%{}$~@+]*[\w\-*%{}$~@+])?"
_REF_MENTION = re.compile(
    r"Reference[/\\](?:%s(?:[/\\]%s)*[/\\]?)?" % (_SEG, _SEG))

#: The part of tests/conftest.py that finds the private Reference/ folder.
_CONFTEST_REF = re.compile(
    r"def _zf_reference\(\).*?(?=# --- the app's settings)", re.S)


def scrub_text(path: str, text: str) -> str:
    """``text`` of an exported file without mentions of the private
    Reference/ folder's files."""
    if path == "tests/conftest.py":
        text = _CONFTEST_REF.sub("", text)
        text = re.sub(r'"""Shared fixtures\. Chiefly:.*?"""',
                      '"""Shared fixtures."""', text, count=1, flags=re.S)
    if path.endswith(".ps1"):
        text = _PRIVATE_BLOCK.sub("", text)
    if path.endswith(SCRUB_EXT) and path != "tools/export_public.py":
        text = _REF_MENTION.sub(SCRUB_TO, text)
        text = re.sub(r"(`{1,2})%s\1" % SCRUB_TO, SCRUB_TO, text)   # not code
    return text


#: Files of the VDO export outside the module's own package and data.
VDO_FILES = [
    "tests/test_vdo.py", "tests/test_vdo_flash.py", "tests/test_vdo_sweep.py",
    "tests/test_vdo_c5_crypto.py", "tests/test_vdo_c5_tools.py",
    "tests/test_vdo_gui_c5.py",
]
VDO_ID = "vdo"

#: Files of the ZF 5HP export outside the module's own package. The K-line
#: flasher (ovtsuite/flash/zf5hp.py) and the identification
#: (ovtsuite/platforms/zf5hp.py) are base files, so test_flash_zf5hp.py stays
#: in the base export; test_zf5hp.py needs the module's checksum and tables.
ZF5HP_FILES = [
    "tests/test_zf5hp.py",
]
ZF5HP_ID = "zf5hp"

#: Never published, whatever a list above says.
NEVER = [
    "*.bin", "*.ori", "*.frf", "*.sgo", "*.odx", "*.a2l", "*.xdf", "*.kp",
    "*.ols", "*.dam", "*.hex", "*.s19", "*.pem", "*.p12", "*.pfx", "*.tgz",
    "*.zip", "*.cab", "*.7z", "*.tmp",
    "Reference/*", "tunes/*", "generated/*", "_incoming/*", "_to_delete/*",
    "_session_backups/*", "Claude outputs/*", "dist/*", "build/*",
    "packaging/drivers/*",
]
#: Allowed despite NEVER (the .frf outer keystream, published by VW_Flash).
ALLOWED = ["%s/data/frf.key" % PKG]
#: Text that must never appear in an exported file.
SECRET_TEXT = re.compile(rb"-----BEGIN (?:ENCRYPTED |OPENSSH |RSA |EC )?PRIVATE KEY-----")

#: Defense in depth on top of PRIVATE_BASE_FILES above: a hex-looking key
#: constant in an exported .py file -- either a long hex string assigned to
#: a *key*-named variable (the ``olsx.KEY`` shape) or four 32-bit hex
#: literals in a row (a packed 128-bit key, the TEA-cipher shape this
#: project's own cable/cipher code uses). A WARNING, not a hard refusal: a
#: run of hex literals can be legitimate (a CRC table, for instance), so
#: this flags a file for a human to read, rather than blocking export on it.
HEX_KEY_LIKE = re.compile(
    rb"(?i)\bkey\w*\s*=\s*(?:bytes\.fromhex\(\s*)?[\"'][0-9a-f]{32,}[\"']"
    rb"|(?:0x[0-9A-Fa-f]{8}\s*,\s*){3}0x[0-9A-Fa-f]{8}")

#: Names that published files must not mention (unreleased projects): one
#: regular expression a line, in a private file that is never exported. A
#: public checkout has no such file, and nothing is checked.
UNRELEASED_FILE = os.path.join(ROOT, "tools", "unreleased_names.txt")


def _unreleased():
    try:
        with open(UNRELEASED_FILE, encoding="utf-8") as fh:
            pats = [ln.strip() for ln in fh if ln.strip() and not ln.startswith("#")]
    except OSError:
        return None
    return re.compile("|".join("(?:%s)" % p for p in pats).encode(), re.I) if pats else None


#: Base files that are fine to publish only if their source material allows:
#: printed as a reminder by every base export.
#: (The de_en_* label tables were reviewed and are published: Bear,
#: 2026-10-12.)
REVIEW = []

# --------------------------------------------------------------- headers
_URL = "https://mozilla.org/MPL/2.0/"
_YEAR = credits.FIRST_YEAR
MPL_HEADER = [
    "SPDX-License-Identifier: MPL-2.0",
    "Copyright (c) %d %s" % (_YEAR, credits.AUTHOR),
    "This Source Code Form is subject to the terms of the Mozilla Public",
    "License, v. 2.0. If a copy of the MPL was not distributed with this",
    "file, You can obtain one at %s." % _URL,
]
EULA_HEADER = [
    "SPDX-License-Identifier: %s" % api.EULA_TERMS,
    "Copyright (c) %d %s. All rights reserved." % (_YEAR, credits.AUTHOR),
    "Closed source: licensed under the module licence agreement",
    "(ovtsuite/modules/EULA.txt), not under the MPL.",
]
#: Comment marker per source type (a file of any other type gets no header).
COMMENT = {".py": "#", ".spec": "#", ".ps1": "#", ".sh": "#", ".iss": ";"}


def _known_header_lines():
    out = set()
    for lines in (MPL_HEADER, EULA_HEADER):
        for c in set(COMMENT.values()):
            out.update("%s %s" % (c, ln) for ln in lines)
    return out


def header_for(owner: str, specs) -> list:
    """MPL for the base app and open-source modules, else the EULA."""
    if owner and api.terms(specs[owner].license) == api.EULA_TERMS:
        return EULA_HEADER
    return MPL_HEADER


def with_header(text: str, lines: list, comment: str) -> str:
    """``text`` with exactly one licence header, after any shebang / encoding
    line. A header already there (either kind) is replaced, so moving a file
    between open and closed is one run."""
    nl = "\r\n" if "\r\n" in text else "\n"
    body = text.split(nl) if text else []
    top = []
    while body and len(top) < 2 and (body[0].startswith("#!") or re.match(
            r"#.*coding[:=]", body[0])):
        top.append(body.pop(0))
    known = _known_header_lines()
    while body and body[0] in known:
        body.pop(0)
    head = ["%s %s" % (comment, ln) for ln in lines]
    return nl.join(top + head + body) + ("" if body else nl)


def has_header(text: str, lines: list, comment: str) -> bool:
    want = ["%s %s" % (comment, ln) for ln in lines]
    got = text.splitlines()
    while got and (got[0].startswith("#!") or re.match(r"#.*coding[:=]", got[0])):
        got.pop(0)
    return got[:len(want)] == want


# --------------------------------------------------------------- selection
def _git_files() -> list:
    """Tracked files plus new ones git does not ignore, that exist on disk."""
    out = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=ROOT).decode("utf-8")
    return sorted(p for p in set(out.split("\0"))
                  if p and os.path.isfile(os.path.join(ROOT, p)))


def _match(path: str, globs) -> bool:
    return any(fnmatch.fnmatchcase(path, g) for g in globs)


def _module_import(specs):
    ids = "|".join(sorted(specs))
    pkgs = PKG
    return re.compile(
        r"\b(?:%s)[./](?:%s)\b|from\s+(?:%s|\.\.?)\s+import\s+[^\n]*\b(?:%s)\b"
        % (pkgs, ids, PKG, ids))


def _reads_reference(p: str) -> bool:
    """A test that reads the private Reference/ folder (see _REF_TEST_USE)."""
    if not (p.startswith("tests/") and p.endswith(".py")) or p == "tests/conftest.py":
        return False
    with open(os.path.join(ROOT, p), encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    return bool(_REF_TEST_USE.search(text) or _PRIVATE_BASE_NAMES.search(text))


def select(which: str):
    """(paths to export, {path: owner}) for 'base' or an open module's id."""
    specs = build._specs(SRC_PKG)
    owners = build.ownership(SRC_PKG, specs)
    files = _git_files()
    out = []
    pkg_owner = {}
    imports = _module_import(specs)
    for p in files:
        if p in REFERENCE_FILES_EXCLUDE or p in PRIVATE_BASE_FILES or _reads_reference(p):
            continue
        if p.startswith(PKG + "/"):
            rel = p[len(PKG) + 1:]
            if rel not in owners:
                continue                       # __pycache__, .tmp: not walked
            owner = owners[rel]
            pkg_owner[p] = owner
            if (which == "base" and not owner) or (which != "base" and owner == which):
                out.append(p)
            continue
        if which != "base":
            if _match(p, OPEN_MODULES[which]["files"]):
                out.append(p)
                pkg_owner[p] = which
            continue
        if any(_match(p, m["files"]) for m in OPEN_MODULES.values()):
            continue                           # an open module's own file
        if p.startswith("tests/") and p.endswith(".py") and not _match(p, BASE_FILES):
            if p in BASE_TESTS_EXCLUDE:
                continue
            with open(os.path.join(ROOT, p), encoding="utf-8", errors="replace") as fh:
                if imports.search(fh.read()):
                    continue
            out.append(p)
            pkg_owner[p] = ""
            continue
        if _match(p, BASE_FILES):
            out.append(p)
            pkg_owner[p] = ""
    return sorted(out), pkg_owner, specs


def _leaks(which: str, paths, owners) -> list:
    """Everything that must not go out in this export."""
    bad = []
    unreleased = _unreleased()
    for p in paths:
        if _match(p, NEVER) and p not in ALLOWED:
            bad.append("%s: a private kind of file" % p)
        owner = owners.get(p, "")
        if which == "base" and owner:
            bad.append("%s: belongs to the %s module" % (p, owner))
        if which != "base" and owner != which:
            bad.append("%s: not part of the %s module" % (p, OPEN_MODULES[which]["name"]))
        with open(os.path.join(ROOT, p), "rb") as fh:
            data = fh.read()
        if SECRET_TEXT.search(data):
            bad.append("%s: contains a private key" % p)
        if unreleased is not None and unreleased.search(data):
            bad.append("%s: names an unreleased project" % p)
    return bad


def _warnings(which: str, paths) -> list:
    out = []
    if not branding.SOURCE_URL:
        out.append("branding.SOURCE_URL is empty: set it to the public repository's "
                   "URL (MPL-2.0 section 3.2 needs the binaries to say where the "
                   "source is)")
    eula = os.path.join(SRC_PKG, "modules", "EULA.txt")
    with open(eula, encoding="utf-8") as fh:
        if "[JURISDICTION]" in fh.read():
            out.append("ovtsuite/modules/EULA.txt still says [JURISDICTION]")
    if which == "base":
        for glob, why in REVIEW:
            hits = [p for p in paths if fnmatch.fnmatchcase(p, glob)]
            if hits:
                out.append("check before publishing: %s (%d file(s)) -- %s"
                           % (glob, len(hits), why))
    for p in paths:
        if not p.endswith(".py"):
            continue
        with open(os.path.join(ROOT, p), "rb") as fh:
            if HEX_KEY_LIKE.search(fh.read()):
                out.append("%s: has a hex-looking key constant -- make sure it "
                           "is not meant to stay private" % p)
    return out


# --------------------------------------------------------------- writing
def _clear(dest: str) -> None:
    """Every file in ``dest`` but ``.git`` goes; then the folders left empty.
    A folder Windows will not remove (Explorer, a sync client or an antivirus
    holding it open: "Access is denied") is left empty -- the copy refills
    it, and git does not track empty folders anyway."""
    for name in os.listdir(dest):
        if name == ".git":
            continue
        p = os.path.join(dest, name)
        if os.path.isdir(p) and not os.path.islink(p):
            for d, _dirs, files in os.walk(p):
                for f in files:
                    os.remove(os.path.join(d, f))
            for d, _dirs, _files in sorted(os.walk(p), key=lambda w: -len(w[0])):
                try:
                    os.rmdir(d)
                except OSError:
                    pass
        else:
            os.remove(p)


def _copy(paths, owners, specs, dest: str) -> None:
    for p in paths:
        src = os.path.join(ROOT, p)
        dst = os.path.join(dest, *p.split("/"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        ext = os.path.splitext(p)[1]
        if ext in COMMENT:
            with open(src, encoding="utf-8", newline="") as fh:
                text = scrub_text(p, fh.read())
            lines = header_for(owners.get(p, ""), specs)
            with open(dst, "w", encoding="utf-8", newline="") as fh:
                fh.write(with_header(text, lines, COMMENT[ext]))
        elif ext in SCRUB_EXT:
            with open(src, encoding="utf-8", newline="") as fh:
                text = scrub_text(p, fh.read())
            with open(dst, "w", encoding="utf-8", newline="") as fh:
                fh.write(text)
        else:
            shutil.copy2(src, dst)


VDO_README = """# OVT-Suite VDO Cluster module

The VDO instrument-cluster module for [OVT-Suite]({source}): cluster EEPROM
definitions and checksums, the speedometer and needle-sweep tools, and the
sweep-patch library.

## Licence

This module is free software under the Mozilla Public License 2.0 (`LICENSE`,
and `ovtsuite/vdo/LICENSE.txt`, which travels in the built package).

The needle-sweep patches in `ovtsuite/data/cluster_sweep_patches.json` are
third-party work, published unchanged under their authors' own licences
(LGPL-3.0, MIT, Apache-2.0, or freely with permission); each patch names its
author, licence and source, and the licence texts are the
`ovtsuite/data/cluster_sweep_LICENSE-*.txt` files beside it. Those licences,
not the MPL, govern the patches. They run on the cluster, not in the app.

## Building

The module is laid out exactly as it sits inside the OVT-Suite source tree.
Copy this repository's files over a checkout of the base app (same paths),
then:

    python tools/build_modules.py packages --modules vdo --unsigned

That writes `dist/modules/vdo-<version>.ovtmod`. A module you build is not
signed with the official key, so the app loads it only with **Allow unsigned
modules (development)** ticked in Tools > Modules... (or `OVT_ALLOW_UNSIGNED=1`).

Run its tests from the combined tree:

    python -m pytest tests/test_vdo.py tests/test_vdo_sweep.py tests/test_vdo_flash.py tests/test_vdo_c5_crypto.py tests/test_vdo_c5_tools.py -q

## Trademarks and legal use

VDO and Continental, Volkswagen and Audi are trademarks of their owners; this
project is not affiliated with or endorsed by them. Editing a cluster's EEPROM
can make it unusable and can change the odometer; altering a vehicle's recorded
mileage is illegal in most countries. See `LEGAL.md` in the base app.
"""


ZF5HP_README = """# OVT-Suite ZF 5HP module

The ZF 5HP transmission module for [OVT-Suite]({source}): the ZF 5HP19 (VW
"01V") and 5HP24/24A (VW "01L") Bosch TCUs -- the CRC-16/XMODEM checksum and
the calibration tables, which the module finds structurally in the image
itself (ZF's self-describing maps). It bundles no definition file: no WinOLS
map pack or other third-party definition is part of it.

Identification, the `.sgo` container decode and the experimental K-line
flasher are part of the base app, not of this module.

## Licence

This module is free software under the Mozilla Public License 2.0 (`LICENSE`,
and `ovtsuite/zf5hp/LICENSE.txt`, which travels in the built package).

## Building

The module is laid out exactly as it sits inside the OVT-Suite source tree.
Copy this repository's files over a checkout of the base app (same paths),
then:

    python tools/build_modules.py packages --modules zf5hp --unsigned

That writes `dist/modules/zf5hp-<version>.ovtmod`. A module you build is not
signed with the official key, so the app loads it only with **Allow unsigned
modules (development)** ticked in Tools > Modules... (or `OVT_ALLOW_UNSIGNED=1`).
The signed package ships with the OVT-Suite releases.

Run its tests from the combined tree:

    python -m pytest tests/test_zf5hp.py -q

Most of them open reference images that are not published, and are skipped
without them.

## Trademarks and legal use

ZF, Volkswagen and Audi are trademarks of their owners; this project is not
affiliated with or endorsed by them. A wrong calibration can damage a
transmission and change how the vehicle drives. See `LEGAL.md` in the base app.
"""

#: The open-source modules, each exported to its own repository.
OPEN_MODULES = {
    VDO_ID: {"name": "VDO", "files": VDO_FILES, "readme": VDO_README},
    ZF5HP_ID: {"name": "ZF 5HP", "files": ZF5HP_FILES, "readme": ZF5HP_README},
}


def _write_module_extras(which: str, dest: str) -> None:
    readme = OPEN_MODULES[which]["readme"]
    with open(os.path.join(dest, "README.md"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(readme.format(source=branding.SOURCE_URL or "the base app"))
    shutil.copy2(os.path.join(ROOT, "LICENSE"), os.path.join(dest, "LICENSE"))
    with open(os.path.join(dest, ".gitignore"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write("__pycache__/\n*.py[cod]\n.pytest_cache/\ndist/\nbuild/\n")


def export(which: str, dest: str, force: bool = False, init: bool = False) -> int:
    paths, owners, specs = select(which)
    bad = _leaks(which, paths, owners)
    if bad:
        print("REFUSED -- these would go out:\n  " + "\n  ".join(bad))
        return 1
    dest = os.path.abspath(dest)
    if os.path.realpath(dest).startswith(os.path.realpath(ROOT) + os.sep) or \
            os.path.realpath(dest) == os.path.realpath(ROOT):
        print("REFUSED -- DEST must be outside this repository")
        return 1
    os.makedirs(dest, exist_ok=True)
    left = [n for n in os.listdir(dest) if n != ".git"]
    if left and not force:
        print("REFUSED -- %s is not empty (use --force to replace an earlier export)" % dest)
        return 1
    _clear(dest)
    _copy(paths, owners, specs, dest)
    if which != "base":
        _write_module_extras(which, dest)
    print("exported %d files to %s" % (len(paths), dest))
    for w in _warnings(which, paths):
        print("WARNING: " + w)
    if init:
        if not os.path.isdir(os.path.join(dest, ".git")):
            subprocess.check_call(["git", "init", "-q", "-b", "main"], cwd=dest)
        subprocess.check_call(["git", "add", "-A"], cwd=dest)
        print("git repository ready in %s, export staged (nothing committed)" % dest)
    return 0


def headers(check: bool) -> int:
    """Header every source file of the package (by owner) and every other
    source file an export publishes. Private tools and tests are left alone."""
    specs = build._specs(SRC_PKG)
    owners = build.ownership(SRC_PKG, specs)
    public = {}
    for which in ("base",) + tuple(OPEN_MODULES):
        paths, own, _s = select(which)
        public.update((p, own.get(p, "")) for p in paths)
    wrong = []
    for p in _git_files():
        ext = os.path.splitext(p)[1]
        if ext not in COMMENT:
            continue
        if p.startswith(PKG + "/"):
            rel = p[len(PKG) + 1:]
            if rel not in owners:
                continue
            owner = owners[rel]
        elif p in public:
            owner = public[p]
        else:
            continue
        lines = header_for(owner, specs)
        path = os.path.join(ROOT, p)
        with open(path, encoding="utf-8", newline="") as fh:
            text = fh.read()
        if has_header(text, lines, COMMENT[ext]):
            continue
        wrong.append(p)
        if not check:
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write(with_header(text, lines, COMMENT[ext]))
    if check:
        if wrong:
            print("missing or wrong licence header:\n  " + "\n  ".join(wrong))
            return 1
        print("every source file has its licence header")
        return 0
    print("headed %d file(s)" % len(wrong))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("base",) + tuple(OPEN_MODULES):
        s = sub.add_parser(name)
        s.add_argument("dest")
        s.add_argument("--force", action="store_true")
        s.add_argument("--init", action="store_true")
    s = sub.add_parser("headers")
    s.add_argument("--check", action="store_true")
    s = sub.add_parser("list")
    s.add_argument("which", choices=("base",) + tuple(OPEN_MODULES))
    a = ap.parse_args(argv)
    if a.cmd == "headers":
        return headers(a.check)
    if a.cmd == "list":
        paths, owners, _specs = select(a.which)
        print("\n".join(paths))
        bad = _leaks(a.which, paths, owners)
        for b in bad:
            print("LEAK: " + b)
        return 1 if bad else 0
    return export(a.cmd, a.dest, a.force, a.init)


if __name__ == "__main__":
    sys.exit(main())
