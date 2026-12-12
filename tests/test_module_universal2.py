# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""A macOS module package built universal2 (both slices) is tagged
``macosx_universal2`` and runs on an Apple-silicon and on an Intel app; one
built for a single architecture still runs only on that one."""
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ovtsuite.modules import package as P  # noqa: E402


def _on(monkeypatch, tag):
    monkeypatch.setattr(P, "platform_tag", lambda: tag)


def test_a_universal2_package_fits_either_mac(monkeypatch):
    for here in ("macosx_arm64", "macosx_x86_64"):
        _on(monkeypatch, here)
        assert P.platform_fits(P.UNIVERSAL2) and P.platform_fits(here)
        assert P.name_fits("edc16-1.2.0-cp313-macosx_universal2.ovtmod") or P.python_tag() != "cp313"
    _on(monkeypatch, "macosx_arm64")
    assert not P.platform_fits("macosx_x86_64")           # a single-architecture one: its own
    _on(monkeypatch, "macosx_x86_64")
    assert not P.platform_fits("macosx_arm64")


def test_a_universal2_package_does_not_fit_another_os(monkeypatch):
    for here in ("win_amd64", "linux_x86_64"):
        _on(monkeypatch, here)
        assert not P.platform_fits(P.UNIVERSAL2)


def test_incompatible_follows_the_same_rule(monkeypatch):
    man = types.SimpleNamespace(python=P.python_tag(), platform=P.UNIVERSAL2, name="Bosch EDC16")
    _on(monkeypatch, "macosx_arm64")
    assert P.incompatible(man) == ""
    _on(monkeypatch, "linux_x86_64")
    assert "macOS (Apple silicon and Intel)" in P.incompatible(man)


def test_a_universal2_build_is_tagged_so(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("OVTSUITE_ARCH", "universal2")
    assert P.build_platform_tag() == P.UNIVERSAL2
    monkeypatch.setenv("OVTSUITE_ARCH", "arm64")
    assert P.build_platform_tag() == P.platform_tag()
    monkeypatch.setenv("OVTSUITE_ARCH", "")
    assert P.build_platform_tag() == P.platform_tag()


def test_other_systems_ignore_the_variable(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("OVTSUITE_ARCH", "universal2")
    assert P.build_platform_tag() == P.platform_tag()


def test_the_compile_cache_is_per_arch_flags(monkeypatch):
    from ovtsuite.modules import native
    try:
        import Cython  # noqa: F401
    except ImportError:
        return
    monkeypatch.setenv("ARCHFLAGS", "-arch x86_64")
    a = native._cache_key("ovtsuite", "edc16/x.py", b"x = 1")
    monkeypatch.setenv("ARCHFLAGS", "-arch arm64 -arch x86_64")
    assert native._cache_key("ovtsuite", "edc16/x.py", b"x = 1") != a


# the 0.6.0 release's module packages as named on GitHub: every build must find its own
_RELEASE_PACKAGES = (
    [f"{m}-{v}-{tag}.ovtmod"
     for m, v in (("edc15", "1.2.0"), ("edc16", "1.2.0"), ("edc17", "0.1.0"))
     for tag in ("cp313-win_amd64", "cp311-linux_x86_64", "cp313-macosx_universal2")]
    + ["zf5hp-0.1.1.ovtmod", "vdo-0.2.0.ovtmod"])


def _available(monkeypatch, py, plat):
    from ovtsuite import updates as U
    monkeypatch.setattr(P, "python_tag", lambda: py)
    monkeypatch.setattr(P, "platform_tag", lambda: plat)
    rel = U.Release("v0.6.0", "0.6.0", "OVT-Suite 0.6.0", "", "",
                    [U.Asset(n, 1, "https://example.invalid/" + n) for n in _RELEASE_PACKAGES])
    return U.available_modules([rel], [])


def test_every_build_finds_every_published_module(monkeypatch):
    # (the interpreter and platform of the Windows, Linux and the two kinds of Mac build)
    for py, plat in (("cp313", "win_amd64"), ("cp311", "linux_x86_64"),
                     ("cp313", "macosx_arm64"), ("cp313", "macosx_x86_64")):
        avail = _available(monkeypatch, py, plat)
        got = {mid: choices[0].package.name for (mid, var), choices in avail.items()
               if var == "full"}
        assert set(got) == {"edc15", "edc16", "edc17", "zf5hp", "vdo"}, (py, plat, got)
        for mid in ("edc15", "edc16", "edc17"):
            want = {"win_amd64": "win_amd64", "linux_x86_64": "linux_x86_64"}.get(
                plat, "macosx_universal2")
            assert got[mid].endswith("-%s-%s.ovtmod" % (py, want)), (plat, got[mid])


def test_another_python_finds_no_compiled_module(monkeypatch):
    avail = _available(monkeypatch, "cp312", "win_amd64")
    assert {mid for (mid, _v) in avail} == {"zf5hp", "vdo"}      # only the source modules
