"""Locate optional tools. Importing the USB client never requires an SDK."""

import os
import shutil
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"
STEM = "weact_u585_serprog_spi"
IMAGE_HEX = DIST / f"{STEM}.hex"
IMAGE_BIN = DIST / f"{STEM}.bin"
SYMBOLS = ROOT / "firmware" / "mailbox.json"


def _locate(key: str, name: str, candidates) -> Optional[Path]:
    value = os.environ.get(key)
    if value:
        path = Path(value).expanduser()
        return path.resolve() if path.is_file() else None
    found = shutil.which(name)
    if found:
        return Path(found).resolve()
    return next((p.resolve() for p in candidates if p.is_file()), None)


def openocd() -> Optional[Path]:
    package = Path(os.environ.get("PLATFORMIO_CORE_DIR", Path.home() / ".platformio"))
    bin_dir = package / "packages" / "tool-openocd" / "bin"
    return _locate("OPENOCD_EXE", "openocd", (bin_dir / "openocd.exe", bin_dir / "openocd"))


def openocd_args() -> list[str]:
    exe = openocd()
    if not exe:
        raise FileNotFoundError("OpenOCD unavailable. Install it on PATH or set OPENOCD_EXE.")
    prefix = exe.parent.parent
    override = os.environ.get("OPENOCD_SCRIPTS")
    candidates = [Path(override).expanduser()] if override else [
        prefix / "openocd" / "scripts", prefix / "share" / "openocd" / "scripts", prefix / "scripts"
    ]
    for folder in candidates:
        if (folder / "target" / "stm32u5x.cfg").is_file():
            return [str(exe), "-s", str(folder.resolve())]
    if override:
        raise FileNotFoundError("OPENOCD_SCRIPTS must contain target/stm32u5x.cfg")
    return [str(exe)]  # Otherwise use OpenOCD's built-in search directories.


def cube_programmer() -> Optional[Path]:
    relative = Path("STMicroelectronics/STM32Cube/STM32CubeProgrammer/bin/STM32_Programmer_CLI.exe")
    candidates = (Path(os.environ[k]) / relative for k in ("ProgramFiles", "ProgramFiles(x86)") if os.environ.get(k))
    return _locate("STM32_PROGRAMMER_CLI", "STM32_Programmer_CLI", candidates)
