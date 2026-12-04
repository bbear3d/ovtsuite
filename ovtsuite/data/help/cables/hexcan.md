---
title: Ross-Tech HEX-USB+CAN over CAN
order: 25
---
# Ross-Tech HEX-USB+CAN over CAN

A **Ross-Tech HEX-USB+CAN** works as a CAN interface in its normal,
intelligent mode. The app speaks the cable's own protocol, so you don't need
dumb mode, VCDS, or a J2534 driver. It also works for K-line: the app
switches it to dumb mode for you (see [K-line](#using-it-over-k-line)).

## Using it over CAN

1. Plug the cable into the car (or the bench harness) and into this
   computer. The cable takes its power from the OBD side, so it is only
   ready with the ignition (or the bench supply) on.
2. Close VCDS and anything else that may hold the cable.
3. Pick the **CAN** transport. The cable is listed under **Device** as
   **Ross-Tech HEX-USB+CAN, S/N …**: in the flasher, in OVT-Diag and in
   the datalogger.
4. Read, write or diagnose as with any other CAN interface.

It carries plain CAN, so everything built on it works: TP 2.0 (the EDC16,
Climatronic, cluster, ABS) and UDS. The cable has no ISO-TP of its own,
so for UDS the app does the ISO-TP itself, the way it does with the USB
OpenPort.

## Using it over K-line

Pick the **K-line** transport and choose the cable's **(FTDI direct)** entry,
shown with the name *Ross-Tech*. You can leave the cable in either mode.

K-line itself needs the cable in **dumb mode**:

- **Cable set to intelligent mode** (VCDS's *Boot in intelligent mode* on):
  before a K-line job the app changes the cable's stored boot setting to dumb
  mode and restarts it. When the job ends it writes your setting back. This
  adds a few seconds to the start and to the end of a job.
- **Cable set to dumb mode:** nothing is changed. After a CAN job the app
  restarts the cable so that it is back in dumb mode.

**Opening CAN on a cable set to dumb mode** has to wake the cable first. The
app remembers the setting it last found, and wakes such a cable sooner. The
first time, and the first time after you set it to dumb mode in VCDS, opening
takes several seconds longer.

**If a job is cut short** (the app is closed, or the cable loses power), the
cable can be left set to dumb mode. The app has saved your setting, and puts
it back the next time it uses the cable, for CAN or K-line. You can also set
it back in VCDS under **Options**, **Test**.

**Do not unplug the cable or switch off its power while the app is switching
it**, at the start or the end of a K-line job.

The app only changes the setting on the cable firmware it has been tried on
(version 1.96, hardware 0x46). With any other, it leaves the cable alone and
asks you to select dumb mode in VCDS yourself. The switching needs the cable
opened directly (an **FTDI direct** entry), which is how such a cable is
listed whenever the direct route works: its **COM** port is then not offered,
and where it is (no direct route) choosing it switches nothing. The Bus Sniffer does not switch the cable either.

**Tested so far:** switching on the bench and reading a Mk4 VDO cluster. No
EDC ECU has been read or written after an automatic switch. In dumb mode the
cable does not reach the **High** speed.

## macOS and Linux

No FTDI driver is needed: the app talks to the cable through **libusb**.

- **macOS:** if the cable is not listed, install libusb (`brew install
  libusb`, or `sudo port install libusb` with MacPorts) and restart the app.
- **Linux:** install libusb-1.0, and let your user open the cable with a
  udev rule for USB ID `0403:fa24`, for example in
  `/etc/udev/rules.d/60-hexcan.rules`:
  `SUBSYSTEM=="usb", ATTR{idVendor}=="0403", ATTR{idProduct}=="fa24",
  TAG+="uaccess"`. Then unplug the cable and plug it in again.
- The cable may call itself just *Ross-Tech HEX-USB* over USB, and a K-line
  only HEX-USB uses the same USB ID. The app lists either one; a cable with
  no CAN side fails when the connection is opened.

## Good to know

- **Tested so far:** reading and writing an EDC16 over CAN. A full
  calibration read takes about 14 minutes and a full write about
  5 to 6 minutes. The other CAN modules use the same CAN layer but have not
  been run over this cable yet.
- **It is not listed while another program holds it.** An open cable cannot
  be identified, so close VCDS (or the other program) and refresh the
  device list.
- **A dropped read.** If a read loses the connection partway, the flasher
  resets the cable and tries to reconnect and carry on. When the ECU
  refuses that, switch the ignition (or the bench supply) off and on and
  read again.
- **After a write**, switch the ignition off for 5 seconds before reading
  the ECU again: it stays in its programming session until then.
- **A failed write.** If a write stops after a block was erased, the ECU
  stays in its boot loader and accepts a new write. Write the same file again
  before switching off.

Back to [Cables and interfaces](../cables.md).
