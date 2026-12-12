# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The logger's trace (ovtsuite/datalog/logtrace.py): off by default, the flash
trace's file format, the hooks are no-ops while off, and the logger's workers
pass them into every link they open."""
import os

import pytest

from ovtsuite import options as _opt
from ovtsuite.datalog import logtrace
from ovtsuite.flash.flashtrace import TracedChannel

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def trace_on(tmp_path, monkeypatch):
    path = str(tmp_path / "log-trace.log")
    vals = {logtrace.KEY_ON: True, logtrace.KEY_FILE: path,
            logtrace.KEY_MAX_MB: 1, logtrace.KEY_KEEP: 2}
    real = _opt.get
    monkeypatch.setattr(_opt, "get", lambda k, *a, **kw: vals[k] if k in vals else real(k, *a, **kw))
    return path


def test_the_options_exist_off_by_default_on_their_own_page():
    opts = {o.key: o for o in _opt.OPTIONS}
    for key in (logtrace.KEY_ON, logtrace.KEY_FILE, logtrace.KEY_MAX_MB, logtrace.KEY_KEEP):
        assert opts[key].page == _opt.LOGGER
    assert opts[logtrace.KEY_ON].default is False
    assert opts[logtrace.KEY_MAX_MB].default == logtrace.DEFAULT_MAX_MB
    assert opts[logtrace.KEY_KEEP].default == logtrace.DEFAULT_KEEP
    assert logtrace.default_path().endswith(os.path.join("Logging trace", "log-trace.log"))


def test_off_means_no_trace_and_hooks_that_change_nothing(monkeypatch):
    monkeypatch.setattr(logtrace, "settings", lambda: {"on": False})
    assert logtrace.begin("EDC16 on COM3") is None
    h = logtrace.Hooks(None)
    ch = object()
    assert h.kline() is None and h.bridge() == {} and h.can(ch) is ch
    h.note("ignored")
    h.close()


def test_on_writes_the_wire_and_the_status_lines_in_the_capture_format(trace_on):
    said = []
    tr = logtrace.begin("EDC16 on COM3", said.append)
    assert tr is not None and said and "Logging trace" in said[0]
    h = logtrace.Hooks(tr)
    h.kline()("tx", b"\x81\x10\xf1")
    h.kline()("rx", b"\xc1")
    assert isinstance(h.can(object()), TracedChannel)
    assert set(h.bridge()) == {"log_path", "log_limits"}
    h.note("connected")
    h.close()
    assert h.trace is None
    text = open(trace_on, encoding="utf-8").read()
    assert "logging trace -- EDC16 on COM3" in text
    assert "kraw-tx 0#8110F1" in text and "kraw 0#C1" in text
    assert "# " in text and "connected" in text
    assert "==== end:" in text


def test_the_workers_trace_every_link_they_open():
    src = open(os.path.join(ROOT, "ovtsuite", "datalog", "gui_log.py"), encoding="utf-8").read()
    # every K-line link the logger opens carries the hook ...
    assert src.count("on_trace=self._wire.kline()") == 3          # serial KLine
    assert src.count("self._wire.kline())") == 6                  # + 3 kline_over_j2534
    for cls in ("J2534RawKLine(dev", "J2534KLine(dev"):
        for line in [ln for ln in src.splitlines() if cls in ln and "return" in ln]:
            assert "on_trace=on_trace" in line, line
    # ... and every CAN one, direct or in the 32-bit bridge
    assert src.count("CanKLine(self._wire.can(ch)") == 2
    assert src.count("**self._wire.bridge()") == 2
    # LogWorker and EcuTask both open and close it around the whole connection
    assert src.count("with _traced(self,") == 2


def test_traced_routes_status_and_failures_into_the_trace(trace_on):
    from PySide6 import QtCore
    from ovtsuite.datalog.gui_log import _traced

    class W(QtCore.QObject):
        status = QtCore.Signal(str)
        failed = QtCore.Signal(str)

    w = W()
    with _traced(w, "EDC15 on FTDI") as hooks:
        assert hooks.trace is not None
        w.status.emit("waking the ECU")
        w.failed.emit("no answer")
    w.status.emit("after the end")              # disconnected: not written
    text = open(trace_on, encoding="utf-8").read()
    assert "waking the ECU" in text and "FAILED: no answer" in text
    assert "after the end" not in text
