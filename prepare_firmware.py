#!/usr/bin/env python3
"""Restore the pinned WeAct dependencies without publishing vendor source or build output."""

import argparse
import io
from pathlib import Path
import re
import subprocess
import zipfile

ROOT = Path(__file__).resolve().parent
FW = ROOT / 'firmware'
REV = '94746ddc3c6f12ee7172ebee0e9cbdc9470fb7a3'
UPSTREAM = 'https://github.com/WeActStudio/WeActStudio.STM32U585Cx_CoreBoard.git'
CORE = {'Core/Src/main.c', 'Core/Src/spi_drv.c', 'Core/Src/serprog.c',
        'Core/Inc/spi_drv.h', 'Core/Inc/serprog.h'}


def template(repo):
    if repo is None:
        repo = ROOT / '.vendor' / 'WeAct_U585'
        if not repo.exists():
            repo.parent.mkdir(exist_ok=True)
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        if subprocess.run(['git', '-C', str(repo), 'cat-file', '-e', REV + '^{commit}'],
                          stderr=subprocess.DEVNULL).returncode:
            subprocess.run(['git', '-C', str(repo), 'fetch', '--depth=1', '--quiet', UPSTREAM, REV], check=True)
    archive = subprocess.check_output(['git', '-C', str(repo), 'archive', '--format=zip',
                                       REV + ':Examples/01-RTC'])
    files = {}
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        for name in z.namelist():
            if name in CORE or name.endswith('/') or name.startswith('MDK-ARM/RTE/'):
                continue
            if not name.endswith(('.c', '.h', '.s', '.txt', '.uvprojx')):
                continue
            if Path(name).is_absolute() or '..' in Path(name).parts:
                raise ValueError('Unexpected template path')
            files[name] = z.read(name).replace(b'\r\n', b'\n')
    return files


def configure(files):
    def replace(name, old, new):
        raw = files[name]
        if raw.count(old.encode()) != 1:
            raise ValueError(f'Unexpected template content: {name}')
        files[name] = raw.replace(old.encode(), new.encode())

    def define(name, key, value):
        pattern = rb'(?m)^(#define[ \t]+' + key.encode() + rb'[ \t]+)[^\n]+'
        data, n = re.subn(pattern, lambda m: m[1] + value.encode(), files[name])
        if n != 1:
            raise ValueError(f'Missing or ambiguous macro: {key}')
        files[name] = data

    project = 'MDK-ARM/01-RTC.uvprojx'
    main = re.search(rb'(?m)^ +<File>\n +<FileName>main.c</FileName>\n[^\n]*\n[^\n]*\n +</File>\n',
                     files[project]).group().decode()
    replace(project, main, main + main.replace('main.c', 'spi_drv.c') + main.replace('main.c', 'serprog.c'))
    replace('Core/Src/system_stm32u5xx.c', '  RCC->CIER = 0U;',
            '  RCC->CIER = 0U;\n\n  /* Enable SRAM2 and SRAM3 clocks before C runtime scatter-loading */\n'
            '  RCC->AHB2ENR1 |= (RCC_AHB2ENR1_SRAM2EN | RCC_AHB2ENR1_SRAM3EN);')
    replace('Core/Src/usb_otg.c', 'Init.Sof_enable = DISABLE;', 'Init.Sof_enable = ENABLE;')
    define('USBX/App/ux_user.h', 'UX_SLAVE_REQUEST_DATA_MAX_LENGTH', '4096')
    for key in ('UX_DEVICE_APP_MEM_POOL_SIZE', 'USBX_DEVICE_MEMORY_STACK_SIZE'):
        define('USBX/App/app_usbx_device.h', key, '(32 * 1024)')
    timer = 'USBX/App/app_usbx_device.c'
    body = re.search(rb'ULONG _ux_utility_time_get\(VOID\)\n\{\n([^}]+)\}', files[timer]).group(1)
    replace(timer, body.decode(), '  return (ULONG)HAL_GetTick();\n')
    for key, value in [('MANUFACTURER_STRING', 'WeAct Studio'), ('PRODUCT_STRING', 'WeAct STM32U585 Serprog SPI'),
                       ('SERIAL_NUMBER', 'WEACT-U585-SPI01')]:
        define('USBX/App/ux_device_descriptors.h', 'USBD_' + key, f'"{value}"')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, help='existing local WeAct Git checkout containing the pinned revision')
    args = parser.parse_args()
    files = template(args.repo)
    configure(files)
    for name in CORE:
        if not (FW / name).is_file():
            raise FileNotFoundError(name)
    for name, data in files.items():
        path = FW / name
        if path.exists() and path.read_bytes().replace(b'\r\n', b'\n') != data:
            raise FileExistsError(f'Local change in {name}; keep it or move it aside before preparing')
    for name, data in files.items():
        path = FW / name
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    print(f'Ready: firmware/MDK-ARM/01-RTC.uvprojx ({len(files)} template files)')


if __name__ == '__main__':
    main()
