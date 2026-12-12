---
title: EDC16 over BDM
order: 45
---
# EDC16 over BDM

**BDM** is the flasher's third transport, next to K-line and CAN-Bus. It reads
and writes an EDC16's memories through the processor's own debug port, using a
**BDM-100** cable. There is no diagnostic session and no seed-key, so it
works on an ECU that no longer starts, and it reaches memory the diagnostic
protocols can't: the **internal flash**, its **configuration row**, and the
**EEPROM**.

Choose **BDM** in the **Transport** list. The ECU is fixed to **EDC16**; the
speed, fast-init and head-unit controls that belong to a diagnostic line are
hidden.

| ECU | Part | External flash | Internal flash | EEPROM |
|---|---|---|---|---|
| EDC16U31 (MPC563/564) | 36200000 | 2 MB | 512 KB, with a configuration row | 4 KB |
| EDC16U34 (MPC561/562) | 35300000 | 2 MB | none | 4 KB |

The app tells the two apart when the job starts.

## Connecting

Power the ECU (bench or in the car) and connect the BDM-100 to it and to the
PC. The cable is listed in **Device** whenever it is on USB. Nothing is sent
to the ECU until you press Read or Write.

**Windows needs a driver for the cable.** If it is listed as *BDM-100 (USB) -
driver needed*, press **Install driver...**. Windows' own **WinUSB** driver
(signed by Microsoft) is bound to this one device; no driver file or
certificate is added, and Windows asks for administrator rights. Pressing
Read or Write without it offers the same install.

**Linux and macOS** need no driver. The Linux packages install a udev rule
that gives the logged-in user access to the cable; from a source checkout run
`packaging/linux/install-udev-rules.sh`. If the cable is listed as *no
permission*, that is what is missing. BDM has been tried on hardware on macOS
(reading and writing every block of an EDC16U31); on Linux it has not yet.

## Reading

**Read calibration** reads the calibration (0x180000–0x1FFFFF) into a project
as a 2 MB image with 0xFF below it, as over K-line.

**Read full...** connects to the ECU first (about five seconds), then asks which
blocks to read, in this order:

- **Boot**, **Program** and **Calibration** -- the external flash.
- **MPC** -- the internal flash (EDC16U31 only; greyed out on a U34).
- **Config block** -- the 512-byte configuration row (EDC16U31 only).
- **EEPROM** -- the 4 KB EEPROM.

Everything read comes back as one project set: the external flash, the MPC
image (its configuration row in the tail, as a `.dim` has it) and the EEPROM.
Cancelling the block list lets the ECU go again.

## Writing

**Write calibration** writes only the calibration blocks. **Write full...**
asks which blocks, the same list as for reading, and offers only what the
loaded file holds.

- **Boot** here is the ECU's start-up area (0x0–0x3FFFF) on its own. Unlike
  K-line, it does *not* also write the program and calibration. Writing it is
  the riskiest part; a write that stops partway is put right by writing again.
- **Config block** can be ticked. It can only be changed by erasing the first
  block of the internal flash, which the app does for you. A blank row (all
  0xFF) is a value like any other: **Force full write** writes it as well.
- A source whose first 16 KB of internal flash is blank (a K-line read leaves it
  so, the ECU refuses it) does not erase the ECU's own start-up code: the
  ECU's is kept.

Before writing, the ECU **checksums each block itself** and only the blocks
that differ are erased and programmed. The same check confirms every block
afterwards. If the ECU cannot run the check, the app reads instead (slower).
**Force full write** skips the check and rewrites every block of the memories
you picked, the configuration row and the EEPROM included, even where the ECU
already holds the same data.

**Do not disconnect during a write.** The progress bar covers the checking
and the writing together. **Cancel** stops between blocks; run the write again
to finish.

## Trace

With **Trace flash reads and writes** on in Tools > Options > Flasher, a BDM job
writes every byte sent to and received from the cable, and its status lines,
to the trace file like any other flash job. A full read is a few megabytes.

## Troubleshooting

- *No BDM-100 listed:* check the USB cable and press **Refresh**.
- *Driver needed:* use **Install driver...** (Windows).
- *Nothing answers:* check the ECU's power and that the BDM cable is on the
  right pins; the app waits a few seconds for the processor to stop.
- *A block did not take:* it is erased and written again up to a few times; if
  it still fails the write stops with the block named.
