---
title: Other units
order: 70
---
# Climatronic, clusters and ABS

## Climatronic

For the Audi A6 (4F) and Q7 (4L) Climatronic climate-control units
(4F/4L 910 043x). **CAN only** — choosing it switches **Transport** to CAN.
The [4F/4L HVAC module](../modules/hvac/index.md) adds the variables and the
checksum.

![Climatronic selected](../images/flash-climatronic.png)

The Climatronic cannot be read over OBD, so with it selected the dialog
offers **Write flash** only. Its grey note says: *Write flashes an .hvac or
.sgo file (this module can't be read over OBD). Do not disconnect during a
write.* To work on a Climatronic, import its factory `.sgo` into a project in
the main window (**File > Import**).

### Write

**Write flash** flashes a Climatronic flash file:

- If the active tab holds a Climatronic image, it is written **as it is in
  the tab**, unsaved changes included (you are offered to save first) — like
  every other unit. Otherwise you are asked to choose a `.sgo` or `.hvac`
  file.
- The file must carry the unit's **flash loader** — the original `.sgo`, or a
  `.hvac` saved by the app from one. A raw `.bin` does not, and is refused.
- With the 4F/4L HVAC module installed, the internal flash checksum is
  corrected first, as **Save** would (your file on disk is not changed). When
  it cannot be — the module is missing, or this firmware's checksum is not
  mapped — you are asked before the image is written as it is.

The confirmation, **Write Climatronic**, names the file and warns that an
interrupted or wrong write can brick the module; if a write stops part-way,
write the file again (it starts over from the first block). The status line
then shows *Writing block N/M ...* with a percentage.

**Write changed sectors only** (off by default; it only affects a `.hvac`) writes only
the sections you changed compared with the stock firmware the `.hvac` was
saved from; the loader and the first section (which holds the checksum) are
always written. This compares files, not the module: it assumes the module
still holds that stock firmware. A `.sgo` has no stock copy to compare with,
so it is always written in full.

If a write stops part-way, see
[Backups and recovery](backups-and-recovery.md#climatronic).

## Cluster (CAN)

**Cluster** is the C6 A6 instrument cluster over CAN. It is **experimental and
read-only**: the cluster's security key is not known, so the read is tried
without unlocking and the cluster may refuse it. A read that succeeds goes
into a project, like every read (see
[Reading](reading.md#where-the-read-goes)). **Write flash** is greyed out.

The **Advanced** section has two troubleshooting aids for it, **Log CAN
traffic to a file** and **Probe the bus instead of reading** — see
[Advanced and diagnostic tools](advanced.md#cluster-and-abs).

## Cluster (VDO K-line)

**Cluster (VDO K-line)** is the VDO instrument cluster of the Mk4 era and
around it (VWK501, VWK503, VMMJ08, VQMJ07, K5MJ07, the older VAT500, V599 and
512-byte "919" clusters, and others that kw1281test unlocks), read and written
over **K-line**; Audi
8D / 8L / 8Z / 4B clusters (part numbers 4B0 920, 4Z7 920, 8D0 920, 8L0 920, 8Z0 920) are
recognised from their identification and use their own login (10400 baud, then
19200 baud even parity) under the same entry, see
[Audi 8D / 8L / 8Z / 4B clusters](../modules/vdo/read-write.md#audi-8d-8l-8z-4b-clusters-vdo). The
transport switches to K-line when you choose it. The cluster is always woken
with the 5-baud init and talks at 10400 baud; **Speed** only changes how the
blocks are exchanged. **High** (the default) sends the next read or write
command as the acknowledgement of the previous block, which is what a genuine
tool does and takes a 2 KB read from about 100 s to about 50 s; **Low** is the
older, slower dialog that acknowledges every block separately. Ignition on,
engine off. The [VDO Cluster module](../modules/vdo/index.md) names the
EEPROM's fields and keeps its checksums.

![The VDO cluster entry](../images/flash-vdo.png)

**Read EEPROM** unlocks the cluster and reads its EEPROM — 2 KB on most
clusters, 512, 1024 or 1280 bytes on some older ones — into a project,
which also records what the cluster reported about itself. In the OVT
Flasher it is saved as an `.ovt` project by default, or as the raw image
(`.bin`).

**Write EEPROM** writes the cluster EEPROM open in the active tab:

1. The confirmation lists what you changed: since the version last flashed or
   the original, for a file in a project; since the tab was opened, for any
   other file.
   Everything in the image replaces what the cluster holds, including its
   vehicle data (immobiliser, VIN, odometer).
2. The file must be a recognised VDO cluster EEPROM; anything else is refused
   before the cluster is touched.
3. The app connects and unlocks the cluster, and holds the file against it. A
   file longer than the cluster's EEPROM is refused. If the file is otherwise
   for another kind of cluster, it warns and offers **Write anyway** or
   **Cancel** (the default), keeping the connection alive while you decide;
   Cancel writes nothing. Then it writes the cluster's whole EEPROM, never past
   its end; the cluster confirms each block as it is written. Tick **Verify the
   cluster write by reading it back** in **Advanced** (off by default) to also
   read every block back and compare it (it takes as long again as the write).
4. Once the write is confirmed the app sends the cluster a **reset**, so it
   restarts on the new EEPROM by itself. This happens with Verify off too (the
   result then says the EEPROM was *not read back*); a write that failed, or
   with Verify on did not read back correctly, is never followed by a reset.

There is **no automatic backup**, and the file is not compared with the
cluster's vehicle data (only the kind of cluster is checked, as above; where
the ROM version does not give the EEPROM's size, its first 512 bytes are read
for that). Use **Read EEPROM** and save the read first if you want to keep what
the cluster holds. Writing a file from another car moves that car's immobiliser data,
VIN and odometer into this cluster — see
[Reading and writing the cluster](../modules/vdo/read-write.md#writing).

When it finishes the cluster has been reset and restarts on the new EEPROM.
If the reset request could not be sent (the message says so), switch the
ignition off and on instead. The version written is marked in the project as
last flashed.
**Force full write** does not apply and is hidden.

**Advanced** adds read-only tools for the cluster's own memory and for the
display controller's mask ROM and RAM, including the upper bank of a 128 KB
chip — see [Advanced and diagnostic tools](advanced.md#vdo-cluster-k-line).

## ABS

**ABS** is the C6 A6 Bosch ESP8 ABS/ESP unit (4F0910517xx), over **CAN**
(address 0x03), **read-only**. **Read flash** unlocks the programming level
and reads the unit's flash, 0x000000–0x0BFFFF (768 KB, including the boot
block a factory `.sgo` does not carry), into a project like every read.
**Write flash** is greyed out:
the OBD flash-loader sequence is not confirmed yet.

**Probe the bus instead of reading** (in the **Advanced** section) works for
ABS as for the Cluster — see
[Advanced and diagnostic tools](advanced.md#cluster-and-abs). To keep the CAN
frames of a read, turn on the [flash trace](advanced.md#tracing-a-session).
