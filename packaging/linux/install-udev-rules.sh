#!/bin/sh
# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
# Cable access when running OVT-Suite from a source checkout (the packages do this themselves).
# Installs the udev rule, reloads udev and re-applies it to cables already plugged in.
set -e
here=$(cd "$(dirname "$0")" && pwd)
SUDO=; [ "$(id -u)" -eq 0 ] || SUDO=sudo
$SUDO install -D -m 0644 "$here/70-ovtsuite.rules" /etc/udev/rules.d/70-ovtsuite.rules
$SUDO udevadm control --reload-rules
$SUDO udevadm trigger --subsystem-match=usb --subsystem-match=tty
echo "Done. If a cable still reports 'permission denied', unplug and replug it."
