# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""The logger's trace: the flash trace's twin, for live data.

Tools > Options > Logger turns it on, names the file and caps its size. While
it is on, every logger connection (logging, monitoring, the one-shot tasks
such as reading fault codes) writes what crosses the wire -- CAN frames,
K-line bytes -- and the logger's own status lines to that file, so a session
that dropped or read nothing can be inspected afterwards. Off unless the user
turns it on; it never changes what is sent.

Same file, format and limits as :mod:`ovtsuite.flash.flashtrace` (whose
:class:`~ovtsuite.flash.flashtrace.FlashTrace` does the work): the Bus
Sniffer's capture format with the status lines as ``#`` comments, appended to
from one session to the next, rotated to ``.1``, ``.2`` ... at the size
limit. A drive log runs for many minutes, so the limit matters more here
than for a flash. Tracing is best effort: a full disk ends the trace, never
the log.

* :func:`begin` opens one connection's trace, or returns None while tracing
  is off.
* :class:`Hooks` is what a worker thread plugs into its links: the K-line
  ``on_trace`` callback, a CAN channel wrapper, the 32-bit bridge's arguments
  -- each a no-op while there is no trace, so the connect code stays the same
  either way.
"""
from __future__ import annotations

import os
from typing import Callable, Dict, Optional

from .. import branding
from ..flash import flashtrace as _ft

#: the options (declared in :mod:`ovtsuite.options`, page "Logger")
KEY_ON = "log/trace_on"
KEY_FILE = "log/trace_file"
KEY_MAX_MB = "log/trace_max_mb"
KEY_KEEP = "log/trace_keep"

DEFAULT_MAX_MB = _ft.DEFAULT_MAX_MB
DEFAULT_KEEP = _ft.DEFAULT_KEEP


def default_path() -> str:
    """``Documents\\<app>\\Logging trace\\log-trace.log``."""
    return os.path.join(_ft.documents_dir(), branding.APP_NAME or "OVT",
                        "Logging trace", "log-trace.log")


def settings() -> Dict[str, object]:
    """The options, as :func:`begin` reads them."""
    from .. import options as _opt
    return {"on": bool(_opt.get(KEY_ON)),
            "file": _opt.get(KEY_FILE) or default_path(),
            "max_mb": int(_opt.get(KEY_MAX_MB)),
            "keep": int(_opt.get(KEY_KEEP))}


def begin(title: str, log: Optional[Callable[[str], None]] = None
          ) -> Optional[_ft.FlashTrace]:
    """The trace of one logger connection, or None while tracing is off (or
    the file cannot be opened: ``log`` is told why, and logging carries on)."""
    try:
        s = settings()
    except Exception:
        return None
    if not s["on"]:
        return None
    try:
        tr = _ft.FlashTrace(str(s["file"]), int(s["max_mb"]) * 1024 * 1024,
                            int(s["keep"]), title, kind="logging")
    except OSError as ex:
        if log:
            log("(logging trace off: %s)" % ex)
        return None
    if log:
        log("Logging trace -> %s (up to %d MB, %d older file(s) kept)"
            % (tr.path, int(s["max_mb"]), tr.keep))
    return tr


class Hooks:
    """A worker's view of its trace (``trace`` None: tracing is off, and every
    hook leaves the link as it would be without one)."""

    def __init__(self, trace: Optional[_ft.FlashTrace] = None):
        self.trace = trace

    def kline(self):
        """The K-line links' ``on_trace`` argument (None: no hook)."""
        return self.trace.kline_cb() if self.trace is not None else None

    def can(self, channel):
        """``channel``, writing every frame to the trace when there is one."""
        return self.trace.tap(channel) if self.trace is not None else channel

    def bridge(self) -> Dict[str, object]:
        """Extra keyword arguments for the bridge's ``open_tp20``."""
        return self.trace.bridge_trace() if self.trace is not None else {}

    def note(self, text: str) -> None:
        if self.trace is not None:
            try:
                self.trace.note(text)
            except Exception:
                pass

    def close(self) -> None:
        """Ends the trace: call it once the link and device are closed (the
        bridge's frames are then merged in)."""
        tr, self.trace = self.trace, None
        if tr is not None:
            try:
                tr.close()
            except Exception:
                pass


__all__ = ["KEY_ON", "KEY_FILE", "KEY_MAX_MB", "KEY_KEEP", "DEFAULT_MAX_MB",
           "DEFAULT_KEEP", "default_path", "settings", "begin", "Hooks"]
