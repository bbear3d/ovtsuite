---
title: Advanced and diagnostic tools
order: 80
---
# Advanced and diagnostic tools

Besides reading and writing, the flasher has buttons for diagnosis and
recovery. You do not need any of these for an ordinary read, write or backup.
Most are read-only probes used while support for a unit is worked out; they
are safe but of no use unless you know what they report.

## The Advanced section

The **Advanced** disclosure at the bottom hides the controls that are rarely
the right answer: EDC15 **Boot mode** and **Read internal ROM**, the
Cluster and ABS troubleshooting aids ([below](#cluster-and-abs)), and the
ZF6HP **Transport:** override ([below](#zf6hp)). Its tooltip
says *Diagnostics and recovery. Nothing here is needed for an ordinary read,
write or backup.* It is always on screen, so the window keeps its
shape, but it is greyed out (with a tooltip saying so) for a unit with nothing
in it; only EDC15, Cluster, ABS, the VDO cluster and ZF6HP have something.
Opening it makes the window taller, never wider, and closing it brings the
window back to exactly the size it had. Whether it is open is remembered.
While EDC15 **Boot mode** or **Probe the bus instead of reading** is ticked,
or the ZF6HP **Transport:** is not **Automatic**, the section will not
collapse, so a setting that changes what Read or Write does is never out of
sight.

## EDC15

- **Read internal ROM** reads the processor's own 32 KB boot ROM over the
  normal K-line session (no boot pin, no boot mode). It is checked for the
  silent every-other-byte-doubled failure before it is saved, and you are
  warned to re-read if the dump looks suspect — a bad read of this ROM can
  look like a good one. With a project in front you are asked whether to
  keep the dump in it, as an attachment, or save it as a file. Greyed out
  while **Boot mode** is ticked.
- **Boot mode** is on the [EDC15 page](edc15.md#boot-mode).

## EDC16

EDC16 has nothing in its **Advanced** section. **Read full...** and **Write full...**
are on the main button row (see [EDC16](edc16.md#blocks)).

The research probes that were once in this section are switched off. They
were built to answer questions about the ECU while EDC16 support was worked
out: whether any security level reads the boot area (none does), which ranges
the ECU's checksum routine verifies, which security levels exist, RAM, coding
and immobiliser reads, finding the EEPROM, and a crank/cam signal test with a
Scanmatik SM2. Those questions are answered, and none of the probes is needed
to read, write or tune an ECU.

## Cluster and ABS

With **Cluster** or **ABS** selected, the **Advanced** section has a
troubleshooting aid. It is not offered for any other unit. (To capture the
CAN frames of a Cluster or ABS read, for a security exchange say, turn on the
[flash trace](#tracing-a-session); it covers every unit.)

- **Probe the bus instead of reading** turns **Read flash** into a probe: it
  sends one TP 2.0 setup to the unit's address at the flasher's CAN rate (500000 bit/s) and
  reports every frame seen for about two seconds — to find out whether the
  unit answers, and on which CAN id. Nothing is read or changed. While it is ticked the
  **Advanced** section stays open.

## VDO cluster (K-line)

With **Cluster (VDO K-line)** selected, **Advanced** adds three read-only
tools for the cluster's two separate memories: its own (main-CPU) memory,
and the display controller's (NEC) memory, which holds a mask ROM and RAM of
its own. None of these is needed for an ordinary **Read EEPROM** / **Write
EEPROM**.

- **Read cluster memory...** reads a range of the cluster's own memory —
  its internal ROM and its RAM share this one 24-bit address space — after
  asking for a start address and byte count in hex (for example `0000
  10000`). It paces like **Read EEPROM**, so a large range takes a while.
- **Read NEC ROM/RAM (low 64 KB)** reads the display controller's whole
  low bank, 0x0000–0xFFFF, in one go: its mask ROM for most of the window,
  and, near the top of it, its RAM. On a 64 KB NEC chip this is everything;
  on a 128 KB chip it is only the low half.
- **Read NEC ROM (high bank, 128 KB chips)...** reads the upper 64 KB of a
  128 KB NEC chip, which the display controller's own read command cannot
  otherwise reach. It is **experimental and invasive**: while each chunk is
  read, it briefly redirects one display task's own return address on the
  NEC itself to run a small routine it places in the NEC's own RAM, then
  restores the return address. If the firmware does not carry the one
  signature this technique recognises, nothing is written and it reports
  that cleanly; if something does go wrong partway and the display does not
  recover by itself once the read finishes, a power cycle clears it. Asks
  for an upper-bank start offset and length in hex — the real NEC address is
  the offset plus 0x10000 — so a dump can be resumed in pieces. Bench
  cluster only.

All three save the read as a project attachment, or as a file when there is
no project open, the same way EDC15's **Read internal ROM** does.

## Tracing a session

When a read or write fails and the message does not say why, the **flash
trace** keeps what the cable carried, for you to look at or to send with a
report. It is one setting for the whole flasher, in **Tools > Options >
Flasher** (see [Options](../options.md#flasher)); it is **off** until you turn
it on, and it never changes what is sent.

While it is on, every read and write of any unit, over any cable, writes to
one file:

- the CAN frames (each marked as sent by you or by the unit) and, on a K-line,
  the bytes each way;
- the flasher's own status messages and the result, or the error message, as
  comment lines with the time.

The file is **added to** from one session to the next (each starts with a
header line naming the unit and the job). It loads straight into the
[Bus Sniffer](../sniffer.md); the comment lines are skipped there. By default
it is `flash-trace.log` in the **Flash trace** folder of a folder named for the app in your Documents folder;
set another file in the options, or **Default** to go back.

The file never grows past the **largest trace file** you set (25 MB to start
with). When it reaches it, it is renamed `flash-trace.log.1`, an older
`.1` becomes `.2`, and so on, a new file starts, and only the newest
**older trace files kept** are kept (3 to start with; 0 just empties a full
file). So the most it can take is the limit times one more than that.

Through a 32-bit J2534 driver the CAN frames are written by the helper
program that runs the driver, so while the read or write runs they are in a
second file beside the first (`flash-trace-bridge.log`, with the same limit).
When the job ends they are added to the trace, after its status messages
(the sniffer sorts by time), and that file is deleted, so one file is left.
If the app closes in the middle of a job, the frames stay in the second file
and are added at the end of the next traced job.

## ZF6HP

![ZF6HP with Advanced open: the Transport override](../images/flash-zf6hp-transport.png)

**Transport:** chooses how the flasher talks to a ZF 6HP:

| Choice | Read flash | Write flash |
|---|---|---|
| **Automatic** (default) | TP 2.0 first; UDS only when nothing answers over TP 2.0 | TP 2.0 or UDS, from the open file |
| **TP 2.0 (6HP19 / 6HP26)** | TP 2.0 only | TP 2.0 |
| **UDS (6HP28)** | UDS only | UDS |

Leave it on **Automatic** unless a write's confirmation says the transport
was guessed and the guess is wrong, or you know the automatic read picks the
wrong way for your TCU. The choice is remembered. See
[Transmissions](transmissions.md#which-transport) for how Automatic decides.
