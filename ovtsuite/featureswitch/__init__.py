# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Function switches: turn an ECU's functions on and off as parameter bundles
(the bundles come from the platform's module)."""
from . import model, engine  # noqa: F401

__all__ = ["model", "engine"]
