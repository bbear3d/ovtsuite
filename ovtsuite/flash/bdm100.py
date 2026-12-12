# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""BDM-100 interface (USB 0311:1967): MPC5xx debug-port access through libusb.

The interface is an FTDI-style bulk bridge (OUT 0x02, IN 0x81, every 64-byte
IN packet led by two status bytes) in front of a small microcontroller that
bit-bangs the target's debug port. Protocol notes: ``docs/BDM100_PROTOCOL.md``.

Three layers:

* :class:`UsbLink` -- the bulk pipes (PyUSB); :class:`SimLink` is a stand-in
  that behaves like a target with flash, for tests and offline work.
* :class:`Bdm` -- frames: ``a2`` RAM loads, ``a7a5`` run, ``a4`` debug-port
  packets (an inverted PowerPC opcode or data word each), ``a5`` 4 KB stream.
* helpers on :class:`Bdm` for the usual target accesses (read/write a word,
  identify the CPU, read a flash block).

The four RAM-load programs below are what a session needs: two to take the
port pins through their start-up sequence, one that drives the serial EEPROM
and one that releases the target. They are kept as opaque bytes.
"""
import collections
import struct
import threading
import time
from typing import Callable, List, Optional, Tuple

VID, PID = 0x0311, 0x1967
EP_OUT, EP_IN = 0x02, 0x81
PKT = 64

# ---- opcodes the debug port is fed (PowerPC, as the CPU executes them) --------
OP_NOP = 0x60000000
OP_MFSPR_R2_DPDR = 0x7C569AA6          # mfspr r2,DPDR   (DPDR = SPR 630)
OP_MFSPR_R3_DPDR = 0x7C769AA6
OP_MFSPR_R4_DPDR = 0x7C969AA6
OP_MFSPR_R1_DPDR = 0x7C369AA6
OP_MFSPR_R5_DPDR = 0x7CB69AA6
OP_MFSPR_R6_DPDR = 0x7CD69AA6
OP_MFSPR_R7_DPDR = 0x7CF69AA6
OP_MTSPR_DPDR_R1 = 0x7C369BA6          # mtspr DPDR,r1
OP_MFPVR_R1 = 0x7C3F42A6
OP_MFSPR_R1_IMMR = 0x7C3E9AA6          # mfspr r1,IMMR   (SPR 638)
OP_MTSPR_IMMR_R2 = 0x7C5E9BA6
OP_STW_R3_0_R2 = 0x90620000
OP_STH_R3_0_R2 = 0xB0620000
OP_STH_R4_0_R2 = 0xB0820000
OP_STH_R5_0_R2 = 0xB0A20000
OP_STH_R6_0_R2 = 0xB0C20000
OP_STH_R7_0_R2 = 0xB0E20000
OP_STB_R3_0_R2 = 0x98620000
OP_STWU_R1_0_R2 = 0x94220000           # stwu r1,0(r2): store r1 at r2
OP_STWU_R3_4_R2 = 0x94620004           # stwu r3,4(r2): r2 += 4, store r3 there
OP_MTSPR_DPDR_R2 = 0x7C569BA6          # mtspr DPDR,r2
OP_STWU_R1_0_R5 = 0x94250000           # stwu r1,0(r5)
OP_STWU_R4_0_R5 = 0x94850000           # stwu r4,0(r5)
OP_LWZ_R1_0_R2 = 0x80220000
OP_LHZ_R1_0_R2 = 0xA0220000

CTL_INSN, CTL_DATA = 0xFB, 0xFA
M32 = 0xFFFFFFFF


def _prog(trimmed_hex: str, pad: int) -> bytes:
    b = bytes.fromhex(trimmed_hex)
    return b + bytes([pad]) * (256 - len(b))


PROG_START_A = _prog("1d28401c08201c08081c081018ce4000180926fc1c04021c28407eb6a3", 0xFF)
PROG_START_B = _prog("1d28401c08201c08081c081018ce4000180926fc1d082018ce4000180926fc1c28407eb6a3", 0xFF)
PROG_STOP = _prog("1d28401c08201c08081c081018ce4000180926fc1d04021c28407eb6a3", 0xFF)
PROG_EEPROM = _prog(
    "18ce00087f00048680970586fbbd019f864fbd019f869dbd019f86ffbd019f86ffbd019f86fbbd019f865f"
    "bd019f86ddbd019f86ffbd019f86ffbd019f86fbbd019f8683bd019f86c9bd019f8664bd019f8659bd019f"
    "86fbbd019f5d27037e0193864fbd019f867dbd019f86ffbd019f86ffbd019fc401270696049a0597049605"
    "449705180927037e010bd6041f2e80fce72fc6551f2e80fce72f7f00003ba72aa6292afce62a39", 0x00)


# Flash data loader: 32 words per ``a2`` + ``a7a5`` pair. The first 128 bytes are
# interface code that sends, per word, ``stwu r1,0(r2)`` (r1 = the flash program
# command), ``mfspr r3,DPDR`` + the data word, ``stwu r3,4(r2)``; the second 128
# bytes are the words, each byte inverted as it goes on the wire.
WORDS_CODE = bytes.fromhex(
    "18ce018086fbbdb650866bbdb65086ddbdb65086ffbdb65086ffbdb65086fbbdb6508683bdb6508689bd"
    "b6508665bdb6508659bdb65086fabdb65018a600bdb65018a601bdb65018a602bdb65018a603bdb65086"
    "fbbdb650866bbdb650869dbdb65086ffbdb65086fbbdb6501808180818081808188c020024037e01047e"
    "b6a3")
WORDS_CODE = WORDS_CODE + b"\x00" * (128 - len(WORDS_CODE))


def words_program(data: bytes) -> bytes:
    """The 256 bytes to load for 128 bytes (32 big-endian words) of flash data."""
    if len(data) != 128:
        raise ValueError("a data load carries exactly 128 bytes")
    return WORDS_CODE + bytes(b ^ 0xFF for b in data)


# Internal-flash row loader: 16 words per ``a2`` + ``a7a5`` pair. The first 192 bytes
# are interface code that sends, per word, ``stwu r1,0(r5)`` (r5 = the control
# register, r1 = "program" selected), ``mfspr r3,DPDR`` + the data word, ``stwu
# r3,4(r2)`` (the word, at the next address) and ``stwu r4,0(r5)`` (r4 = the same with
# the high voltage on), then waits about a millisecond before the next word; the
# last 64 bytes are the words, each byte inverted as it goes on the wire.
ROW_CODE = bytes.fromhex(
    "18ce01c086fbbdb650866bbdb65086dabdb65086ffbdb65086ffbdb65086fbbdb6508683bdb65086"
    "89bdb6508665bdb6508659bdb65086fabdb65018a600bdb65018a601bdb65018a602bdb65018a603"
    "bdb65086fbbdb650866bbdb650869dbdb65086ffbdb65086fbbdb65086fbbdb650866bbdb650867a"
    "bdb65086ffbdb65086ffbdb650c6ff5a26fd1808180818081808188c020024037e01047eb6a3")
ROW_CODE = ROW_CODE + bytes([0xFF]) * (192 - len(ROW_CODE))


def row_program(data: bytes) -> bytes:
    """The 256 bytes to load for 64 bytes (16 big-endian words) of internal flash."""
    if len(data) != 64:
        raise ValueError("a row load carries exactly 64 bytes")
    return ROW_CODE + bytes(b ^ 0xFF for b in data)


#: The checksum routine run on the CPU itself (see ``bdm100_sum``): r3 = address,
#: r4 = word count; leaves r5 = the sum of the words and r6 = their rotate-xor,
#: then traps, which the debug-enable register turns back into debug mode.
SUM_ROUTINE = (
    0x7C8903A6,     # mtctr r4
    0x38A00000,     # li r5,0
    0x38C00000,     # li r6,0
    0x80E30000,     # loop: lwz r7,0(r3)
    0x38630004,     # addi r3,r3,4
    0x7CA53A14,     # add r5,r5,r7
    0x54C6083E,     # rotlwi r6,r6,1
    0x7CC63A78,     # xor r6,r6,r7
    0x4200FFEC,     # bdnz loop
    0x7FE00008,     # trap
)
SUM_RAM = 0x003F9800                    # internal RAM the routine is loaded into
SUM_DER = 0x7FE7540F                    # debug-enable register: every exception returns to debug mode
OP_RFI = 0x4C000064


def sum_words(data: bytes) -> Tuple[int, int]:
    """What the routine computes over the big-endian words of ``data``."""
    s = r = 0
    for (w,) in struct.iter_unpack(">I", data):
        s = (s + w) & M32
        r = (((r << 1) | (r >> 31)) & M32) ^ w
    return s, r


class BdmError(Exception):
    pass


class BdmStopped(BdmError):
    """The user asked to stop; raised between blocks, never in the middle of one."""


class Target:
    """What differs between the ECUs this interface is used with: set by the CPU's
    part number (the second word :meth:`Bdm.identify` returns)."""

    def __init__(self, name, part, ext_base, ext_size, id_command, clear_first, id_code,
                 internal_flash, eeprom, scrambled=False):
        self.name, self.part = name, part
        self.ext_base, self.ext_size = ext_base, ext_size       # external flash: where, how big
        self.id_command, self.clear_first = id_command, clear_first
        self.id_code = id_code                                    # device code the flash answers with
        self.internal_flash, self.eeprom = internal_flash, eeprom
        self.scrambled = scrambled                                # flash commands in the permuted bit order

    def __repr__(self):
        return "<Target %s part %08x>" % (self.name, self.part)


TARGETS = {
    # MPC563/4: 2 MB flash at 0x800000 wired straight, 512 KB internal flash, serial EEPROM
    0x36200000: Target("EDC16U31", 0x36200000, 0x00800000, 0x200000, 0xFFFFFF90, True, 0x00008835,
                       True, True),
    # MPC561/2: no internal flash; 2 MB flash at 0 behind a scrambled data bus (its commands
    # are different; the array reads in the normal order), serial EEPROM
    0x35300000: Target("EDC16U34", 0x35300000, 0x00000000, 0x200000, 0x3AFFFF77, False, 0x41030028,
                       False, True, scrambled=True),
}


Trace = Optional[Callable[[str, bytes], None]]


# ===================================================================== links

class UsbLink:
    """The bulk pipes of a BDM-100 through PyUSB / libusb (WinUSB on Windows).

    The chip is a UART bridge with no flow control, so bytes can be lost on the
    way (the vendor tool sees short streams too; :meth:`Bdm.read_block` reads
    such a block again). A reader thread keeps an IN request pending at all
    times and :meth:`read` takes from what it collected."""

    def __init__(self, trace: Trace = None):
        self.trace = trace
        self.dev = None
        self._buf = bytearray()
        self._cond = threading.Condition()
        self._thread: Optional[threading.Thread] = None
        self._stop = False
        self._error: Optional[Exception] = None
        self.history = collections.deque(maxlen=64)   # (time, bytes returned) per IN request
        self._reattach = False                        # a kernel driver was detached (Linux)

    @staticmethod
    def present() -> bool:
        try:
            from . import libusb_dll
            libusb_dll.prepare()
            import usb.core
            return usb.core.find(idVendor=VID, idProduct=PID) is not None
        except Exception:
            return False

    def open(self):
        from . import libusb_dll
        libusb_dll.prepare()
        import usb.core
        import usb.util
        dev = usb.core.find(idVendor=VID, idProduct=PID)
        if dev is None:
            raise BdmError("BDM-100 (USB %04x:%04x) not found" % (VID, PID))
        # An already-configured device is left alone (re-selecting a configuration
        # resets it, and on Linux needs the kernel's driver gone first); on Linux the
        # FTDI serial driver usually owns the bridge and is detached for the session
        # and handed back on close. Windows/macOS have nothing to detach.
        try:
            configured = dev.get_active_configuration() is not None
        except (NotImplementedError, usb.core.USBError):
            configured = False
        try:
            if dev.is_kernel_driver_active(0):
                dev.detach_kernel_driver(0)
                self._reattach = True
        except (NotImplementedError, usb.core.USBError):
            pass
        if not configured:
            try:
                dev.set_configuration()
            except usb.core.USBError:
                pass
        usb.util.claim_interface(dev, 0)
        self.dev = dev
        try:
            self.configure()
            self._drain()
            self._start_reader()
        except Exception:
            self.close()
            raise

    def close(self):
        """Stop the reader, give the interface back. Safe to call twice."""
        self._stop_reader()
        if self.dev is not None:
            import usb.util
            try:
                usb.util.release_interface(self.dev, 0)
            except Exception:
                pass
            if self._reattach:                          # give /dev/ttyUSB* back
                self._reattach = False
                try:
                    self.dev.attach_kernel_driver(0)
                except Exception:
                    pass
            usb.util.dispose_resources(self.dev)
            self.dev = None

    def configure(self):
        """The FTDI chip is in UART mode with a microcontroller behind it: reset,
        8N1, no flow control, 3 000 000 / 8 = 375 000 baud, 1 ms latency timer
        (the standard FTDI vendor requests, in the order the vendor tool sends them)."""
        def req(code, value=0, index=0):
            self.dev.ctrl_transfer(0x40, code, value, index, None, 1000)
        req(0x00, 0)                      # reset
        req(0x00, 2)                      # purge TX
        req(0x00, 1)                      # purge RX
        req(0x04, 0x0008)                 # 8 data bits, no parity, 1 stop
        req(0x02, 0)                      # no flow control
        req(0x03, 0x0008, 0)              # baud divisor 8
        req(0x09, 1)                      # latency timer 1 ms

    def purge(self):
        """FTDI purge requests (RX 1, TX 2), then throw away what the reader holds."""
        for v in (1, 2):
            self.dev.ctrl_transfer(0x40, 0x00, v, 0, None, 1000)
        time.sleep(0.05)
        with self._cond:
            self._buf.clear()

    # -- the reader thread
    def _drain(self):
        import usb.core
        for _ in range(8):
            try:
                self.dev.read(EP_IN, 512, 50)
            except usb.core.USBError:
                break

    def _start_reader(self):
        self._stop = False
        self._error = None
        self._buf.clear()
        self._thread = threading.Thread(target=self._pump, name="bdm100-in", daemon=True)
        self._thread.start()

    def _stop_reader(self):
        t = self._thread
        if t is not None:
            self._stop = True
            t.join(2.0)                   # the chip answers an idle poll every ~1 ms
            self._thread = None

    def _pump(self):
        import usb.core
        dev = self.dev
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            k32.SetThreadPriority(k32.GetCurrentThread(), 2)      # THREAD_PRIORITY_HIGHEST
        except Exception:
            pass
        while not self._stop:
            try:
                # a short timeout only so the stop flag is seen; with the chip's
                # idle status packets a request returns within a millisecond
                raw = bytes(dev.read(EP_IN, PKT * 16, 500))
            except usb.core.USBError as e:
                if getattr(e, "errno", None) in (None, 10060, 110) or "timeout" in str(e).lower():
                    self.history.append((time.time(), -1))
                    continue
                with self._cond:
                    self._error = e
                    self._cond.notify_all()
                return
            except Exception as e:                    # noqa: BLE001 - the device went away under us
                if not self._stop:
                    with self._cond:
                        self._error = e
                        self._cond.notify_all()
                return
            payload = b"".join(raw[i + 2:i + PKT] for i in range(0, len(raw), PKT))
            self.history.append((time.time(), len(raw)))
            if payload:
                with self._cond:
                    self._buf += payload
                    self._cond.notify_all()

    def write(self, data: bytes):
        if self.trace:
            self.trace("OUT", data)
        self.dev.write(EP_OUT, data, 5000)

    def read(self, n: int, timeout: float = 2.0) -> bytes:
        """Exactly ``n`` payload bytes (the 2 status bytes of each 64-byte
        packet were dropped by the reader)."""
        end = time.time() + timeout
        with self._cond:
            while len(self._buf) < n:
                if self._error is not None:
                    raise BdmError("USB error: %s" % self._error)
                left = end - time.time()
                if left <= 0:
                    if self.trace:
                        self.trace("PARTIAL", bytes(self._buf))
                        t0 = time.time()
                        self.trace("HISTORY", ("; ".join("%.3f:%d" % (t - t0, n) for t, n in self.history)).encode())
                    raise BdmError("timeout: wanted %d bytes, got %d" % (n, len(self._buf)))
                self._cond.wait(left)
            out = bytes(self._buf[:n])
            del self._buf[:n]
        if self.trace:
            self.trace("IN", out)
        return out

    def flush_input(self):
        """Let the line go quiet, then forget everything received so far."""
        time.sleep(0.15)
        with self._cond:
            self._buf.clear()

    def read_stream(self, n: int, quiet: float = 0.05, timeout: float = 5.0) -> bytes:
        """Up to ``n`` bytes of a stream whose length may come up short: returns once
        ``n`` have arrived, or once the line has been quiet for ``quiet`` seconds after
        the first byte, or (with nothing at all) after ``timeout``."""
        end = time.time() + timeout
        last_len, last_change = 0, time.time()
        with self._cond:
            while True:
                have = len(self._buf)
                now = time.time()
                if have >= n:
                    break
                if have != last_len:
                    last_len, last_change = have, now
                elif have and now - last_change >= quiet:
                    break
                if self._error is not None:
                    raise BdmError("USB error: %s" % self._error)
                if now >= end:
                    break
                self._cond.wait(min(0.01, max(end - now, 0)))
            k = min(len(self._buf), n)
            out = bytes(self._buf[:k])
            del self._buf[:k]
        if self.trace:
            self.trace("IN", out)
        return out


class SimLink:
    """A fake interface plus target, enough for the frames :class:`Bdm` sends.

    The target has a word-addressed memory (``mem``: dict address -> 32-bit
    value is too slow for flash, so ``flash`` maps a base address to a
    bytearray) and a tiny PowerPC executor for the opcodes above.
    """

    MFSPR = {OP_MFSPR_R1_DPDR: 1, OP_MFSPR_R2_DPDR: 2, OP_MFSPR_R3_DPDR: 3, OP_MFSPR_R4_DPDR: 4,
             OP_MFSPR_R5_DPDR: 5, OP_MFSPR_R6_DPDR: 6, OP_MFSPR_R7_DPDR: 7}
    STH = {OP_STH_R3_0_R2: 3, OP_STH_R4_0_R2: 4, OP_STH_R5_0_R2: 5, OP_STH_R6_0_R2: 6,
           OP_STH_R7_0_R2: 7}

    def __init__(self, flash=None, pvr=0x00020020, immr=0x36200000, eeprom=b"", shadow=b"",
                 flash_id=0x00008835):
        self.flash = flash or {}                # base address -> bytearray
        self.flash_id, self.id_mode = flash_id, False
        self.eeprom, self.shadow = bytes(eeprom), bytes(shadow)
        self.shadow_on = False
        self._ee_runs = 0
        self.regs = {n: 0 for n in range(1, 8)}
        self.pvr, self.immr = pvr, immr
        self.out = b""                          # bytes the host has yet to read
        self.pending: Optional[int] = None      # DPDR value waiting to be shifted out
        self.log: List[Tuple[str, bytes]] = []
        self.want: Optional[int] = None         # register the next data word goes to
        self.started = False
        self.programs: List[bytes] = []
        self.regwrites = []                     # (addr, value, size) for tests
        self.ram = {}                           # internal RAM words (code the host loads and runs)
        self.sprs = {}                          # special-purpose registers the host sets
        self.running = False                    # the CPU left debug mode and has not come back
        self.hang_on_rfi = False                # test: code that never returns
        self.rfi_count = 0

    # -- bytes in
    def write(self, data: bytes):
        self.log.append(("OUT", bytes(data)))
        i = 0
        while i < len(data):
            c = data[i]
            if c == 0x00:                       # 512-byte flush: skip the run of zeros
                while i < len(data) and data[i] == 0:
                    i += 1
            elif c == 0xA0:
                i += 1
            elif c == 0x1E:
                self.running = False            # the start-up sequence takes the CPU back
                self.out += b"\x55"; i += 1
            elif c == 0xA2:
                self.programs.append(bytes(data[i + 1:i + 257])); self.out += b"\x55"; i += 257
                if self.programs[-1] == PROG_EEPROM:
                    self._ee_runs = 0
            elif c == 0xA7:
                prog = self.programs[-1] if self.programs else b""
                if prog == PROG_EEPROM:
                    k = self._ee_runs
                    self.out += bytes([self.eeprom[k] if k < len(self.eeprom) else 0xFF])
                    self._ee_runs += 1
                elif prog[:128] == WORDS_CODE:
                    self._run_words(prog[128:])
                elif prog[:192] == ROW_CODE:
                    self._run_row(prog[192:])
                self.out += b"\x55"; i += 2
            elif c == 0xA5:
                self._stream(); i += 1
            elif c == 0xA4:
                self._packet(data[i + 1], ~int.from_bytes(data[i + 2:i + 6], "big") & M32)
                i += 6
            else:
                raise BdmError("sim: unknown command byte %02x" % c)

    def read(self, n: int, timeout: float = 2.0) -> bytes:
        if len(self.out) < n:
            raise BdmError("timeout: wanted %d bytes, got %d" % (n, len(self.out)))
        r, self.out = self.out[:n], self.out[n:]
        self.log.append(("IN", bytes(r)))
        return bytes(r)

    def flush_input(self):
        self.out = b""

    def read_stream(self, n: int, quiet: float = 0.05, timeout: float = 5.0) -> bytes:
        r, self.out = self.out[:n], self.out[n:]
        self.log.append(("IN", bytes(r)))
        return bytes(r)

    def open(self): pass
    def close(self): pass
    def purge(self): self.out = b""

    # -- the target
    def _answer(self, pending):
        if self.running:
            self.out += b"\x01\xff\xff\xff\xff"      # the port is not in debug mode: sequencing error
        elif pending is not None:
            self.out += b"\x00" + struct.pack(">I", pending)
        else:
            self.out += b"\x03\xff\xff\xff\xff"

    def _packet(self, ctl, word):
        if self.running:
            self._answer(None)
            return
        if ctl == CTL_DATA:
            if self.want is not None:           # the mfspr before it takes this word
                self.regs[self.want] = word
                self.want = None
            self._answer(None)
            return
        reply_pending = self.pending
        self.pending = None
        dpdr_write = False
        if word == OP_NOP:
            pass
        elif word in self.MFSPR:
            self.want = self.MFSPR[word]
        elif word == OP_MFPVR_R1:
            self.regs[1] = self.pvr
        elif word == OP_MFSPR_R1_IMMR:
            self.regs[1] = self.immr
        elif word == OP_MTSPR_IMMR_R2:
            self.immr = self.regs[2]
        elif word == OP_MTSPR_DPDR_R1:
            self._next_pending = self.regs[1]
        elif word == OP_MTSPR_DPDR_R2:
            self._next_pending = self.regs[2]
        elif word == OP_STW_R3_0_R2:
            self._store(self.regs[2], self.regs[3], 4)
        elif word in self.STH:
            self._store(self.regs[2], self.regs[self.STH[word]] & 0xFFFF, 2)
        elif word == OP_STB_R3_0_R2:
            self._store(self.regs[2], self.regs[3] & 0xFF, 1)
        elif word == OP_STWU_R1_0_R2:
            self._store(self.regs[2], self.regs[1], 4)
        elif word == OP_STWU_R3_4_R2:
            self.regs[2] = (self.regs[2] + 4) & M32
            self._store(self.regs[2], self.regs[3], 4)
        elif word == OP_STWU_R1_0_R5:
            self._store(self.regs[5], self.regs[1], 4)
        elif word == OP_STWU_R4_0_R5:
            self._store(self.regs[5], self.regs[4], 4)
        elif word == OP_LWZ_R1_0_R2:
            self.regs[1] = self._load(self.regs[2], 4)
        elif word == OP_LHZ_R1_0_R2:
            self.regs[1] = self._load(self.regs[2], 2)
        elif word == OP_RFI:
            self._rfi()
        elif word & 0xFC1FFFFF == 0x7C0000A6:           # mfmsr rD
            self.regs[(word >> 21) & 31] = 0
        elif word & 0xFC0007FF in (0x7C0003A6, 0x7C0002A6):
            reg = (word >> 21) & 31
            spr = ((word >> 16) & 31) | (((word >> 11) & 31) << 5)
            if word & 0x7FF == 0x3A6:                  # mtspr
                if spr == 630:
                    self._next_pending = self.regs[reg]
                    dpdr_write = True
                else:
                    self.sprs[spr] = self.regs[reg]
            else:                                       # mfspr
                self.regs[reg] = self.sprs.get(spr, 0)
                if spr == 148:
                    self.sprs[spr] = 0                  # the exception-cause register clears on a read
        else:
            raise BdmError("sim: unsupported opcode %08x" % word)
        if reply_pending is not None:
            self.out += b"\x00" + struct.pack(">I", reply_pending)
        else:
            self.out += b"\x03\xff\xff\xff\xff"
        if word in (OP_MTSPR_DPDR_R1, OP_MTSPR_DPDR_R2) or dpdr_write:
            self.pending = self._next_pending

    def _run_words(self, data: bytes):
        """What the data-loader program makes the target do: 32 times
        ``stwu r1,0(r2)``, load r3 with the next word, ``stwu r3,4(r2)``."""
        for k in range(0, 128, 4):
            self._store(self.regs[2], self.regs[1], 4)
            self.regs[3] = int.from_bytes(bytes(b ^ 0xFF for b in data[k:k + 4]), "big")
            self.regs[2] = (self.regs[2] + 4) & M32
            self._store(self.regs[2], self.regs[3], 4)

    def _run_row(self, data: bytes):
        """What the row-loader program makes the target do, per word: select
        programming (r1 -> r5), latch the word at the next address, high voltage on
        (r4 -> r5)."""
        for k in range(0, 64, 4):
            self._store(self.regs[5], self.regs[1], 4)
            self.regs[3] = int.from_bytes(bytes(b ^ 0xFF for b in data[k:k + 4]), "big")
            self.regs[2] = (self.regs[2] + 4) & M32
            self._store(self.regs[2], self.regs[3], 4)
            self._store(self.regs[5], self.regs[4], 4)

    ID_COMMANDS = (0xFFFFFF90, 0x3AFFFF77)

    def _rfi(self):
        """Leave debug mode at SRR0. The only code the sim runs is the checksum
        routine (when the debug-enable register is set so that its trap comes back)."""
        self.rfi_count += 1
        pc = self.sprs.get(26, 0)
        code = tuple(self.ram.get(pc + 4 * i) for i in range(len(SUM_ROUTINE)))
        if (self.hang_on_rfi or code != SUM_ROUTINE or self.sprs.get(149) != SUM_DER
                or pc != SUM_RAM):
            self.running = True
            return
        addr, words = self.regs[3], self.regs[4]
        data = self._mem(addr, words * 4)
        self.regs[5], self.regs[6] = sum_words(data)
        self.sprs[148] = 0x00800000                     # the program-trap bit
        self.sprs[26] = pc + 4 * (len(SUM_ROUTINE) - 1)

    def _mem(self, addr, size):
        """``size`` bytes of the target as the CPU reads them (flash by its base)."""
        for base, mem in self.flash.items():
            if base <= addr and addr + size <= base + len(mem):
                return bytes(mem[addr - base:addr - base + size])
        return b"".join(self._load(addr + k, 4).to_bytes(4, "big") for k in range(0, size, 4))

    def _store(self, addr, val, size):
        if 0x3F8000 <= addr < 0x400000 and size == 4:
            self.ram[addr] = val
        self.regwrites.append((addr, val, size))
        if size == 4 and any(base <= addr < base + len(mem) for base, mem in self.flash.items()):
            self.id_mode = val in self.ID_COMMANDS or (self.id_mode and (val & 0xFF) != 0xFF)
        if addr == 0x002FC800:
            self.shadow_on = val == 0x49FF0000
        self.array_mode = (val & 0xFF) == 0xFF if size == 4 else getattr(self, "array_mode", True)

    def _load(self, addr, size):
        if 0x3F8000 <= addr < 0x400000 and size == 4:
            return self.ram.get(addr, 0)
        for base, mem in self.flash.items():
            if base <= addr < base + len(mem):
                if self.id_mode and addr == base + 4 and size == 4:
                    return self.flash_id
                return int.from_bytes(mem[addr - base:addr - base + size], "big")
        return 0

    def _stream(self):
        start = (self.regs[2] + 4) & M32
        data = bytearray()
        for base, mem in self.flash.items():
            if base <= start < base + len(mem):
                data = bytearray(mem[start - base:start - base + 4096])
        if self.shadow_on and start == 0:
            data = bytearray(self.shadow[:4096])
        data += b"\xff" * (4096 - len(data))
        self.out += b"\xff\xff\xff\xff" + bytes(data) + b"\x55"
        self.pending = int.from_bytes(data[-4:], "big")
        self.regs[2] = (start + 4096) & M32


# ===================================================================== frames

def packet_bytes(ctl: int, value: int) -> bytes:
    """One debug-port packet as sent: ``a4``, the control byte and the 32-bit
    word, inverted. A batch is just these back to back (each keeps its ``a4``)."""
    return bytes([0xA4, ctl]) + struct.pack(">I", ~value & M32)


class Bdm:
    """The frame layer plus the target accesses the flash code needs."""

    def __init__(self, link, trace: Trace = None):
        self.link = link
        self.trace = trace
        self.started = False
        self.retries = 0                  # short stream blocks that had to be read again
        self.settle = 4.0                 # what start() was given, for restart()
        self.internal_enabled = False     # enable_internal_flash() has been done this session
        self.cpu_sum = True               # the CPU-side checksum is usable (bdm100_sum)
        self.sum_state = None             # bdm100_sum's per-session state
        self.cleanups: List[Callable[[], None]] = []   # run before the target is released

    BLOCK_TRIES = 10

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        """Release the target (closing program) if a session was started, then
        let go of the USB interface. Safe to call twice and after an error."""
        try:
            if self.started:
                for fn in self.cleanups:
                    try:
                        fn()
                    except Exception:
                        pass
                self.cleanups = []
                self.started = False
                self.stop()
        except Exception:
            pass
        finally:
            self.link.close()

    def restart(self):
        """Start the session over (the CPU did not come back from code it was sent
        to run, or the interface lost its place): release the target, take it
        through the start-up again, and put back what the writers rely on."""
        self.cleanups = []
        self.sum_state = None
        try:
            self.stop()
        except Exception:
            pass
        self.link.flush_input()
        self.start(settle=self.settle)
        self.identify()
        self.disable_watchdog()
        if self.internal_enabled:
            self.enable_internal_flash()

    # -- raw frames
    def _expect55(self, what: str):
        r = self.link.read(1)
        if r != b"\x55":
            raise BdmError("%s: expected 55, got %s" % (what, r.hex()))

    def load(self, program: bytes):
        """``a2``: put 256 bytes into the interface's RAM."""
        if len(program) != 256:
            raise ValueError("a program is 256 bytes")
        self.link.write(b"\xa2" + program)
        self._expect55("load")

    def run(self):
        """``a7 a5``: run the loaded program."""
        self.link.write(b"\xa7\xa5")
        self._expect55("run")

    def recover(self):
        """After a lost reply: let the interface finish whatever frame it is still
        executing, then drop what has arrived, so the next frame starts clean."""
        time.sleep(0.5)
        self.link.flush_input()

    def packets(self, items) -> List[Tuple[int, int]]:
        """Send (ctl, value) debug-port packets back to back (one USB frame);
        -> [(status, value)] per packet. Status 0 = ``value`` is valid."""
        items = list(items)
        out = []
        for lo in range(0, len(items), 580):          # the largest frame seen
            chunk = items[lo:lo + 580]
            self.link.write(b"".join(packet_bytes(c, v) for c, v in chunk))
            raw = self.link.read(5 * len(chunk))
            out += [(raw[i], int.from_bytes(raw[i + 1:i + 5], "big")) for i in range(0, len(raw), 5)]
        return out

    # -- session
    def start(self, settle: float = 4.0):
        """The start-up the vendor tool performs: flush, ``a0``, ``1e``, then the
        two pin programs (with a wait between them)."""
        self.started = True               # from here on close() runs the closing program
        self.settle = settle
        # The first handshake on a freshly connected interface (the first open after its
        # driver was installed) has gone unanswered once, with the second try answered
        # at once, so it is tried again after the line is resynchronised. Nothing has
        # reached the target yet at this point.
        for attempt in (1, 2):
            self.link.write(b"\x00" * 512)
            time.sleep(0.11)
            self.link.purge()             # the vendor tool purges RX six times and TX once here
            self.link.write(b"\xa0")
            self.link.write(b"\x1e")
            try:
                self._expect55("1e")
                break
            except BdmError:
                if attempt == 2:
                    raise
                if self.trace:
                    self.trace("RETRY", b"start-up handshake")
                time.sleep(0.3)
        self.load(PROG_START_A)
        self.run()
        time.sleep(settle)
        self.load(PROG_START_B)
        self.run()

    def stop(self):
        """Release the target (the vendor tool's closing program)."""
        self.link.write(b"\x00" * 512)
        self.load(PROG_STOP)
        self.run()

    # -- target accesses (CPU in debug mode)
    def write32(self, addr: int, value: int):
        self.packets([(CTL_INSN, OP_MFSPR_R2_DPDR), (CTL_DATA, addr),
                      (CTL_INSN, OP_MFSPR_R3_DPDR), (CTL_DATA, value),
                      (CTL_INSN, OP_STW_R3_0_R2)])

    def read32(self, addr: int) -> int:
        r = self.packets([(CTL_INSN, OP_MFSPR_R2_DPDR), (CTL_DATA, addr),
                          (CTL_INSN, OP_LWZ_R1_0_R2), (CTL_INSN, OP_MTSPR_DPDR_R1),
                          (CTL_INSN, OP_NOP)])
        st, v = r[-1]
        if st != 0:
            raise BdmError("read %08x: no data (status %02x)" % (addr, st))
        return v

    def identify(self) -> Tuple[int, int]:
        """-> (debug-port/CPU version, part number word) as the vendor tool prints them."""
        r = self.packets([(CTL_INSN, OP_MFPVR_R1), (CTL_INSN, OP_MTSPR_DPDR_R1), (CTL_INSN, OP_NOP),
                          (CTL_INSN, OP_MFSPR_R1_IMMR), (CTL_INSN, OP_MTSPR_DPDR_R1), (CTL_INSN, OP_NOP)])
        if r[2][0] or r[5][0]:
            raise BdmError("no answer from the target (is it powered and wired?)")
        return r[2][1], r[5][1]

    # -- external flash (32-bit wide burst flash behind chip select 0)
    SYPCR = 0x002FC004                      # system protection control: watchdog

    def disable_watchdog(self):
        self.write32(self.SYPCR, 0xFFFFFF0B)

    def flash_ids(self, chip_base: int, id_command: int = 0xFFFFFF90, clear_first: bool = True) -> int:
        """Read-ID command (after a clear-status one where the chip takes it), device
        code at +4, back to array mode."""
        if clear_first:
            self.write32(chip_base, 0xFFFFFF50)
        self.write32(chip_base, id_command)
        code = self.read32(chip_base + 4)
        self.write32(chip_base, 0xFFFFFFFF)
        return code

    def detect(self) -> "Target":
        """Which ECU is on the interface, from the part number the CPU reports.
        Raises :class:`BdmError` for a part this module does not know."""
        _version, part = self.identify()
        t = TARGETS.get(part)
        if t is None:
            raise BdmError("part number %08x is not a known EDC16 (%s)" % (
                part, ", ".join("%08x %s" % (p, x.name) for p, x in TARGETS.items())))
        return t

    def target_flash_id(self, t: "Target") -> int:
        """The external flash's device code, read the way ``t`` wants it."""
        return self.flash_ids(t.ext_base, t.id_command, t.clear_first)

    def read_flash(self, start: int, length: int, chip_base: int,
                   progress: Optional[Callable[[int, int], None]] = None) -> bytes:
        """``length`` bytes (a multiple of 4096) from the flash at ``chip_base``;
        the array-read command is sent before each block, as the vendor tool does."""
        out = bytearray()
        for off in range(0, length, 4096):
            self.write32(chip_base, 0xFFFFFFFF)
            out += self.read_block(start + off)
            if progress:
                progress(off + 4096, length)
        return bytes(out)

    # -- internal flash, its configuration block, serial EEPROM
    IMMR_FLEN = 0x00000800                  # IMMR value that maps the internal flash
    UC3FMCR = 0x002FC800                    # internal flash control: shadow-row select
    UC3FMCR_NORMAL, UC3FMCR_SHADOW = 0x41FF0000, 0x49FF0000
    EE_PORT, EE_DIR = 0x00305014, 0x00305016    # the port bits the EEPROM hangs on
    EE_READ_CMD = 0x03

    def enable_internal_flash(self):
        self.internal_enabled = True
        self.packets([(CTL_INSN, OP_MFSPR_R2_DPDR), (CTL_DATA, self.IMMR_FLEN),
                      (CTL_INSN, OP_MTSPR_IMMR_R2)])

    def read_internal_flash(self, length: int = 0x80000,
                            progress: Optional[Callable[[int, int], None]] = None) -> bytes:
        """The internal flash from address 0 (``enable_internal_flash`` first)."""
        out = bytearray()
        for off in range(0, length, 4096):
            out += self.read_block(off, top=off + 4096 >= 0x80000)
            if progress:
                progress(off + 4096, length)
        return bytes(out)

    def read_config_block(self) -> bytes:
        """The 4 KB configuration (shadow) row: select it, read at address 0, and
        always put the control register back."""
        self.write32(self.UC3FMCR, self.UC3FMCR_SHADOW)
        try:
            return self.read_block(0)
        finally:
            self.write32(self.UC3FMCR, self.UC3FMCR_NORMAL)

    def _write16_packets(self, addr: int, value: int):
        return [(CTL_INSN, OP_MFSPR_R2_DPDR), (CTL_DATA, addr),
                (CTL_INSN, OP_MFSPR_R3_DPDR), (CTL_DATA, value), (CTL_INSN, OP_STH_R3_0_R2)]

    def read16(self, addr: int) -> int:
        r = self.packets([(CTL_INSN, OP_MFSPR_R2_DPDR), (CTL_DATA, addr),
                          (CTL_INSN, OP_LHZ_R1_0_R2), (CTL_INSN, OP_MTSPR_DPDR_R1),
                          (CTL_INSN, OP_NOP)])
        if r[-1][0] != 0:
            raise BdmError("read %08x: no data" % addr)
        return r[-1][1]

    def _eeprom_command(self, bits: int, nbits: int = 24):
        """Port writes that clock ``bits`` (MSB first) into the EEPROM, as the vendor
        tool does: data on bit 1 of the port, clock on bit 2, and a read of the
        port per bit. r2 holds the port address throughout. The program loaded
        for it then clocks the data bytes out."""
        pk = []
        pk += self._write16_packets(self.EE_DIR, 0x0E)
        pk += self._write16_packets(self.EE_PORT, 0x0E)
        pk += self._write16_packets(self.EE_PORT, 0x06)
        pk += [(CTL_INSN, OP_MFSPR_R3_DPDR), (CTL_DATA, 0), (CTL_INSN, OP_STH_R3_0_R2)]
        seq = [(bits >> (nbits - 1 - k)) & 1 for k in range(nbits)]
        for k, b in enumerate(seq):
            pk += [(CTL_INSN, OP_LHZ_R1_0_R2), (CTL_INSN, OP_MTSPR_DPDR_R1)]
            for v in ((0x75 | (b << 1),) + ((0x71 | (seq[k + 1] << 1),) if k + 1 < nbits else ())):
                pk += [(CTL_INSN, OP_MFSPR_R3_DPDR), (CTL_DATA, v), (CTL_INSN, OP_STH_R3_0_R2)]
        # registers the loaded program expects: r3 = 0, r4 = 4
        pk += [(CTL_INSN, OP_MFSPR_R3_DPDR), (CTL_DATA, 0), (CTL_INSN, OP_MFSPR_R4_DPDR), (CTL_DATA, 4)]
        return pk

    def read_eeprom(self, size: int = 4096, tries: int = 3,
                    progress: Optional[Callable[[int, int], None]] = None) -> bytes:
        """The serial EEPROM, read sequentially from address 0. One byte per ``a7 a5``
        (answer: the byte, then 55; the first one already returns byte 0). A lost answer cannot be asked for again (the
        EEPROM has already moved on), so the whole read starts over."""
        last = None
        for _ in range(tries):
            try:
                return self._read_eeprom_once(size, progress)
            except BdmError as e:
                last = e
                self.retries += 1
                self.link.flush_input()                  # drop whatever is still arriving
        raise BdmError("EEPROM read failed %d times: %s" % (tries, last))

    def _read_eeprom_once(self, size, progress) -> bytes:
        self.load(PROG_EEPROM)
        self.link.write(b"\x00" * 512)
        try:
            self.packets(self._eeprom_command(self.EE_READ_CMD << 16))
            out = bytearray()
            for i in range(size):
                self.link.write(b"\xa7\xa5")
                r = self.link.read(2)
                if r[1] != 0x55:
                    raise BdmError("EEPROM byte %d: answer %s" % (i, r.hex()))
                out.append(r[0])
                if progress and (i + 1) % 256 == 0:
                    progress(i + 1, size)
            return bytes(out)
        finally:
            try:
                self.packets(self._write16_packets(self.EE_PORT, 0x7D))      # deselect
            except BdmError:
                pass

    def read_block(self, addr: int, top: bool = False) -> bytes:
        """4096 bytes starting at ``addr`` (the stream loop pre-increments, so
        the CPU register is loaded with addr - 4). ``top`` says the block ends at
        the top of a memory: the loop's last pre-increment then goes nowhere and
        the register is left at the last word, addr + 4092."""
        for attempt in range(self.BLOCK_TRIES):
            self.packets([(CTL_INSN, OP_MFSPR_R2_DPDR), (CTL_DATA, (addr - 4) & M32)])
            self.link.write(b"\xa5")
            raw = self.link.read_stream(4101)
            # Then the CPU's address register, which a stream leaves at addr + 4096.
            reg = self.packets([(CTL_INSN, OP_NOP), (CTL_INSN, OP_MTSPR_DPDR_R2),
                                (CTL_INSN, OP_NOP)])[2]
            ends = [(addr + 4096) & M32] + ([(addr + 4092) & M32] if top else [])
            if len(raw) == 4101 and raw[-1] == 0x55 and reg[0] == 0 and reg[1] in ends:
                return raw[4:4100]
            # A stream sometimes arrives short (the vendor tool sees this too and
            # asks again), and once in a while a whole 4101-byte stream comes from
            # the wrong address (the CPU had not taken the new address, so the next
            # 4 KB after the previous block came back); the end address above
            # catches that. Read it again.
            self.retries += 1
            if self.trace:
                self.trace("RETRY", b"%08x %d" % (addr, len(raw)))
            self.link.flush_input()             # let the line go quiet, drop stray bytes
        raise BdmError("block at %08x: %d bad reads in a row" % (addr, self.BLOCK_TRIES))
