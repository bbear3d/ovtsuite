# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""tools/mac_universalize.py: the parts that do not need a Mac (the join itself
runs ``lipo`` and is only done on one)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import mac_universalize as U  # noqa: E402


def test_the_other_architecture():
    assert U.other_arch("arm64") == "x86_64" and U.other_arch("x86_64") == "arm64"


def test_platform_tags_cover_every_macos_and_universal2():
    t = U.platform_tags("arm64")
    assert "macosx_11_0_arm64" in t and "macosx_15_0_arm64" in t
    assert "macosx_10_13_universal2" in t and "macosx_14_0_universal2" in t
    assert not any(x.endswith("x86_64") for x in t)
    x = U.platform_tags("x86_64")
    assert "macosx_10_9_x86_64" in x and "macosx_10_15_x86_64" in x and "macosx_14_0_x86_64" in x


def test_a_wheel_member_is_found_by_its_install_path():
    names = ["numpy/_core/_multiarray_umath.cpython-313-darwin.so",
             "numpy/.dylibs/libscipy_openblas64_.dylib",
             "numpy-2.0.dist-info/RECORD",
             "pkg-1.0.data/platlib/pkg/_ext.so"]
    assert U.wheel_member(names, "numpy/.dylibs/libscipy_openblas64_.dylib") == names[1]
    assert U.wheel_member(names, "pkg/_ext.so") == names[3]
    assert U.wheel_member(names, "numpy/other.so") is None


def test_thin_and_fat_files_are_told_apart(tmp_path):
    thin, fat, text = tmp_path / "a.so", tmp_path / "b.so", tmp_path / "c.txt"
    thin.write_bytes(b"\xcf\xfa\xed\xfe" + b"\0" * 12)
    fat.write_bytes(b"\xca\xfe\xba\xbe" + b"\0" * 12)
    text.write_bytes(b"hello")
    assert U.is_thin_macho(str(thin)) and not U.is_fat_macho(str(thin))
    assert U.is_fat_macho(str(fat)) and not U.is_thin_macho(str(fat))
    assert not U.is_thin_macho(str(text)) and not U.is_thin_macho(str(tmp_path / "none"))


def test_nothing_thin_is_a_success(monkeypatch, capsys):
    monkeypatch.setattr(U, "owned_files", lambda site: {})
    monkeypatch.setattr(U, "thin_files", lambda site, owners: ({}, []))
    assert U.universalize("site") == 0
    assert "already hold" in capsys.readouterr().out


def test_check_lists_without_downloading(monkeypatch, capsys):
    monkeypatch.setattr(U, "owned_files", lambda site: {})
    monkeypatch.setattr(U, "thin_files",
                        lambda site, owners: ({("cffi", "1.17"): [("_cffi_backend.so", "x86_64")]}, []))
    monkeypatch.setattr(U, "download_wheel", lambda *a: (_ for _ in ()).throw(AssertionError("downloaded")))
    assert U.universalize("site", check=True) == 0
    assert "cffi 1.17" in capsys.readouterr().out


def test_a_package_without_the_other_wheel_fails_and_is_named(monkeypatch, capsys):
    monkeypatch.setattr(U, "owned_files", lambda site: {})
    monkeypatch.setattr(U, "thin_files",
                        lambda site, owners: ({("cffi", "1.17"): [("_cffi_backend.so", "x86_64")]},
                                              ["stray/x.so"]))
    monkeypatch.setattr(U, "download_wheel", lambda *a: None)
    assert U.universalize("site") == 1
    out = capsys.readouterr().out
    assert "cffi 1.17: no arm64 wheel" in out and "stray/x.so" in out


def test_build_tools_are_left_alone(monkeypatch, capsys):
    assert U.is_build_tool("Cython") and U.is_build_tool("pyinstaller_hooks_contrib")
    assert not U.is_build_tool("numpy")
    monkeypatch.setattr(U, "owned_files", lambda site: {})
    monkeypatch.setattr(U, "thin_files",
                        lambda site, owners: ({("Cython", "3.3"): [("Cython/_shared.abi3.so", "x86_64")]}, []))
    monkeypatch.setattr(U, "download_wheel", lambda *a: (_ for _ in ()).throw(AssertionError("downloaded")))
    assert U.universalize("site") == 0
    assert "build tool" in capsys.readouterr().out
