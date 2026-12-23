#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
One-click firmware flasher for WeAct STM32U585CIU6 USB-SPI Serprog Programmer.
Automatically flashes `dist/weact_u585_serprog_spi.hex` via:
  1) STM32 built-in USB DFU if present, OR
  2) PWLink Lite / CMSIS-DAP (SWD).
"""

import subprocess
import sys
from programmer_paths import IMAGE_HEX as HEX_PATH, cube_programmer, openocd, openocd_args


def main() -> int:
    if not HEX_PATH.exists():
        print("[ERR] Missing programmer image. Build the firmware and run python firmware_release.py first.")
        return 1

    # 1. Try STM32 USB DFU first if board is in DFU mode
    CUBE_PROG = cube_programmer()
    if CUBE_PROG:
        chk = subprocess.run([str(CUBE_PROG), "-l", "usb"], capture_output=True, text=True, errors="ignore")
        if "Device Index" in chk.stdout and "USB1" in chk.stdout:
            print("[DFU] Found STM32U585 in USB DFU mode, flashing via STM32CubeProgrammer...")
            res = subprocess.run([str(CUBE_PROG), "-c", "port=USB1", "-w", str(HEX_PATH), "-v", "-rst"])
            return res.returncode

    # 2. Flash via PWLink Lite (0x0d28:0x0204) / CMSIS-DAP (SWD)
    if openocd():
        print("[SWD] Flashing STM32U585 via PWLink Lite (0x0d28:0x0204, SWD)...")
        hex_fwd = HEX_PATH.as_posix()
        dap_filter = "" if "--any-dap" in sys.argv else "cmsis_dap_vid_pid 0x0d28 0x0204; "
        cmd = [
            *openocd_args(),
            "-c", f"adapter driver cmsis-dap; {dap_filter}transport select swd; adapter speed 2000",
            "-f", "target/stm32u5x.cfg",
            "-c", f"program {{{hex_fwd}}} verify reset exit",
        ]
        res = subprocess.run(cmd)
        return res.returncode

    print("[ERR] Neither DFU device nor OpenOCD found.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
