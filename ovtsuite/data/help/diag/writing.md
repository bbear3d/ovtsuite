---
title: Writing to a module
order: 30
---
# Writing to a module

Login, adaptation, coding, basic settings and actuator tests all run on the
session you opened with **Connect**: log in once and the functions that need
it work until you disconnect. Every write follows the same pattern: the
current value is read first, the change is shown and confirmed, written, read
back, and recorded in the vehicle's journal with the result.

**Not yet tested on a car.** Treat every write as experimental.

## Login and security access

Many adaptations and codings are refused until the module has seen a login.

- **Login** (KW1281 and KWP2000) takes the five-digit code -- the usual
  ones are in the module's definitions, and some are per car (the SKC).
- **Security access** (KWP2000 `27`, and UDS) answers the module's seed with
  the key its definitions name. A module whose key the suite does not know
  says so.

The state line under the module name shows *logged in* once it succeeded.

## Adaptation

Enter a channel and the page reads it at once, and keeps reading it while the
tab is open; pick another channel and its value replaces the old one. **Read**
reads it again. The line shows the value and, in brackets, what the module
sent; below it are the measuring values some modules send with a channel. The
value is the module's own 16-bit number, unscaled. An EDC15 refuses its
channels until you log in: the line says so, and reads the channel by itself
once the login is accepted.

The **Value** box follows the channel's value as it is read, so Test and Save
start from what the module holds; once you type in it, it keeps your number
until you pick another channel or press **Read**.

**Test** sends a new value for the module to use without saving it (watch the
effect in a live group); **Save** writes it, with your workshop code. The
journal keeps the old and new value, so a change can be undone later.

## Coding

**Short coding** (the five- or seven-digit number) is written with the
workshop code; the module re-identifies afterwards and the new coding is
read back. The definitions tab explains the digits where a pack describes
them.

**Long coding** (the byte string of later modules) is edited byte by byte or
bit by bit, with the bits labelled where the pack knows them. The new coding
must be the same length as the current one; a module that refuses the write
is left as it was.

## Basic settings

A basic setting is a measuring group that the module *acts on* while it is
displayed -- throttle body adaptation, headlight range, injector matching.
**Start** enters the group; the values refresh until **Stop**. Read the
module's own instructions for the conditions (engine off, warm, idling).

Group 0 of an EDC15 is ten raw bytes with no formulas sent along. For the
distributor-pump TDI ECUs (part numbers `038906012...`, `028906021...`) each
byte is shown as its value -- engine speed, start of injection, coolant
temperature and so on -- with the byte itself in the Raw column; for any other
ECU the bytes are listed as numbers. The graph of start of injection against
coolant temperature is the **TDI timing graph** procedure.

## Actuator tests

**Next** steps through the module's actuator sequence, one output at a time,
and shows which one is active; **Stop** ends the sequence. Keep hands and
tools clear of what moves.
