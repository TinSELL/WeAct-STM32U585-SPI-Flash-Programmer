#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WeAct STM32U585CIU6 USB-to-SPI Flash Programmer Host Tool (Optimized for NB25WD40)
Compatible with standard flashrom `serprog` v1 protocol over USB CDC-ACM,
with automatic fallback to PWLink Lite / CMSIS-DAP SWD high-speed SPI mailbox.

Wiring (WeAct STM32U585CIU6 <-> NB25WD40 / 25-Series SPI NOR Flash, 3.3V):
  PA4  <-> Pin 1 (CS#)
  PA6  <-> Pin 2 (SO / IO1 / MISO, from flash)
  PA2  <-> Pin 3 (WP#)               [Driven HIGH 3.3V; optional if target PCB pulls WP# up]
  GND  <-> Pin 4 (VSS / GND)
  PA7  <-> Pin 5 (SI / IO0 / MOSI, to flash)
  PA5  <-> Pin 6 (SCLK)
  PA3  <-> Pin 7 (HOLD# / NC)        [Driven HIGH 3.3V; Pin 7 is NC on NB25WD40BEIGR]
  3V3  <-> Pin 8 (VCC, 1.65V-3.6V)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional, Tuple

import serial
import serial.tools.list_ports

from programmer_paths import IMAGE_BIN, SYMBOLS, openocd, openocd_args

# serprog protocol constants (v1)
S_ACK = 0x06
S_NAK = 0x15

S_CMD_NOP         = 0x00
S_CMD_Q_IFACE     = 0x01
S_CMD_Q_CMDMAP    = 0x02
S_CMD_Q_PGMNAME   = 0x03
S_CMD_Q_SERBUF    = 0x04
S_CMD_Q_BUSTYPE   = 0x05
S_CMD_Q_OPBUF     = 0x07
S_CMD_Q_WRNMAXLEN = 0x08
S_CMD_O_INIT      = 0x0B
S_CMD_O_DELAY     = 0x0E
S_CMD_O_EXEC      = 0x0F
S_CMD_SYNCNOP     = 0x10
S_CMD_Q_RDNMAXLEN = 0x11
S_CMD_S_BUSTYPE   = 0x12
S_CMD_O_SPIOP     = 0x13
S_CMD_S_SPI_FREQ  = 0x14
S_CMD_S_PIN_STATE = 0x15

BUSTYPE_SPI = 0x08

# Standard SPI NOR Flash opcodes (NB25WD40 & JEDEC 25-series)
CMD_WRSR        = 0x01
CMD_PP          = 0x02
CMD_READ        = 0x03
CMD_WRDI        = 0x04
CMD_RDSR1       = 0x05
CMD_WREN        = 0x06
CMD_FAST_READ   = 0x0B
CMD_SE_4K       = 0x20
CMD_RDSR2       = 0x35
CMD_RDUID       = 0x4B
CMD_BE_32K      = 0x52
CMD_RDSFDP      = 0x5A
CMD_CE          = 0xC7
CMD_BE_64K      = 0xD8
CMD_RDID        = 0x9F
CMD_RELEASE_DP  = 0xAB

JEDEC_MANUFACTURERS = {
    0xBA: "Zetta (芯天下/Zetta - e.g. NB25WD40)",
    0x5E: "Zbit (恒烁/Zbit - e.g. ZB25WD40)",
    0xEF: "Winbond (华邦)",
    0xC8: "GigaDevice (兆易创新)",
    0x68: "BoyaMicro (博雅)",
    0x85: "Puya (普冉)",
    0x0B: "XTX (芯天下)",
    0x20: "Micron / XMC (镁光/新芯)",
    0xC2: "Macronix (旺宏)",
    0x1C: "EON (宜扬)",
    0xA1: "Fudan Micro (复旦微)",
    0x25: " Wuhan Xinxin / SK",
}

KNOWN_CHIPS = {
    (0xBA, 0x60, 0x13): ("NB25WD40 / ZD25WD40", 512 * 1024),
    (0xBA, 0x40, 0x13): ("NB25Q40 / ZD25Q40", 512 * 1024),
    (0x5E, 0x60, 0x13): ("ZB25WD40B", 512 * 1024),
    (0x5E, 0x40, 0x13): ("ZB25VQ40", 512 * 1024),
    (0xC8, 0x64, 0x13): ("GD25WD40C", 512 * 1024),
    (0xC8, 0x40, 0x13): ("GD25Q40C", 512 * 1024),
    (0xEF, 0x40, 0x13): ("W25Q40CL/BV", 512 * 1024),
    (0x68, 0x40, 0x13): ("BY25D40", 512 * 1024),
    (0x85, 0x60, 0x13): ("P25D40H / P25WD40", 512 * 1024),
}


def parse_intel_hex(hex_text: str, pad_byte: int = 0xFF) -> Tuple[int, bytes]:
    """Parse Intel HEX into (base_addr, contiguous_bytes)."""
    mem = {}
    ext_addr = 0
    min_addr = None
    max_addr = 0

    for line_no, raw_line in enumerate(hex_text.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        if not line.startswith(":"):
            raise ValueError(f"Invalid Intel HEX at line {line_no}: missing ':'")
        rec = bytes.fromhex(line[1:])
        if (sum(rec) & 0xFF) != 0:
            raise ValueError(f"Intel HEX checksum mismatch at line {line_no}")
        count = rec[0]
        addr16 = (rec[1] << 8) | rec[2]
        rtype = rec[3]
        payload = rec[4 : 4 + count]

        if rtype == 0x00:  # Data
            abs_addr = ext_addr + addr16
            if min_addr is None or abs_addr < min_addr:
                min_addr = abs_addr
            if abs_addr + count > max_addr:
                max_addr = abs_addr + count
            for i, b in enumerate(payload):
                mem[abs_addr + i] = b
        elif rtype == 0x01:  # EOF
            break
        elif rtype == 0x02:  # Extended Segment Address
            ext_addr = ((payload[0] << 8) | payload[1]) << 4
        elif rtype == 0x04:  # Extended Linear Address
            ext_addr = ((payload[0] << 8) | payload[1]) << 16

    if min_addr is None:
        return 0, b""
    out = bytearray([pad_byte] * (max_addr - min_addr))
    for addr, val in mem.items():
        out[addr - min_addr] = val
    return min_addr, bytes(out)


def load_image_file(path: Path) -> Tuple[int, bytes]:
    if path.suffix.lower() in (".hex", ".ihx"):
        txt = path.read_text(encoding="utf-8", errors="ignore")
        base, data = parse_intel_hex(txt)
        print(f"[FILE] Parsed Intel HEX '{path.name}': base=0x{base:06X}, size={len(data)} bytes")
        if base != 0 and base < 0x80000:
            # Prepend 0xFF padding from 0x000000 if base > 0 inside flash address space
            data = (b"\xFF" * base) + data
            base = 0
        return base, data
    data = path.read_bytes()
    return 0, data


class SerprogUSBTransport:
    """Standard flashrom serprog v1 over USB CDC-ACM."""

    def __init__(self, port: str, baudrate: int = 115200, timeout: float = 5.0):
        self.port_name = port
        self.ser = serial.Serial(
            port=port,
            baudrate=baudrate,
            timeout=timeout,
            write_timeout=timeout,
        )
        self.ser.dtr = True
        self.ser.rts = False
        time.sleep(0.05)
        self.ser.reset_input_buffer()
        self.ser.reset_output_buffer()
        self.max_wr_n = 4096
        self.max_rd_n = 4096
        self.pgm_name = ""
        self._sync_and_init()

    def close(self) -> None:
        if self.ser and self.ser.is_open:
            self.ser.close()

    def _read_exact(self, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = self.ser.read(n - len(buf))
            if not chunk:
                raise TimeoutError(f"USB serprog timeout waiting for {n - len(buf)}/{n} bytes on {self.port_name}")
            buf.extend(chunk)
        return bytes(buf)

    def _expect_ack(self, ctx: str = "") -> None:
        b = self._read_exact(1)[0]
        if b != S_ACK:
            raise RuntimeError(f"serprog NAK/unexpected byte 0x{b:02X} ({ctx})")

    def _sync_and_init(self) -> None:
        # Synchronize via S_CMD_SYNCNOP -> expects S_NAK (0x15) + S_ACK (0x06)
        synced = False
        for _ in range(4):
            self.ser.reset_input_buffer()
            self.ser.write(bytes([S_CMD_SYNCNOP]))
            self.ser.flush()
            rsp = self.ser.read(2)
            if rsp == bytes([S_NAK, S_ACK]):
                synced = True
                break
            time.sleep(0.05)
        if not synced:
            raise RuntimeError(f"Failed serprog SYNCNOP handshake on {self.port_name}")

        # Query interface version
        self.ser.write(bytes([S_CMD_Q_IFACE]))
        self._expect_ack("Q_IFACE")
        iface = struct.unpack("<H", self._read_exact(2))[0]
        if iface != 1:
            raise RuntimeError(f"Unsupported serprog interface version: {iface}")

        # Query programmer name
        self.ser.write(bytes([S_CMD_Q_PGMNAME]))
        self._expect_ack("Q_PGMNAME")
        self.pgm_name = self._read_exact(16).split(b"\x00", 1)[0].decode("ascii", errors="replace")

        # Query max SPI read/write sizes if supported
        self.ser.write(bytes([S_CMD_Q_CMDMAP]))
        self._expect_ack("Q_CMDMAP")
        cmdmap = self._read_exact(32)

        def has_cmd(c: int) -> bool:
            return bool(cmdmap[c >> 3] & (1 << (c & 7)))

        if has_cmd(S_CMD_Q_WRNMAXLEN):
            self.ser.write(bytes([S_CMD_Q_WRNMAXLEN]))
            self._expect_ack("Q_WRNMAXLEN")
            b3 = self._read_exact(3)
            v = b3[0] | (b3[1] << 8) | (b3[2] << 16)
            if v > 0:
                self.max_wr_n = min(v, 65536)

        if has_cmd(S_CMD_Q_RDNMAXLEN):
            self.ser.write(bytes([S_CMD_Q_RDNMAXLEN]))
            self._expect_ack("Q_RDNMAXLEN")
            b3 = self._read_exact(3)
            v = b3[0] | (b3[1] << 8) | (b3[2] << 16)
            if v > 0:
                self.max_rd_n = min(v, 65536)

        if has_cmd(S_CMD_S_BUSTYPE):
            self.ser.write(bytes([S_CMD_S_BUSTYPE, BUSTYPE_SPI]))
            self._expect_ack("S_BUSTYPE")

        self.has_pin_state = has_cmd(S_CMD_S_PIN_STATE)
        self.has_set_freq = has_cmd(S_CMD_S_SPI_FREQ)

    def set_pin_state(self, enable: bool) -> None:
        if self.has_pin_state:
            self.ser.write(bytes([S_CMD_S_PIN_STATE, 1 if enable else 0]))
            self._expect_ack("S_PIN_STATE")

    def set_spi_freq(self, freq_hz: int) -> int:
        if not self.has_set_freq:
            return freq_hz
        pkt = struct.pack("<BI", S_CMD_S_SPI_FREQ, freq_hz)
        self.ser.write(pkt)
        self._expect_ack("S_SPI_FREQ")
        return struct.unpack("<I", self._read_exact(4))[0]

    def spi_op(self, tx: bytes, rlen: int = 0) -> bytes:
        slen = len(tx)
        hdr = bytes([
            S_CMD_O_SPIOP,
            slen & 0xFF, (slen >> 8) & 0xFF, (slen >> 16) & 0xFF,
            rlen & 0xFF, (rlen >> 8) & 0xFF, (rlen >> 16) & 0xFF,
        ])
        self.ser.write(hdr + tx)
        self._expect_ack("O_SPIOP")
        if rlen > 0:
            return self._read_exact(rlen)
        return b""


class SWDMailboxTransport:
    """
    USB CMSIS-DAP (PWLink Lite) background SWD mailbox transport.
    Drives the exact same STM32U585 hardware SPI1 engine without halting the MCU!
    """

    MAGIC = 0x55355350  # "U5SP"

    def __init__(self, tcl_port: int = 6667):
        self.tcl_port = tcl_port
        self.proc: Optional[subprocess.Popen] = None
        self.sock: Optional[socket.socket] = None
        self.pgm_name = "WeAct-U5-SerPrg (via PWLink-SWD)"
        self.max_wr_n = 16384
        self.max_rd_n = 16384
        self.mb_addr = self._find_mailbox()
        try:
            self._start_openocd()
            vals = self._read_u32(self.mb_addr, 9)
            if len(vals) != 9 or vals[0] != self.MAGIC:
                raise RuntimeError("Wrong or inactive programmer firmware. Check firmware/mailbox.json.")
            self.tx_ptr, self.rx_ptr, self.rsp_ptr = vals[6:9]
        except Exception:
            self.close()
            raise

    def _start_openocd(self) -> None:
        cmd = [
            *openocd_args(),
            "-c", f"tcl_port {self.tcl_port}; gdb_port disabled; telnet_port disabled",
            "-c", "adapter driver cmsis-dap; cmsis_dap_vid_pid 0x0d28 0x0204; transport select swd; adapter speed 2000",
            "-f", "target/stm32u5x.cfg",
            "-c", "init",
        ]
        popen_kwargs = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        self.proc = subprocess.Popen(cmd, **popen_kwargs)
        t0 = time.time()
        while time.time() - t0 < 5.0:
            if self.proc.poll() is not None:
                raise RuntimeError(f"OpenOCD exited ({self.proc.returncode}). Check PWLink and STM32U5 support.")
            try:
                s = socket.create_connection(("127.0.0.1", self.tcl_port), timeout=1.0)
                s.settimeout(5.0)
                self.sock = s
                return
            except OSError:
                time.sleep(0.1)
        self.close()
        raise TimeoutError("Timed out connecting to OpenOCD TCL RPC server")

    def close(self) -> None:
        if self.sock:
            try:
                self._tcl("shutdown")
            except Exception:
                pass
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None
        if self.proc:
            try:
                self.proc.wait(timeout=2.0)
            except Exception:
                self.proc.kill()
            self.proc = None

    def _tcl(self, script: str) -> str:
        assert self.sock is not None
        self.sock.sendall(script.encode("ascii") + b"\x1a")
        buf = bytearray()
        while True:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("OpenOCD TCL socket closed")
            if 0x1A in chunk:
                idx = chunk.index(0x1A)
                buf.extend(chunk[:idx])
                break
            buf.extend(chunk)
        return buf.decode("utf-8", errors="replace").strip()

    def _find_mailbox(self) -> int:
        if not SYMBOLS.is_file():
            raise FileNotFoundError("Missing firmware/mailbox.json; run firmware_release.py after building.")
        meta = json.loads(SYMBOLS.read_text(encoding="utf-8"))
        if IMAGE_BIN.is_file() and hashlib.sha256(IMAGE_BIN.read_bytes()).hexdigest() != meta["bin_sha256"]:
            raise RuntimeError("firmware/mailbox.json does not match dist/weact_u585_serprog_spi.bin.")
        addr = int(meta["g_swd_mb"], 0)
        if addr % 4 or not (0x20000000 <= addr <= 0x200C0000 - 40):
            raise ValueError("Invalid g_swd_mb address in firmware/mailbox.json")
        return addr

    def _read_u32(self, addr: int, count: int) -> list[int]:
        res = self._tcl(f"read_memory 0x{addr:08x} 32 {count}")
        return [int(x, 0) for x in res.split()]

    def _write_u32(self, addr: int, values: list[int]) -> None:
        elems = " ".join(f"0x{v & 0xFFFFFFFF:08x}" for v in values)
        self._tcl(f"write_memory 0x{addr:08x} 32 {{{elems}}}")

    def _read_bytes(self, addr: int, length: int) -> bytes:
        out = bytearray()
        off = 0
        # Read 32-bit aligned bulk chunks for maximum SWD speed, 8-bit for tail
        while off + 4 <= length and ((addr + off) & 3) == 0:
            words = min((length - off) // 4, 512)
            res = self._tcl(f"read_memory 0x{addr + off:08x} 32 {words}")
            for tok in res.split():
                out.extend(struct.pack("<I", int(tok, 0)))
            off += words * 4
        if off < length:
            rem = length - off
            res = self._tcl(f"read_memory 0x{addr + off:08x} 8 {rem}")
            out.extend(int(x, 0) for x in res.split())
        return bytes(out)

    def _write_bytes(self, addr: int, data: bytes) -> None:
        off = 0
        n = len(data)
        while off + 4 <= n and ((addr + off) & 3) == 0:
            words = min((n - off) // 4, 512)
            chunk = data[off : off + words * 4]
            u32s = struct.unpack(f"<{words}I", chunk)
            elems = " ".join(f"0x{v:08x}" for v in u32s)
            self._tcl(f"write_memory 0x{addr + off:08x} 32 {{{elems}}}")
            off += words * 4
        if off < n:
            elems = " ".join(f"0x{b:02x}" for b in data[off:])
            self._tcl(f"write_memory 0x{addr + off:08x} 8 {{{elems}}}")

    def _exec_cmd(self, cmd: int, slen: int = 0, rlen: int = 0, timeout: float = 3.0) -> Tuple[int, int]:
        # Write slen (offset +12) and rlen (offset +16), then trigger cmd (offset +4)
        self._write_u32(self.mb_addr + 12, [slen, rlen])
        self._write_u32(self.mb_addr + 4, [cmd])
        t0 = time.time()
        while time.time() - t0 < timeout:
            vals = self._read_u32(self.mb_addr + 4, 5)  # cmd, status, slen, rlen, actual_hz
            if vals[0] == 0:
                status = struct.unpack("<i", struct.pack("<I", vals[1]))[0]
                return status, vals[4]
            time.sleep(0.002)
        raise TimeoutError(f"STM32U585 SWD mailbox command {cmd} timed out")

    def set_pin_state(self, enable: bool) -> None:
        st, _ = self._exec_cmd(3, 1 if enable else 0, 0)
        if st < 0:
            raise RuntimeError("SWD set_pin_state failed")

    def set_spi_freq(self, freq_hz: int) -> int:
        st, act = self._exec_cmd(2, freq_hz, 0)
        if st < 0:
            raise RuntimeError("SWD set_spi_freq failed")
        return act

    def spi_op(self, tx: bytes, rlen: int = 0) -> bytes:
        if tx:
            self._write_bytes(self.tx_ptr, tx)
        st, _ = self._exec_cmd(1, len(tx), rlen)
        if st < 0:
            raise RuntimeError(f"STM32U585 SPI1 transfer returned error {st}")
        if rlen > 0:
            return self._read_bytes(self.rx_ptr, rlen)
        return b""

    def test_serprog_engine(self, raw_cmd_stream: bytes) -> bytes:
        """Feed raw serprog protocol bytes directly into MCU serprog_feed_bytes() and capture reply."""
        self._write_bytes(self.tx_ptr, raw_cmd_stream)
        st, _ = self._exec_cmd(4, len(raw_cmd_stream), 0)
        if st < 0:
            raise RuntimeError("serprog engine self-test failed")
        rsp_len = self._read_u32(self.mb_addr + 36, 1)[0]
        return self._read_bytes(self.rsp_ptr, min(rsp_len, 256))


def open_programmer(port: Optional[str], transport: str, freq_hz: int):
    """Auto-detect WeAct STM32U585 native USB CDC port or PWLink Lite SWD."""
    if transport in ("auto", "usb"):
        candidates = []
        if port:
            candidates.append(port)
        else:
            for p in serial.tools.list_ports.comports():
                if (p.vid == 0x0483 and p.pid == 0x5710) or ("Serprog" in (p.description or "")):
                    candidates.insert(0, p.device)
        for dev in candidates:
            try:
                t = SerprogUSBTransport(dev)
                t.set_pin_state(True)
                act = t.set_spi_freq(freq_hz)
                print(f"[CONN] Connected via Native USB CDC ({dev}) -> '{t.pgm_name}', SPI1={act/1e6:.3f} MHz")
                return t
            except Exception as exc:
                if transport == "usb" or port:
                    raise RuntimeError(f"Failed to connect to serprog on {dev}: {exc}") from exc

        if transport == "usb":
            raise RuntimeError(
                "WeAct STM32U585 Native USB CDC (VID_0483&PID_5710) not found. "
                "Plug a USB-C data cable into the STM32U585 board's own USB-C port, or use --transport auto/swd."
            )

    # Fallback to PWLink Lite SWD mailbox
    t = SWDMailboxTransport()
    t.set_pin_state(True)
    act = t.set_spi_freq(freq_hz)
    print(f"[CONN] Connected via PWLink Lite USB-SWD -> '{t.pgm_name}', SPI1={act/1e6:.3f} MHz")
    return t


class SPIFlashManager:
    """High-level JEDEC 25-series SPI NOR Flash operations (optimized for NB25WD40 512 KB)."""

    DEFAULT_NB25WD40_SIZE = 512 * 1024
    PAGE_SIZE = 256
    SECTOR_SIZE = 4096
    BLOCK64_SIZE = 65536

    def __init__(self, tp):
        self.tp = tp

    def wake_up(self) -> None:
        self.tp.spi_op(bytes([CMD_RELEASE_DP, 0x00, 0x00, 0x00]), 1)

    def read_jedec_id(self) -> Tuple[int, int, int]:
        self.wake_up()
        raw = self.tp.spi_op(bytes([CMD_RDID]), 3)
        return raw[0], raw[1], raw[2]

    def read_uid(self) -> bytes:
        return self.tp.spi_op(bytes([CMD_RDUID, 0x00, 0x00, 0x00, 0x00]), 8)

    def read_sfdp_header(self) -> bytes:
        return self.tp.spi_op(bytes([CMD_RDSFDP, 0x00, 0x00, 0x00, 0x00]), 8)

    def read_sr1(self) -> int:
        return self.tp.spi_op(bytes([CMD_RDSR1]), 1)[0]

    def read_sr2(self) -> int:
        return self.tp.spi_op(bytes([CMD_RDSR2]), 1)[0]

    def wait_ready(self, timeout: float = 15.0) -> None:
        t0 = time.time()
        while True:
            sr1 = self.read_sr1()
            if (sr1 & 0x01) == 0:
                return
            if time.time() - t0 > timeout:
                raise TimeoutError(f"Timeout waiting for SPI Flash WIP=0 (SR1=0x{sr1:02X})")
            time.sleep(0.002)

    def write_enable(self) -> None:
        self.tp.spi_op(bytes([CMD_WREN]), 0)
        sr1 = self.read_sr1()
        if (sr1 & 0x02) == 0:
            raise RuntimeError(
                f"Flash Write Enable Latch (WEL) did not set (SR1=0x{sr1:02X}). "
                "Check VCC power, CS#/SI/SCLK wiring, and WP# pin."
            )

    def unlock_protection(self) -> None:
        sr1 = self.read_sr1()
        # Bits 2..7 in SR1 are BP0..BP2/TB/SEC/SRP0
        if (sr1 & 0xFC) != 0:
            print(f"[PROT] Flash SR1=0x{sr1:02X} has block protection bits set; unlocking -> 0x00...")
            self.write_enable()
            self.tp.spi_op(bytes([CMD_WRSR, 0x00]), 0)
            self.wait_ready(2.0)
            sr1_after = self.read_sr1()
            print(f"[PROT] SR1 after unlock: 0x{sr1_after:02X}")

    def detect_chip(self, require_valid: bool = True) -> Tuple[str, int]:
        mfg, mtype, cap = self.read_jedec_id()
        if (mfg, mtype, cap) in ((0xFF, 0xFF, 0xFF), (0x00, 0x00, 0x00)):
            msg = (
                f"No SPI Flash detected (JEDEC ID = {mfg:02X} {mtype:02X} {cap:02X}).\n"
                "  Checklist for WeAct STM32U585CIU6 <-> NB25WD40:\n"
                "    PA4 -> Pin 1 (CS#)       | 3V3 -> Pin 8 (VCC)\n"
                "    PA6 -> Pin 2 (SO / MISO) | PA3 -> Pin 7 (HOLD# / NC)\n"
                "    PA2 -> Pin 3 (WP#)       | PA5 -> Pin 6 (SCLK)\n"
                "    GND -> Pin 4 (VSS)       | PA7 -> Pin 5 (SI / MOSI)\n"
                "  Confirm common ground, supply voltage and bus isolation before retrying."
            )
            if require_valid:
                raise RuntimeError(msg)
            print(f"[WARN] {msg}")
            return "Unconnected", self.DEFAULT_NB25WD40_SIZE

        if (mfg, mtype, cap) in KNOWN_CHIPS:
            name, size = KNOWN_CHIPS[(mfg, mtype, cap)]
        else:
            vendor = JEDEC_MANUFACTURERS.get(mfg, f"Unknown(0x{mfg:02X})")
            size = (1 << cap) if (0x10 <= cap <= 0x19) else self.DEFAULT_NB25WD40_SIZE
            name = f"{vendor} [Type=0x{mtype:02X}, Cap=0x{cap:02X}]"
        return name, size

    def read_range(self, addr: int, length: int, show_progress: bool = True) -> bytes:
        chunk_max = min(self.tp.max_rd_n, 16384)
        out = bytearray()
        t0 = time.time()
        while len(out) < length:
            cur = addr + len(out)
            n = min(chunk_max, length - len(out))
            cmd = bytes([CMD_READ, (cur >> 16) & 0xFF, (cur >> 8) & 0xFF, cur & 0xFF])
            out.extend(self.tp.spi_op(cmd, n))
            if show_progress:
                pct = len(out) * 100.0 / max(length, 1)
                dt = max(time.time() - t0, 1e-3)
                kbps = (len(out) / 1024.0) / dt
                print(f"\r[READ] 0x{addr:06X}..0x{cur+n:06X} ({pct:5.1f}%, {kbps:6.1f} KB/s)", end="", flush=True)
        if show_progress:
            print()
        return bytes(out)

    def erase_chip(self) -> None:
        self.unlock_protection()
        print("[ERASE] Performing full Chip Erase (0xC7)...")
        t0 = time.time()
        self.write_enable()
        self.tp.spi_op(bytes([CMD_CE]), 0)
        self.wait_ready(timeout=30.0)
        print(f"[ERASE] Chip Erase complete in {time.time() - t0:.2f} s")

    def _program_page(self, addr: int, page_data: bytes) -> None:
        if all(b == 0xFF for b in page_data):
            return
        self.write_enable()
        hdr = bytes([CMD_PP, (addr >> 16) & 0xFF, (addr >> 8) & 0xFF, addr & 0xFF])
        self.tp.spi_op(hdr + page_data, 0)
        self.wait_ready(timeout=1.0)

    def smart_write_and_verify(self, base_addr: int, image: bytes, chip_size: int, full_erase: bool = False) -> None:
        if base_addr + len(image) > chip_size:
            raise ValueError(
                f"Image end 0x{base_addr + len(image):X} exceeds detected flash size 0x{chip_size:X} ({chip_size} B)"
            )

        self.unlock_protection()

        if full_erase:
            self.erase_chip()
            total_pages = (len(image) + self.PAGE_SIZE - 1) // self.PAGE_SIZE
            t0 = time.time()
            for p_idx in range(total_pages):
                off = p_idx * self.PAGE_SIZE
                chunk = image[off : off + self.PAGE_SIZE]
                if len(chunk) < self.PAGE_SIZE:
                    chunk = chunk + (b"\xFF" * (self.PAGE_SIZE - len(chunk)))
                self._program_page(base_addr + off, chunk)
                if (p_idx & 15) == 0 or p_idx + 1 == total_pages:
                    pct = (p_idx + 1) * 100.0 / max(total_pages, 1)
                    print(f"\r[PROG] Page {p_idx+1}/{total_pages} ({pct:5.1f}%)", end="", flush=True)
            print(f" -> programmed in {time.time() - t0:.2f} s")
        else:
            # Sector-aligned smart erase + write (preserves unaddressed sectors & skips identical sectors)
            start_sec = (base_addr // self.SECTOR_SIZE) * self.SECTOR_SIZE
            end_sec = ((base_addr + len(image) + self.SECTOR_SIZE - 1) // self.SECTOR_SIZE) * self.SECTOR_SIZE
            span = end_sec - start_sec
            print(f"[PRE-READ] Reading current flash 0x{start_sec:06X}..0x{end_sec:06X} ({span // 1024} KB) for smart diff...")
            existing = bytearray(self.read_range(start_sec, span, show_progress=True))

            target = bytearray(existing)
            rel = base_addr - start_sec
            target[rel : rel + len(image)] = image

            total_secs = span // self.SECTOR_SIZE
            erased_secs = 0
            skipped_secs = 0
            t0 = time.time()

            for s_idx in range(total_secs):
                s_off = s_idx * self.SECTOR_SIZE
                s_addr = start_sec + s_off
                old_sec = existing[s_off : s_off + self.SECTOR_SIZE]
                new_sec = target[s_off : s_off + self.SECTOR_SIZE]

                if old_sec == new_sec:
                    skipped_secs += 1
                else:
                    # Need erase only if any bit needs 0 -> 1 transition
                    needs_erase = any((~o & n) & 0xFF for o, n in zip(old_sec, new_sec))
                    if needs_erase:
                        self.write_enable()
                        self.tp.spi_op(
                            bytes([CMD_SE_4K, (s_addr >> 16) & 0xFF, (s_addr >> 8) & 0xFF, s_addr & 0xFF]),
                            0,
                        )
                        self.wait_ready(timeout=2.0)
                        erased_secs += 1
                        old_after_erase = b"\xFF" * self.SECTOR_SIZE
                    else:
                        old_after_erase = bytes(old_sec)

                    for p_off in range(0, self.SECTOR_SIZE, self.PAGE_SIZE):
                        new_page = bytes(new_sec[p_off : p_off + self.PAGE_SIZE])
                        old_page = old_after_erase[p_off : p_off + self.PAGE_SIZE]
                        if new_page != old_page:
                            self._program_page(s_addr + p_off, new_page)

                pct = (s_idx + 1) * 100.0 / max(total_secs, 1)
                print(
                    f"\r[WRITE] Sector {s_idx+1}/{total_secs} ({pct:5.1f}%) | updated={s_idx+1-skipped_secs}, unchanged={skipped_secs}",
                    end="",
                    flush=True,
                )
            print(f"\n[WRITE] Completed in {time.time() - t0:.2f} s (erased {erased_secs} sectors, skipped {skipped_secs} identical sectors)")

        # Mandatory full readback verification
        print(f"[VERIFY] Reading back {len(image)} bytes from 0x{base_addr:06X} for SHA-256 verification...")
        readback = self.read_range(base_addr, len(image), show_progress=True)
        h_exp = hashlib.sha256(image).hexdigest()
        h_got = hashlib.sha256(readback).hexdigest()
        if readback != image:
            for idx, (a, b) in enumerate(zip(image, readback)):
                if a != b:
                    raise RuntimeError(
                        f"VERIFY FAILED at 0x{base_addr + idx:06X}: expected 0x{a:02X}, read 0x{b:02X}!"
                    )
        print(f"[OK] VERIFY PASSED 100%! SHA-256 = {h_got}")


def build_cli() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="WeAct STM32U585 USB-to-SPI Programmer for NB25WD40 / 25-Series NOR Flash"
    )
    p.add_argument("-p", "--port", help="USB CDC COM port (auto-detected if omitted)")
    p.add_argument(
        "-t", "--transport",
        choices=["auto", "usb", "swd"],
        default="auto",
        help="Transport: 'usb' (STM32U585 USB-C serprog), 'swd' (PWLink Lite USB), or 'auto' (default)",
    )
    p.add_argument(
        "-f", "--freq",
        type=int,
        default=10_000_000,
        help="SPI SCK frequency in Hz (default: 10000000 = 10 MHz)",
    )
    p.add_argument(
        "--keep-pins",
        action="store_true",
        help="Keep SPI output pins driven after exit (by default pins tri-state on exit so target board can run)",
    )

    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("info", help="Probe SPI Flash JEDEC ID, capacity, SFDP, UID, and Status Registers")

    pr = sub.add_parser("read", help="Read SPI Flash to .bin file")
    pr.add_argument("output", type=Path, help="Output binary file path")
    pr.add_argument("--addr", type=lambda x: int(x, 0), default=0, help="Start address (default: 0)")
    pr.add_argument("--size", type=lambda x: int(x, 0), default=0, help="Bytes to read (default: full chip)")

    pw = sub.add_parser("write", help="Smart erase, write (.bin or .hex), and SHA-256 verify SPI Flash")
    pw.add_argument("input", type=Path, help="Input firmware file (.bin or .hex)")
    pw.add_argument("--addr", type=lambda x: int(x, 0), default=0, help="Start offset in flash (default: 0)")
    pw.add_argument("--chip-erase", action="store_true", help="Force full Chip Erase (0xC7) before writing")
    pw.add_argument("--pad-full", action="store_true", help="Pad image with 0xFF to full chip capacity")

    pv = sub.add_parser("verify", help="Verify SPI Flash contents against a .bin or .hex file")
    pv.add_argument("input", type=Path, help="Reference firmware file (.bin or .hex)")
    pv.add_argument("--addr", type=lambda x: int(x, 0), default=0, help="Start offset in flash (default: 0)")

    pe = sub.add_parser("erase", help="Full chip erase (0xC7) + unlock block protection")

    ps = sub.add_parser("selftest", help="Run on-board STM32U585 serprog + SPI1 hardware self-test")

    return p


def run_selftest(args) -> int:
    tp = open_programmer(args.port, args.transport, args.freq)
    try:
        print("=== [1/3] Testing Dynamic SPI1 Clock Divider ===")
        for req in (1_250_000, 5_000_000, 10_000_000, 20_000_000):
            act = tp.set_spi_freq(req)
            print(f"  Req {req/1e6:5.2f} MHz -> Actual {act/1e6:5.2f} MHz")
        tp.set_spi_freq(args.freq)

        if isinstance(tp, SWDMailboxTransport):
            print("=== [2/3] Testing MCU On-Target serprog Protocol Engine ===")
            # Send SYNCNOP (0x10) + Q_IFACE (0x01) + Q_PGMNAME (0x03) + Q_RDNMAXLEN (0x11)
            rsp = tp.test_serprog_engine(bytes([S_CMD_SYNCNOP, S_CMD_Q_IFACE, S_CMD_Q_PGMNAME, S_CMD_Q_RDNMAXLEN]))
            assert rsp[0:2] == bytes([S_NAK, S_ACK]), f"Bad SYNCNOP: {rsp.hex()}"
            assert rsp[2:5] == bytes([S_ACK, 0x01, 0x00]), f"Bad Q_IFACE: {rsp.hex()}"
            assert rsp[5] == S_ACK
            name = rsp[6:22].split(b"\x00", 1)[0].decode("ascii", errors="replace")
            assert rsp[22] == S_ACK
            rd_max = rsp[23] | (rsp[24] << 8) | (rsp[25] << 16)
            print(f"  SYNCNOP=OK | IFACE=1 | PGMNAME='{name}' | MAX_SPI_LEN={rd_max} bytes")
        else:
            print("=== [2/3] Native USB CDC serprog Handshake ===")
            print(f"  PGMNAME='{tp.pgm_name}' | WRNMAX={tp.max_wr_n} | RDNMAX={tp.max_rd_n}")

        print("=== [3/3] Probing Hardware SPI1 Bus (PA4=CS#, PA5=SCK, PA6=MISO, PA7=MOSI) ===")
        mgr = SPIFlashManager(tp)
        mfg, mtype, cap = mgr.read_jedec_id()
        print(f"  SPI1 RDID (0x9F) -> {mfg:02X} {mtype:02X} {cap:02X}")
        if (mfg, mtype, cap) not in ((0xFF, 0xFF, 0xFF), (0x00, 0x00, 0x00)):
            chip_name, chip_size = mgr.detect_chip(require_valid=False)
            print(f"  Detected Flash: {chip_name} ({chip_size // 1024} KB)")
        else:
            print("  Programmer responded; no valid flash ID. Flash operations not verified.")
        print("=== SELF-TEST PASSED ===")
        return 0
    finally:
        if not args.keep_pins:
            try:
                tp.set_pin_state(False)
            except Exception:
                pass
        tp.close()


def main() -> int:
    parser = build_cli()
    args = parser.parse_args()

    if args.cmd == "selftest":
        return run_selftest(args)

    tp = open_programmer(args.port, args.transport, args.freq)
    try:
        mgr = SPIFlashManager(tp)

        if args.cmd == "info":
            mfg, mtype, cap = mgr.read_jedec_id()
            print(f"JEDEC ID (0x9F) : {mfg:02X} {mtype:02X} {cap:02X}")
            name, size = mgr.detect_chip(require_valid=False)
            print(f"Chip Model      : {name}")
            print(f"Capacity        : {size} bytes ({size // 1024} KB / {(size * 8) // (1024 * 1024)} Mbit)")
            if (mfg, mtype, cap) not in ((0xFF, 0xFF, 0xFF), (0x00, 0x00, 0x00)):
                sr1 = mgr.read_sr1()
                sr2 = mgr.read_sr2()
                uid = mgr.read_uid()
                sfdp = mgr.read_sfdp_header()
                print(f"Status Regs     : SR1=0x{sr1:02X} (WIP={sr1&1}, WEL={(sr1>>1)&1}, BP={(sr1>>2)&0x1F:02X}), SR2=0x{sr2:02X}")
                print(f"Unique ID (0x4B): {uid.hex(' ').upper()}")
                print(f"SFDP Hdr  (0x5A): {sfdp.hex(' ').upper()} ({sfdp[:4].decode('ascii', errors='replace')})")
            return 0

        chip_name, chip_size = mgr.detect_chip(require_valid=True)
        print(f"[CHIP] {chip_name} ({chip_size // 1024} KB)")

        if args.cmd == "read":
            read_len = args.size if args.size > 0 else (chip_size - args.addr)
            data = mgr.read_range(args.addr, read_len, show_progress=True)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_bytes(data)
            print(f"[SAVED] Wrote {len(data)} bytes to '{args.output}' (SHA-256: {hashlib.sha256(data).hexdigest()})")
            return 0

        if args.cmd == "erase":
            mgr.erase_chip()
            return 0

        if args.cmd in ("write", "verify"):
            file_base, data = load_image_file(args.input)
            base_addr = args.addr if args.addr != 0 else file_base
            if args.cmd == "write":
                if args.pad_full and (base_addr + len(data) < chip_size):
                    data = data + (b"\xFF" * (chip_size - base_addr - len(data)))
                mgr.smart_write_and_verify(base_addr, data, chip_size, full_erase=args.chip_erase)
            else:
                print(f"[VERIFY] Reading {len(data)} bytes from 0x{base_addr:06X}...")
                got = mgr.read_range(base_addr, len(data), show_progress=True)
                if got != data:
                    for idx, (a, b) in enumerate(zip(data, got)):
                        if a != b:
                            print(f"[FAIL] Mismatch at 0x{base_addr + idx:06X}: file=0x{a:02X}, flash=0x{b:02X}")
                            return 2
                print(f"[OK] VERIFY PASSED 100%! SHA-256 = {hashlib.sha256(got).hexdigest()}")
            return 0

        return 0
    finally:
        if not args.keep_pins:
            try:
                tp.set_pin_state(False)
            except Exception:
                pass
        tp.close()


if __name__ == "__main__":
    sys.exit(main())
