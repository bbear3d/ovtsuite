---
title: Module explorer
order: 70
context: ExplorerDialog
---
# Module explorer

The explorer shows what a connected **KWP2000** module answers, for a module
OVT Diag has no definitions for: which identification records it serves, which
measuring groups, which data identifiers, which fault requests. Open it with
**Explore...** in the module header once the module is connected (it needs a
KWP2000 session; a KW1281 or UDS module has none).

## It only reads

The explorer sends **read requests and nothing else**: readEcuIdentification
(1A), readDataByLocalIdentifier (21), readDataByIdentifier (22), the fault
reads (18, 13, 17) and tester present (3E). It never sends a diagnostic session
(10), reset (11), fault clear (14), security access (27), a write (2E, 3B, 3D),
an actuator request (30) or a routine (31), because a bare request to one of
those can reset the module, clear its faults, switch an output or start a
routine. The restriction is in the engine behind the window, not only in the
buttons: any other request is refused before it reaches the wire.

## The sweeps

- **Identification options** -- `1A 80` to `1A 9F`: which identification records
  the module serves, with their text.
- **Local identifiers** -- `21 00` to `21 FF`: the measuring groups. 256
  requests; the sweep stops after three unanswered ones in a row (the module may
  have ended its session).
- **Data identifiers** -- `22` for the identifiers VAG modules serve (part
  number, software, hardware, VIN, coding).
- **Fault requests** -- which of `18 02 FF 00`, `18 00 FF 00`, `13`, `17` the
  module takes; OVT Diag uses the first that works.
- **Service support** -- one harmless read of each read service.
- **Run all** does every sweep in turn (a minute or two). **Stop** ends the
  running sweep after the current request.

The table lists what answered, and what the module *refused for a reason other
than "not there"* (for example a group that needs a session the module did not
give: NRC 0x22). A request the module says it does not have is left out. Select
rows and press Ctrl+C to copy them.

## Keeping the results

**Save to my pack** records the identifiers and requests that answered on the
module's row of your local pack, with what OVT Diag learned about how to reach
it (its request address, session byte, parity and init). Nothing is sent to
anyone; the file is yours, and it can be contributed as a definitions pack.
