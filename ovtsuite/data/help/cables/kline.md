---
title: K-line (KKL) cables
order: 10
---
# K-line (KKL) cables

A KKL cable is a USB-to-K-line adapter — the common "VAG-COM / KKL 409"
cables. The app uses two kinds, told apart by the USB chip inside: **FTDI**
and **CH340/CH341 (CH34x)**. Both appear in the flasher's **Port** list on
the **K-line** transport.

## FTDI cables (recommended)

An FTDI cable is the better choice:

- It can be driven **directly** (bypassing the operating system's serial
  driver), which sets the chip's latency timer low and makes K-line sessions
  noticeably quicker. The app does this by itself when it can; such a cable is
  listed as **(FTDI direct)**.
- It is the **only** kind that can hold the EDC16 **High** speed (244898
  baud). The Ross-Tech HEX-USB below is the exception.

A directly-driven FTDI cable that another program already holds is listed with
**(in use)** — close the other program.

When the direct route is available, the cable is listed **only** as
**(FTDI direct)**: its ordinary serial port (the `COM` port on Windows,
`/dev/ttyUSB*` on Linux, `/dev/cu.*` on macOS) is left out of the list, so one
cable does not appear twice. If the direct route is not available, an FTDI
cable still works through that serial port and is listed by its port name. You
lose only the lower latency. (A CH340/CH341 cable is not affected: on Windows
and Linux it is listed by its serial port as always.)

A port you chose earlier that is no longer listed, such as an FTDI cable's
`COM` port, is replaced by the first entry in the list when you next open the
dialog: pick the **(FTDI direct)** entry once and it is remembered.

## Ross-Tech HEX-USB (HEX-USB+CAN)

The older Ross-Tech interfaces with an FTDI chip can be used for K-line **in
dumb mode** only, where the cable passes the K-line straight through. In the
usual "intelligent" mode it ignores what the flasher sends: nothing comes
back, not even an echo.

A **HEX-USB+CAN** chosen as an **FTDI direct** entry is switched to dumb mode
and back by the app: see [HEX-USB+CAN](hexcan.md#using-it-over-k-line). For
another Ross-Tech interface, or when the cable is used through its **COM**
port, switch it with VCDS on Windows: in **Options**, run **Test**, turn off **Boot
in intelligent mode** (on some interfaces: turn on **Forced Dumb Mode**), run
**Test** again and save. Then connect the cable to this computer. In the
**Port** list it is shown by its USB name, *Ross-Tech HEX-USB*. Restore the
setting in VCDS when you want its normal behaviour back. The HEX-V2 and
HEX-NET have no dumb mode and cannot be used.

It **cannot hold the High speed**, although its chip is FTDI: the flasher
removes **High** and the cable runs at **Medium** or **Low**.

## CH340 / CH341 cables

CH34x cables work for K-line but **cannot hold the High speed** — the flasher
removes **High** from the speed list for them and caps them at **Medium**.
They go through the serial port; on macOS the Port list can also offer a
**CH34x (direct via libusb)** entry that bypasses Apple's CH340 driver. That
entry is remembered by the USB socket the cable is plugged into, so it is
found again after a replug into the same socket. With several CH34x cables
connected, if the saved one is no longer there the app asks you to select the
cable again instead of picking one for you. Linux does not offer the direct
entry (the system's serial port, `/dev/ttyUSB*`, works). For EDC15, EDC16 at
Medium and the VDO cluster they are fine.

## Which speed

In the flasher, **Speed** is Low / Medium / High. Start with **Medium**; drop
to **Low** if a connection is unreliable. **High** is shown only for a cable
that can hold it. EDC15 EEPROM work always runs at the low speed. See the
[flasher overview](../flashing.md#speed-and-init).

## Fast init

The later EDC16 ECUs need the ISO 14230 fast init to wake up. On a serial KKL
cable the app does this with a break pulse; it is the default. The **Disable
Fast Init** box forces the 5-baud slow init for older ECUs. A J2534 device
(below) does the fast init in hardware, which is more reliable — worth using
for a stubborn later EDC16.

[OVT Diag](../diag.md) chooses the init per module. A module normally gets the
5-baud init (odd parity, then even if nothing answers; most modules answer odd,
the Bosch RB4/RB8 cluster wants even). A module whose row says `init: fast`, or
that answered a fast init last time, is woken by the fast init addressed to its
request address -- on a serial cable, and on a J2534 device when the row asks for
it -- and falls back to the 5-baud init when nothing answers. **Connect by
address > Advanced** sets the init, the parity and the baud rate by hand.

## J2534 for K-line

A J2534 device can also do K-line, and does the init in hardware. Such entries
are marked **(J2534)** in the K-line list. See
[J2534 devices](j2534.md).

## Platform notes

### Windows

A KKL cable needs its USB-serial driver (FTDI's VCP driver, or the CH340
driver) so it appears as a `COM` port. The direct-FTDI route uses FTDI's D2XX
driver, which Windows Update usually installs with the cable. When the driver
is missing, the Windows installer offers **Download and install FTDI's USB
driver**, ticked. It downloads the driver from Microsoft's driver catalog and
asks for administrator permission to install it. You can also install it
yourself from ftdichip.com (Drivers > VCP / D2XX). The app does not ship the
D2XX library itself.

### Linux

The installed package's udev rule gives you FTDI and CH34x K-line cables
without root or group membership. Running from source instead, add your user
to the group that owns `/dev/ttyUSB*` (often `dialout`) and re-log in, or
install a udev rule of your own. The direct-FTDI route needs access to the USB
device.

### macOS

FTDI and CH34x cables appear as `/dev/cu.*`. Recent macOS includes drivers for
both; for the direct-FTDI (libusb) route, the app talks to the chip over
libusb. No group membership is involved.
