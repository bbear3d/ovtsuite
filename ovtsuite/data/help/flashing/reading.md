---
title: Reading
order: 20
---
# Reading a control unit

A read copies the unit's memory into a project. It changes nothing in the unit,
and it is the backup you will need if a later write goes wrong — so read
every unit before you write to it, and save the read.

## Steps

1. Connect the cable; ignition on, engine off.
2. Open **Tools > ECU read / write...** (or the OVT Flasher).
3. Choose the **ECU**. For a unit that only talks over CAN, **Transport**
   switches to **CAN-Bus** by itself.
4. Choose the cable in **Port** / **Device**; click **Refresh** if it is
   missing. For K-line, choose a **Speed** (start with **Medium**).
5. Click **Read flash**. (The Climatronic cannot be read over OBD; only
   **Write flash** is offered for it.)
6. Watch the status line and the bar. The timer on the right shows the time
   taken so far.
7. When the read finishes, save it (see below).

If a read fails part-way, nothing is lost and nothing in the unit changed:
the dialog shows the reason, and you can simply read again — at a lower speed
if the connection was dropping.

An EDC16 packet that arrives damaged (a KKL cable at Medium drops the odd
byte) does not stop the read: the log says **Corrupt packet at ...**, and once
the stream is done the 64 KB around each damaged packet is read again
(**Re-reading ...**, up to three times). Only damage that persists, or more
than 32 damaged packets in one go, fails the read -- then use a lower speed.

On a J2534 device an EDC15 is woken with the device's own 5-baud init at
9600 for its KW1281 identification and then at 10400 for KWP2000, on a
byte-stream channel -- the same sequence a KKL cable runs.

## Where the read goes

Every read goes into an **OVT project**, with the read itself as the
project's original -- the first version of its history, never changed (see
[Projects](../projects.md)). When a read finishes in the main window you are
asked what to do with it. The question starts with a bold line saying how
long the read took -- *Read 2.0 MB in 1:42 (20.0 KB/s)* -- the whole
operation, connecting and unlocking included; the time and size are also kept
with the read in the project (its source information), not in its name. Every
read says it: a flash read, an EEPROM read (*Read 512 bytes in 0:07*), a
cluster read, and a flash + EEPROM backup, whose one line covers both
(*Read 512 KB flash + EEPROM in 3:05*). Your choices:

- **Add new binary to project** (only when a project tab is in front): the
  read becomes a binary of its own in that project, with the read as its
  original (a new set, or a new branch of a set of the same kind).
- **Add as a new version** and **Add as a branch** (only when the project in
  front already holds a binary of the same control unit type): the read goes
  into that binary's history instead of starting a new one. *New version*
  puts it on top of the latest version of the binary's branch; *Add as a
  branch* forks a new branch (*Read <date>*) from that latest version and
  holds the read as its first version. With one such binary each is a plain
  button (its tooltip names the binary); with several, each has a drop-down
  menu listing them -- the one in front first -- with how many bytes the read
  differs from its latest version and whether the software is the same.
  A binary qualifies when the read is recognised as its control unit type
  and has the same layout and sizes -- the same test as **Insert a file as a
  version** ([Projects](../projects.md)); a read of another software is not
  offered, and neither is a binary of unknown type. When neither button
  qualifies, they are not shown. A read identical to the latest version is
  refused (there is nothing to add) and the question comes back; a *new
  version* is also refused while the binary's tab has unsaved changes -- save
  them, or add the read as a branch.
- **New project** (**Open as a new project** when no project is open): it
  opens as a new, untitled project tab, named after what was read --
  control unit, part number and software (*EDC16 03G906016GC P475AAXQ*,
  *EDC15 038906012BD 2507*) -- with **Control unit** and **Notes** of its
  [project information](../projects.md) filled in from the binary.
- **Export to file...**: save it without opening it, as an `.ovt` project
  (the default) or the raw image exactly as read (`.bin`). Cancelling the
  file picker brings the question back.
- **Cancel** discards the read, after you confirm **Discard this read?**.

The OVT Flasher has no tabs, so it always saves the read: as an `.ovt`
project by default, or the raw image (`.bin`). A raw `.bin` holds only the
main flash: the EEPROM of an EDC15 **Read flash + EEPROM** is saved beside it as
`<name>_EEPROM.bin`, and the MPC flash of an EDC16 **Read full...** is kept
only in an `.ovt`.

| ECU | What is read |
|---|---|
| **EDC16** (**Read calibration**) | The 512 KB calibration region (0x180000–0x1FFFFF), as a 2 MB image with the rest filled with 0xFF |
| **EDC16** (**Read full...**) | The ticked blocks: the external flash and, with **MPC** ticked, the internal flash, as one set |
| **EDC15** (**Read flash**) | The whole 512 KB flash |
| **EDC15** (**Read EEPROM**) | The 512-byte EEPROM -- with an EDC15 project in front, you are asked **Add to <project>** (a new branch of its ECU set, *EEPROM read <date>*: the flash of the version in front plus the read EEPROM) or **New project** (or **Export to file...**, as above). Either way the [EEPROM editor](../tools/eeprom.md) then opens on it (with the EDC15 module). |
| **EDC15** (**Read flash + EEPROM**) | Flash, then EEPROM, as one set (flash + EEPROM) |
| **ZF6HP** — 6HP19 / 6HP26 (TP 2.0) | The calibration window, in a 1 MB image filled with 0x00 outside it |
| **ZF6HP** — 6HP28 (UDS) | The 512 KB calibration window, in a 2 MB image at its flash address, 0xFF below it (see [Transmissions](transmissions.md#6hp28-uds)) |
| **Aisin TRx** | The whole 1 MB flash |
| **Cluster** | Experimental read of the cluster flash |
| **Cluster (VDO K-line)** | The EEPROM at the cluster's own size (512 bytes to 2 KB), with what the cluster reported (ROM version, coding) |
| **ABS** | The flash dump |

A read is in the crash-recovery store as soon as it opens, before it is
saved. **Save** asks for the project's name the first time.

Two things a read can produce are not binaries of a set: the EDC15
**internal-ROM** dump (**Advanced**) can be kept as an attachment of the
project in front (you are asked) or saved as a file, and the **CAN traffic
logs** of the Cluster and ABS debug option are always files.

> A **calibration read** contains only the part of the flash the diagnostic
> port gives access to — not the unit's whole memory. That is all a normal
> calibration write needs, but it is not a complete image for a bench
> programmer.

## Reading over CAN

- The CAN bit rate is 500000 bit/s for the engine and transmission units.
- The speed box is greyed out: the unit sets the pace on CAN.
- EDC16 reads over CAN are made in 64 KB pieces; that is normal.

## Tips

- Read twice and compare the two reads in the main window (**File > Compare
  with open tab**) if you have any doubt about a cable. Two reads that
  match are a good sign the cable and speed are reliable.
- A read takes from under a minute to several minutes depending on the unit,
  the cable and the speed. The computer is kept awake meanwhile.
- See [Troubleshooting](troubleshooting.md) if the unit does not answer.
