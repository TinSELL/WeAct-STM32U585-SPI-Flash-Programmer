# WeAct STM32U585 USB-SPI Flash 烧录器

用 WeAct STM32U585Cx CoreBoard 的 USB-C 接口读写外接 SPI NOR Flash。面向 NB25WD40（4 Mbit / 512 KiB），提供 Windows 桌面工具、本地 Web 界面和命令行。固件将 `zephyr-serprog` 的协议处理移植到 STM32 HAL + USBX，不需要安装 Zephyr SDK。

## Windows 快速开始

1. 安装 Python 3.10+，桌面版需要 Tkinter。在项目根目录运行：

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

2. 如果板子已经运行本项目的烧录器固件，直接跳到接线。否则先按下文 **安装烧录器固件** 操作。
3. 断电接线，核对方向、电平和供电后，使用数据线连接开发板本身的 USB-C 口。
4. 双击 `NB25WD40烧录器.bat`。先检测芯片，再读取并备份。选择目标镜像，核对容量、起始地址和范围后再写入。桌面版显示进度、速度、耗时、扇区状态及十六进制预览。

本地 Web 版使用 `启动可视化烧录器.bat`，只在本机回环地址提供服务，使用后关闭。不要同时运行多个控制端。图形界面的备份保存在 `backups/`，请勿将备份、日志、UID 或未经检查的截图附到公开问题中。

## 安装烧录器固件

`dist/` 中的 HEX / BIN 是 **STM32U585 自身固件，不是外接 Flash 的内容**。重刷会覆盖板上现有程序。先备份并断开其他 DFU 设备、调试器和 SPI 目标。选择一种方式：

- **USB DFU**：安装 STM32CubeProgrammer，按住 BOOT0 上电或复位进入 DFU，确认唯一目标是这块板。烧录后松开 BOOT0 并正常复位。
- **PWLink Lite**：通过 SWD 连接开发板，安装带 `target/stm32u5x.cfg` 的 OpenOCD。默认选择 `0D28:0204` 的 CMSIS-DAP。

```powershell
.\.venv\Scripts\python.exe flash_programmer_fw.py
```

脚本优先使用检测到的 DFU `USB1`，否则使用 SWD。可用环境变量 `STM32_PROGRAMMER_CLI`、`OPENOCD_EXE` 指定程序文件，`OPENOCD_SCRIPTS` 指向脚本目录；否则查找 PATH、STM32CubeProgrammer 常用安装目录或 PlatformIO 工具包。

## SPI 接线

| Flash 引脚 | 信号 | WeAct 引脚 | 说明 |
|---|---|---|---|
| 1 | CS# | PA4 | 低有效 |
| 2 | SO / IO1 | PA6 | MISO，Flash 输出 |
| 3 | WP# | 上拉至目标 VCC | PA2 可辅助拉高；不要接其他推挽输出 |
| 4 | VSS | GND | 必须共地 |
| 5 | SI / IO0 | PA7 | MOSI，Flash 输入 |
| 6 | SCLK | PA5 | SPI1，模式 0 |
| 7 | NC 或 HOLD# | 依型号而定 | NC 悬空；HOLD# 可上拉，PA3 可辅助拉高 |
| 8 | VCC | 3V3 | 仅限适用 3.3 V 的独立芯片，勿并联两路电源 |

**注意：** GPIO 为 3.3 V。若目标工作在 1.8 V，必须匹配电平。在线烧录前须确认其他主控已释放总线，避免反向供电。固件上电会配置 PA2–PA7；正常退出工具时尝试释放这些引脚，不能代替物理隔离。

## 命令行

以下命令使用已安装依赖的 Python。`-t usb` 强制原生 USB CDC（`0483:5710`）；`-t swd` 用 PWLink Lite 和 OpenOCD 驱动烧录器的共享内存邮箱。默认优先 USB，首次接线建议低速测试。`FF FF FF` 或 `00 00 00` 不是有效识别结果，请先检查接线和供电。

```powershell
python nb25wd40_tool.py --help
python nb25wd40_tool.py -t usb -f 1250000 info
python nb25wd40_tool.py -t usb read backups/original.bin
python nb25wd40_tool.py -t usb verify target.bin
```

写入前务必核对芯片规格和备份。工具面向 3 字节地址、256 B 页、4 KiB 扇区的 SPI NOR；不能只凭 JEDEC 容量推断兼容性。写入与擦除可能更改状态寄存器中的保护位。Intel HEX 的地址空洞可能按 `FF` 补齐，建议先检查转换后的范围。

```powershell
# 以下操作会更改外接 Flash；默认按扇区差量写入，再读回比对。
python nb25wd40_tool.py -t usb write target.bin
```

## 从源码构建（可选）

已附预编译固件，普通使用不需要编译工具。源代码包含移植部分；厂商模板、USBX、HAL 及 Keil 工程按固定版本在本地还原，不在仓库中重复分发。

1. 安装 Git，运行 `python prepare_firmware.py`。首次运行从 [WeAct 官方仓库](https://github.com/WeActStudio/WeActStudio.STM32U585Cx_CoreBoard) 获取固定提交。离线可使用 `python prepare_firmware.py --repo <已有的上游Git目录>`。若模板文件已被本地修改，脚本停止，不覆盖修改。
2. 用 Keil MDK-ARM、ARM Compiler 6 和 STM32U5xx DFP 打开生成的 `firmware/MDK-ARM/01-RTC.uvprojx`，执行 Rebuild。工程名沿用模板，入口已改为烧录器。
3. 运行 `python firmware_release.py`，从同次编译的 AXF 和 HEX 更新 `dist/` 与 `firmware/mailbox.json`。SWD 模式要求邮箱地址与板上固件匹配。调试镜像仅在本地使用。

## 第三方组件

本项目非官方发布。见 [第三方说明](NOTICE.md) 和 [许可范围](LICENSE)。构建和分发固件前请阅读各组件条款。
