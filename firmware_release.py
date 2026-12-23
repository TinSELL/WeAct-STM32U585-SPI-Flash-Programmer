#!/usr/bin/env python3
"""Refresh dist/*.bin, dist/*.hex, and firmware/mailbox.json from a local Keil build."""

import hashlib
import json
import struct
import sys

from programmer_paths import DIST, IMAGE_BIN, IMAGE_HEX, ROOT, SYMBOLS

BUILD = ROOT / "firmware" / "MDK-ARM" / "01-RTC"
AXF = BUILD / "01-RTC.axf"
HEX = BUILD / "01-RTC.hex"


def _elf_symbol(raw: bytes, target: bytes) -> int:
    if raw[:6] != b"\x7fELF\x01\x01":
        raise ValueError("Expected little-endian 32-bit ELF")
    # ELF32: e_shoff at 32, e_flags is a 32-bit word, e_shentsize/e_shnum at 46/48.
    shoff, shentsize, shnum = struct.unpack_from("<I10xHH", raw, 32)
    if shentsize < 40 or shoff + shentsize * shnum > len(raw):
        raise ValueError("Invalid ELF section table")
    sections = [struct.unpack_from("<10I", raw, shoff + i * shentsize) for i in range(shnum)]
    for sh in sections:
        if sh[1] == 2 and sh[9] >= 16 and sh[6] < len(sections):
            str_sh = sections[sh[6]]
            strtab = raw[str_sh[4] : str_sh[4] + str_sh[5]]
            for pos in range(sh[4], sh[4] + sh[5], sh[9]):
                name, value = struct.unpack_from("<II", raw, pos)
                end = strtab.find(b"\x00", name)
                if end > name and strtab[name:end] == target:
                    return value
    raise KeyError(f"Symbol {target.decode()} not found")


def _ihex_to_bin(text: str) -> bytes:
    mem: dict[int, int] = {}
    upper = 0
    ended = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if ended or not line.startswith(":"):
            raise ValueError("Unexpected Intel HEX record")
        rec = bytes.fromhex(line[1:])
        if len(rec) < 5 or rec[0] + 5 != len(rec) or sum(rec) & 0xFF:
            raise ValueError("Intel HEX checksum mismatch")
        rtype = rec[3]
        if rtype == 0x00:
            addr = upper + ((rec[1] << 8) | rec[2])
            if addr < 0x08000000 or addr + rec[0] > 0x08200000:
                raise ValueError("Data outside STM32U585 flash")
            for idx, val in enumerate(rec[4:-1]):
                if mem.setdefault(addr + idx, val) != val:
                    raise ValueError("Conflicting HEX data")
        elif rtype == 0x04 and rec[0] == 2:
            upper = int.from_bytes(rec[4:6], 'big') << 16
        elif rtype == 0x01 and rec[0] == 0:
            ended = True
        elif rtype != 5 or rec[0] != 4:
            raise ValueError("Unsupported HEX record")
    if not ended or not mem or min(mem) != 0x08000000:
        raise ValueError("Missing firmware start or EOF record")
    lo, hi = min(mem), max(mem)
    return bytes(mem.get(addr, 0xFF) for addr in range(lo, hi + 1))


def main() -> int:
    if not AXF.is_file() or not HEX.is_file():
        print("[ERR] Build firmware/MDK-ARM/01-RTC.uvprojx first.")
        return 1
    # Validate both inputs before changing any published file.
    image = HEX.read_bytes()
    binary = _ihex_to_bin(image.decode("ascii"))
    mailbox = _elf_symbol(AXF.read_bytes(), b"g_swd_mb")
    if mailbox % 4 or not 0x20000000 <= mailbox <= 0x200C0000 - 40:
        raise ValueError("Invalid mailbox address")
    DIST.mkdir(parents=True, exist_ok=True)
    IMAGE_HEX.write_bytes(image)
    IMAGE_BIN.write_bytes(binary)
    SYMBOLS.write_text(
        json.dumps(
            {
                "g_swd_mb": f"0x{mailbox:08X}",
                "bin_size": len(binary),
                "bin_sha256": hashlib.sha256(binary).hexdigest(),
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"[OK] {IMAGE_BIN.name} ({len(binary)} B), {IMAGE_HEX.name}, g_swd_mb=0x{mailbox:08X}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
