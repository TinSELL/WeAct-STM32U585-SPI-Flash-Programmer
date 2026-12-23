#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WeAct STM32U585CIU6 -> NB25WD40 原生 Windows 桌面烧录软件
特性：
  - 原生 Windows 10/11 深色标题栏 + HiDPI 高分屏清晰渲染 + 无黑框弹窗
  - 双 USB 通道自动识别与热插拔监控（585 原生 USB-C serprog / PWLink Lite USB-SWD）
  - 128 格实时可视化扇区状态图（支持鼠标悬停查看每格精确地址与状态）
  - 实时百分比进度条、速率 (KB/s)、动态计时器、芯片 JEDEC ID / UID / SR 面板
  - 支持 .bin 与 Intel .hex 固件，自动解除写保护 + 扇区智能差量擦写 + 100% SHA-256 校验
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import queue
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Dict, Optional

import serial.tools.list_ports

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import nb25wd40_tool as core

if sys.platform == "win32":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

BACKUP_DIR = HERE / "backups"
BACKUP_DIR.mkdir(parents=True, exist_ok=True)

# Modern dark slate palette
BG_MAIN   = "#0f172a"
BG_CARD   = "#1e293b"
BG_DARK   = "#0b1120"
BG_BTN    = "#273549"
BORDER    = "#334155"
FG_TEXT   = "#f1f5f9"
FG_MUTED  = "#94a3b8"
ACCENT    = "#38bdf8"
ACCENT_DK = "#0284c7"
GREEN     = "#22c55e"
GREEN_DK  = "#166534"
ORANGE    = "#f59e0b"
RED       = "#ef4444"
PURPLE    = "#a855f7"

FONT_UI   = ("Microsoft YaHei UI", 9)
FONT_BOLD = ("Microsoft YaHei UI", 9, "bold")
FONT_H1   = ("Microsoft YaHei UI", 12, "bold")
FONT_H2   = ("Microsoft YaHei UI", 9, "bold")
FONT_MONO = ("Consolas", 9)

STATUS_NAMES = {
    "#1e293b": "空闲",
    ACCENT:    "读取中/已读",
    ORANGE:    "擦除中",
    PURPLE:    "写入中",
    GREEN_DK:  "内容相同(已跳过)",
    GREEN:     "SHA-256 校验通过",
    RED:       "校验出错",
}


def hex_preview(data: bytes, base_addr: int = 0, max_rows: int = 32) -> str:
    lines = []
    limit = min(len(data), max_rows * 16)
    for off in range(0, limit, 16):
        chunk = data[off : off + 16]
        hex_part = " ".join(f"{b:02X}" for b in chunk).ljust(47)
        asc_part = "".join(chr(b) if 32 <= b <= 126 else "." for b in chunk)
        lines.append(f"{base_addr + off:06X}  {hex_part}  |{asc_part}|")
    if len(data) > limit:
        lines.append(f"... (共 {len(data):,} 字节，预览前 {limit} 字节)")
    return "\n".join(lines)


class NB25WD40App(tk.Tk):
    def __init__(self, auto_probe: bool = True) -> None:
        super().__init__()
        self.title("WeAct STM32U585 · NB25WD40 USB-SPI 烧录器")
        self.configure(bg=BG_MAIN)

        # Dynamic centered window geometry fitting any 1080p/2K/4K screen
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        win_w = min(1280, max(1060, sw - 120))
        win_h = min(890, max(720, sh - 100))
        pos_x = max(0, (sw - win_w) // 2)
        pos_y = max(0, (sh - win_h) // 2 - 15)
        self.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")
        self.minsize(1020, 700)

        self.ui_q: queue.Queue = queue.Queue()
        self.busy = False
        self.t_start = 0.0
        self.cur_pct = 0.0
        self.cur_kbps = 0.0

        self.loaded_path: Optional[Path] = None
        self.loaded_bytes: bytes = b""
        self.loaded_base: int = 0
        self.last_dump_bytes: bytes = b""
        self.last_dump_name: str = "nb25wd40_backup.bin"

        self.sector_count = 128
        self.chip_total_bytes = 512 * 1024
        self.sector_rects: list[int] = []
        self.sector_colors: list[str] = ["#1e293b"] * self.sector_count

        self._setup_styles()
        self._build_ui()
        self._apply_win_dark_titlebar()
        self.refresh_ports()

        self.after(60, self._drain_queue)
        self.after(3000, self._port_watch_tick)
        if auto_probe:
            self.after(400, self.on_probe)

    def _apply_win_dark_titlebar(self) -> None:
        if sys.platform != "win32":
            return
        try:
            self.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.winfo_id())
            val = ctypes.c_int(1)
            # DWMWA_USE_IMMERSIVE_DARK_MODE = 20 (Win11 / Win10 20H1+)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(val), ctypes.sizeof(val))
        except Exception:
            pass

    def _setup_styles(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(
            "Dark.TCombobox",
            fieldbackground=BG_DARK,
            background=BG_BTN,
            foreground=FG_TEXT,
            arrowcolor=ACCENT,
            bordercolor=BORDER,
        )
        style.map(
            "Dark.TCombobox",
            fieldbackground=[("readonly", BG_DARK)],
            foreground=[("readonly", FG_TEXT)],
        )
        style.configure(
            "Accent.Horizontal.TProgressbar",
            troughcolor=BG_DARK,
            background=ACCENT,
            bordercolor=BORDER,
            lightcolor=ACCENT,
            darkcolor=ACCENT_DK,
            thickness=16,
        )

    def _make_card(self, parent: tk.Widget, title: str, right_widget_cb=None):
        outer = tk.Frame(parent, bg=BG_CARD, highlightbackground=BORDER, highlightthickness=1)
        hdr = tk.Frame(outer, bg=BG_CARD)
        hdr.pack(fill="x", padx=12, pady=(8, 5))
        tk.Label(hdr, text=title, bg=BG_CARD, fg=FG_TEXT, font=FONT_H2).pack(side="left")
        if right_widget_cb:
            right_widget_cb(hdr)
        body = tk.Frame(outer, bg=BG_CARD)
        body.pack(fill="both", expand=True, padx=12, pady=(0, 9))
        return outer, body

    def _make_btn(self, parent: tk.Widget, text: str, cmd, bg: str = BG_BTN, fg: str = FG_TEXT, pady: int = 5) -> tk.Button:
        return tk.Button(
            parent,
            text=text,
            command=cmd,
            bg=bg,
            fg=fg,
            activebackground=ACCENT_DK,
            activeforeground="#ffffff",
            disabledforeground="#64748b",
            relief="flat",
            bd=0,
            padx=11,
            pady=pady,
            font=FONT_BOLD,
            cursor="hand2",
        )

    def _build_ui(self) -> None:
        # Top Header
        top = tk.Frame(self, bg=BG_CARD, highlightbackground=BORDER, highlightthickness=1)
        top.pack(fill="x", padx=12, pady=(10, 8))

        left_h = tk.Frame(top, bg=BG_CARD)
        left_h.pack(side="left", padx=14, pady=8)
        tk.Label(
            left_h,
            text="⚡ WeAct STM32U585CIU6  →  NB25WD40 USB-SPI 烧录器",
            bg=BG_CARD,
            fg=FG_TEXT,
            font=FONT_H1,
        ).pack(anchor="w")
        tk.Label(
            left_h,
            text="双 USB 通道自动识别 (585 原生 USB-C serprog / PWLink Lite SWD) · 扇区智能差量擦写 · 100% SHA-256 校验",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w", pady=(2, 0))

        right_h = tk.Frame(top, bg=BG_CARD)
        right_h.pack(side="right", padx=14)
        self.lbl_conn = tk.Label(
            right_h,
            text="● 检测连接中...",
            bg="#172554",
            fg=ACCENT,
            font=FONT_BOLD,
            padx=12,
            pady=5,
        )
        self.lbl_conn.pack(side="right")

        # Main 2-column layout
        main = tk.Frame(self, bg=BG_MAIN)
        main.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        main.columnconfigure(0, weight=62)
        main.columnconfigure(1, weight=38)
        main.rowconfigure(0, weight=1)

        col_l = tk.Frame(main, bg=BG_MAIN)
        col_l.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        col_r = tk.Frame(main, bg=BG_MAIN)
        col_r.grid(row=0, column=1, sticky="nsew")

        # --- LEFT 1: Connection & Chip Info ---
        def _c1_right(h):
            self._make_btn(h, "📁 备份目录", self.open_backup_dir, pady=3).pack(side="right", padx=(6, 0))
            self._make_btn(h, "🔄 刷新端口", self.refresh_ports, pady=3).pack(side="right")

        c1, b1 = self._make_card(col_l, "1. 连接设置与芯片识别", _c1_right)
        c1.pack(fill="x", pady=(0, 8))

        r_cfg = tk.Frame(b1, bg=BG_CARD)
        r_cfg.pack(fill="x", pady=(0, 8))

        tk.Label(r_cfg, text="通道:", bg=BG_CARD, fg=FG_MUTED, font=FONT_UI).pack(side="left")
        self.var_tp = tk.StringVar()
        self.cb_tp = ttk.Combobox(
            r_cfg,
            textvariable=self.var_tp,
            values=["auto (自动优先585 USB-C)", "usb (仅585原生USB-C)", "swd (仅PWLink Lite)"],
            state="readonly",
            width=24,
            style="Dark.TCombobox",
        )
        self.cb_tp.current(0)
        self.cb_tp.pack(side="left", padx=(4, 10))

        tk.Label(r_cfg, text="串口:", bg=BG_CARD, fg=FG_MUTED, font=FONT_UI).pack(side="left")
        self.var_port = tk.StringVar(value="自动识别")
        self.cb_port = ttk.Combobox(r_cfg, textvariable=self.var_port, state="readonly", width=18, style="Dark.TCombobox")
        self.cb_port.pack(side="left", padx=(4, 10))

        tk.Label(r_cfg, text="SPI频率:", bg=BG_CARD, fg=FG_MUTED, font=FONT_UI).pack(side="left")
        self.var_freq = tk.StringVar()
        self.cb_freq = ttk.Combobox(
            r_cfg,
            textvariable=self.var_freq,
            values=["20 MHz (短线极速)", "10 MHz (推荐)", "5 MHz (杜邦线)", "2.5 MHz (长飞线)", "1.25 MHz (抗干扰)"],
            state="readonly",
            width=15,
            style="Dark.TCombobox",
        )
        self.cb_freq.current(1)
        self.cb_freq.pack(side="left", padx=(4, 0))

        r_btns = tk.Frame(b1, bg=BG_CARD)
        r_btns.pack(fill="x", pady=(0, 9))
        self.btn_probe = self._make_btn(r_btns, "🔍 检测 NB25WD40", self.on_probe, bg=ACCENT_DK, fg="#fff")
        self.btn_probe.pack(side="left", padx=(0, 6))
        self.btn_self = self._make_btn(r_btns, "🩺 硬件自检", self.on_selftest)
        self.btn_self.pack(side="left", padx=(0, 6))
        self.btn_read = self._make_btn(r_btns, "📥 读取备份", self.on_read)
        self.btn_read.pack(side="left", padx=(0, 6))
        self.btn_save = self._make_btn(r_btns, "💾 另存备份", self.on_save_dump)
        self.btn_save.config(state="disabled")
        self.btn_save.pack(side="left", padx=(0, 6))
        self.btn_erase = self._make_btn(r_btns, "🧹 全片擦除", self.on_erase, bg="#7f1d1d", fg="#fecaca")
        self.btn_erase.pack(side="right")

        info_box = tk.Frame(b1, bg=BG_DARK, highlightbackground="#1e293b", highlightthickness=1)
        info_box.pack(fill="x")
        for col in range(3):
            info_box.columnconfigure(col, weight=1)
        self.kv_labels: Dict[str, tk.Label] = {}
        fields = [
            ("tp", "当前活动通道", 0, 0),
            ("jedec", "JEDEC ID (0x9F)", 0, 1),
            ("model", "芯片型号", 0, 2),
            ("cap", "芯片容量", 1, 0),
            ("sr", "状态寄存器 SR1 / SR2", 1, 1),
            ("uid", "64-bit Unique ID (0x4B)", 1, 2),
        ]
        for key, title, rr, cc in fields:
            cell = tk.Frame(info_box, bg=BG_DARK)
            cell.grid(row=rr, column=cc, sticky="nsew", padx=8, pady=4)
            tk.Label(cell, text=title, bg=BG_DARK, fg=FG_MUTED, font=("Microsoft YaHei UI", 8)).pack(anchor="w")
            lbl = tk.Label(cell, text="--", bg=BG_DARK, fg=FG_TEXT, font=FONT_MONO)
            lbl.pack(anchor="w")
            self.kv_labels[key] = lbl

        # --- LEFT 2: Firmware Write + Progress + 128-Sector Map ---
        c2, b2 = self._make_card(col_l, "2. 固件烧写、实时进度与 128 扇区状态图 (512 KB)")
        c2.pack(fill="x", pady=(0, 8))

        r_file = tk.Frame(b2, bg=BG_CARD)
        r_file.pack(fill="x", pady=(0, 8))
        self.btn_pick = self._make_btn(r_file, "📂 选择 .bin / .hex 固件", self.on_pick_file, bg="#334155")
        self.btn_pick.pack(side="left", padx=(0, 8))
        self.lbl_file = tk.Label(r_file, text="尚未选择固件文件", bg=BG_CARD, fg=FG_MUTED, font=FONT_UI, anchor="w")
        self.lbl_file.pack(side="left", fill="x", expand=True)

        r_opt = tk.Frame(b2, bg=BG_CARD)
        r_opt.pack(fill="x", pady=(0, 8))
        tk.Label(r_opt, text="起始地址:", bg=BG_CARD, fg=FG_MUTED, font=FONT_UI).pack(side="left")
        self.var_addr = tk.StringVar(value="0x000000")
        tk.Entry(
            r_opt,
            textvariable=self.var_addr,
            width=10,
            bg=BG_DARK,
            fg=FG_TEXT,
            insertbackground=ACCENT,
            relief="flat",
            font=FONT_MONO,
        ).pack(side="left", padx=(4, 12))

        self.var_chip_erase = tk.BooleanVar(value=False)
        tk.Checkbutton(
            r_opt,
            text="强制全片擦除 (默认智能跳过相同扇区)",
            variable=self.var_chip_erase,
            bg=BG_CARD,
            fg=FG_TEXT,
            selectcolor=BG_DARK,
            activebackground=BG_CARD,
            activeforeground=FG_TEXT,
            font=FONT_UI,
        ).pack(side="left")

        self.btn_verify = self._make_btn(r_opt, "✅ 仅校验", lambda: self.on_write(True))
        self.btn_verify.config(state="disabled")
        self.btn_verify.pack(side="right", padx=(6, 0))
        self.btn_write = self._make_btn(r_opt, "🚀 一键烧写并校验", lambda: self.on_write(False), bg="#15803d", fg="#fff")
        self.btn_write.config(state="disabled")
        self.btn_write.pack(side="right")

        p_top = tk.Frame(b2, bg=BG_CARD)
        p_top.pack(fill="x", pady=(2, 4))
        self.lbl_phase = tk.Label(p_top, text="就绪", bg=BG_CARD, fg=ACCENT, font=FONT_BOLD)
        self.lbl_phase.pack(side="left")
        self.lbl_stat = tk.Label(p_top, text="0.0%  |  0.0 KB/s  |  0.0s", bg=BG_CARD, fg=FG_TEXT, font=FONT_MONO)
        self.lbl_stat.pack(side="right")

        self.pbar = ttk.Progressbar(b2, style="Accent.Horizontal.TProgressbar", mode="determinate", maximum=100.0)
        self.pbar.pack(fill="x", pady=(0, 8))

        leg = tk.Frame(b2, bg=BG_CARD)
        leg.pack(fill="x", pady=(0, 4))
        for col_hex, txt in [
            ("#334155", "空闲"),
            (ACCENT, "读取"),
            (ORANGE, "擦除"),
            (PURPLE, "写入"),
            (GREEN_DK, "跳过相同"),
            (GREEN, "校验通过"),
        ]:
            tk.Label(leg, text="■", bg=BG_CARD, fg=col_hex, font=("Consolas", 9)).pack(side="left", padx=(0, 1))
            tk.Label(leg, text=txt, bg=BG_CARD, fg=FG_MUTED, font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(0, 8))
        self.lbl_hover = tk.Label(leg, text="悬停扇区查看地址", bg=BG_CARD, fg=ACCENT, font=("Consolas", 8))
        self.lbl_hover.pack(side="right")

        self.sec_canvas = tk.Canvas(b2, bg=BG_DARK, height=66, highlightthickness=1, highlightbackground="#1e293b")
        self.sec_canvas.pack(fill="x")
        self.sec_canvas.bind("<Configure>", lambda _e: self._draw_sector_grid())
        self.sec_canvas.bind("<Motion>", self._on_sector_hover)
        self.sec_canvas.bind("<Leave>", lambda _e: self.lbl_hover.config(text="悬停扇区查看地址"))

        # --- LEFT 3: Console Log ---
        c3, b3 = self._make_card(
            col_l,
            "3. 实时运行日志",
            lambda h: self._make_btn(h, "清空日志", self.clear_log, pady=3).pack(side="right"),
        )
        c3.pack(fill="both", expand=True)
        self.txt_log = tk.Text(
            b3,
            bg=BG_DARK,
            fg="#cbd5e1",
            font=FONT_MONO,
            relief="flat",
            height=8,
            wrap="word",
            state="disabled",
        )
        sb_log = ttk.Scrollbar(b3, command=self.txt_log.yview)
        self.txt_log.configure(yscrollcommand=sb_log.set)
        self.txt_log.pack(side="left", fill="both", expand=True)
        sb_log.pack(side="right", fill="y")

        # --- RIGHT 1: Visual Pinout Diagram ---
        cr1, br1 = self._make_card(col_r, "WeAct STM32U585 ↔ NB25WD40 接线防呆图 (3.3V)")
        cr1.pack(fill="x", pady=(0, 8))

        pin_cv = tk.Canvas(br1, bg=BG_DARK, height=205, highlightthickness=0)
        pin_cv.pack(fill="x")
        self._draw_pinout(pin_cv)

        tip = tk.Label(
            br1,
            text=(
                "⚠ 以 Flash 的引脚方向为准：\n"
                "• Pin 2 是 SO，输出到 PA6 (MISO)。\n"
                "• Pin 5 是 SI，接收 PA7 (MOSI) 的数据。\n"
                "• 共地、确认 3.3V 电平并隔离其他主控；不要并联两路电源。"
            ),
            bg="#2d2008",
            fg="#fde68a",
            font=("Microsoft YaHei UI", 8),
            justify="left",
            anchor="w",
            padx=8,
            pady=6,
        )
        tip.pack(fill="x", pady=(6, 0))

        # --- RIGHT 2: Hex Preview ---
        cr2, br2 = self._make_card(col_r, "Hex 数据预览 (前 512 字节)")
        cr2.pack(fill="both", expand=True)
        self.lbl_sha = tk.Label(br2, text="SHA-256: --", bg=BG_CARD, fg=ACCENT, font=("Consolas", 8), anchor="w")
        self.lbl_sha.pack(fill="x", pady=(0, 4))
        self.txt_hex = tk.Text(
            br2,
            bg=BG_DARK,
            fg="#93c5fd",
            font=("Consolas", 8),
            relief="flat",
            wrap="none",
            state="disabled",
        )
        sb_hex = ttk.Scrollbar(br2, command=self.txt_hex.yview)
        self.txt_hex.configure(yscrollcommand=sb_hex.set)
        self.txt_hex.pack(side="left", fill="both", expand=True)
        sb_hex.pack(side="right", fill="y")

    def _draw_pinout(self, cv: tk.Canvas) -> None:
        cv.create_rectangle(10, 12, 130, 192, fill="#172554", outline="#3b82f6", width=1.5)
        cv.create_text(70, 30, text="WeAct STM32U585", fill="#93c5fd", font=("Microsoft YaHei UI", 9, "bold"))
        cv.create_text(70, 45, text="(3.3V CMOS)", fill="#64748b", font=("Consolas", 8))

        cv.create_rectangle(235, 22, 388, 180, fill="#1e293b", outline="#94a3b8", width=1.5)
        cv.create_oval(245, 30, 253, 38, fill=ACCENT, outline="")
        cv.create_text(311, 92, text="NB25WD40", fill=FG_TEXT, font=("Consolas", 11, "bold"))
        cv.create_text(311, 110, text="4Mbit (512KB)", fill=FG_MUTED, font=("Consolas", 8))
        cv.create_text(311, 125, text="1.65V~3.6V", fill="#64748b", font=("Consolas", 8))

        left_pins = [
            (68, "PA4", "1  CS#", ORANGE, False),
            (98, "PA6 (MISO)", "2  SO/IO1", GREEN, False),
            (128, "PA2 / 3V3", "3  WP#", PURPLE, True),
            (158, "GND", "4  VSS", "#94a3b8", False),
        ]
        for y, mcu_p, fl_p, color, dashed in left_pins:
            cv.create_line(130, y, 235, y, fill=color, width=2, dash=(4, 3) if dashed else None)
            cv.create_text(122, y, text=mcu_p, fill=color, font=("Consolas", 8, "bold"), anchor="e")
            cv.create_text(243, y, text=fl_p, fill=color, font=("Consolas", 8, "bold"), anchor="w")

        right_pins = [
            (68, "VCC  8", "←3V3", "#fca5a5"),
            (98, "NC/HOLD 7", "←PA3", "#94a3b8"),
            (128, "SCLK  6", "←PA5", ACCENT),
            (158, "SI/IO0 5", "←PA7", "#fb923c"),
        ]
        for y, fl_p, mcu_p, color in right_pins:
            cv.create_text(380, y, text=fl_p, fill=color, font=("Consolas", 8, "bold"), anchor="e")
            cv.create_text(393, y, text=mcu_p, fill=color, font=("Consolas", 8, "bold"), anchor="w")

        cv.create_text(70, 180, text="PA5→SCK · PA7→SI", fill=ACCENT, font=("Consolas", 8, "bold"))

    def _draw_sector_grid(self) -> None:
        self.sec_canvas.delete("all")
        self.sector_rects.clear()
        w = max(self.sec_canvas.winfo_width(), 440)
        h = max(self.sec_canvas.winfo_height(), 64)
        cols, rows = 32, 4
        pad = 4
        cw = (w - pad * 2) / cols
        ch = (h - pad * 2) / rows
        for idx in range(self.sector_count):
            r = idx // cols
            c = idx % cols
            x0 = pad + c * cw + 1
            y0 = pad + r * ch + 1
            x1 = pad + (c + 1) * cw - 1
            y1 = pad + (r + 1) * ch - 1
            fill = self.sector_colors[idx] if idx < len(self.sector_colors) else "#1e293b"
            rid = self.sec_canvas.create_rectangle(x0, y0, x1, y1, fill=fill, outline="#0f172a")
            self.sector_rects.append(rid)

    def _on_sector_hover(self, event) -> None:
        w = max(self.sec_canvas.winfo_width(), 440)
        h = max(self.sec_canvas.winfo_height(), 64)
        pad = 4
        cols, rows = 32, 4
        cw = (w - pad * 2) / cols
        ch = (h - pad * 2) / rows
        c = int((event.x - pad) / cw)
        r = int((event.y - pad) / ch)
        if 0 <= c < cols and 0 <= r < rows:
            idx = r * cols + c
            step = max(self.chip_total_bytes // self.sector_count, 4096)
            a0 = idx * step
            a1 = a0 + step - 1
            st = STATUS_NAMES.get(self.sector_colors[idx], "处理中")
            self.lbl_hover.config(text=f"格 #{idx:03d} | 0x{a0:06X}-0x{a1:06X} | {st}")

    def _addr_to_cell(self, addr: int) -> int:
        step = max(self.chip_total_bytes // self.sector_count, 1)
        return max(0, min(self.sector_count - 1, addr // step))

    def _set_sector_color(self, idx: int, color: str) -> None:
        if 0 <= idx < self.sector_count:
            self.sector_colors[idx] = color
            if idx < len(self.sector_rects):
                self.sec_canvas.itemconfig(self.sector_rects[idx], fill=color)

    def _reset_sectors(self, color: str = "#1e293b") -> None:
        self.sector_colors = [color] * self.sector_count
        for rid in self.sector_rects:
            self.sec_canvas.itemconfig(rid, fill=color)

    def open_backup_dir(self) -> None:
        if sys.platform == "win32":
            os.startfile(str(BACKUP_DIR))

    def log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        self.txt_log.config(state="normal")
        self.txt_log.insert("end", f"[{ts}] {msg}\n")
        self.txt_log.see("end")
        self.txt_log.config(state="disabled")

    def clear_log(self) -> None:
        self.txt_log.config(state="normal")
        self.txt_log.delete("1.0", "end")
        self.txt_log.config(state="disabled")

    def set_hex_view(self, text: str, sha: str = "") -> None:
        self.txt_hex.config(state="normal")
        self.txt_hex.delete("1.0", "end")
        self.txt_hex.insert("1.0", text)
        self.txt_hex.config(state="disabled")
        self.lbl_sha.config(text=f"SHA-256: {sha}" if sha else "SHA-256: --")

    def _get_cfg(self) -> Dict[str, Any]:
        tp_raw = self.var_tp.get()
        tp_mode = "usb" if tp_raw.startswith("usb") else ("swd" if tp_raw.startswith("swd") else "auto")
        port_raw = self.var_port.get()
        port = None if (not port_raw or port_raw.startswith("自动")) else port_raw.split()[0]
        freq_map = {
            "20": 20_000_000,
            "10": 10_000_000,
            "5": 5_000_000,
            "2.5": 2_500_000,
            "1.25": 1_250_000,
        }
        f_key = self.var_freq.get().split()[0]
        freq = freq_map.get(f_key, 10_000_000)
        try:
            addr = int(self.var_addr.get().strip() or "0", 0)
        except ValueError:
            addr = 0
        return {
            "transport": tp_mode,
            "port": port,
            "freq": freq,
            "addr": addr,
            "chip_erase": self.var_chip_erase.get(),
        }

    def _port_watch_tick(self) -> None:
        if not self.busy:
            self.refresh_ports()
        self.after(3000, self._port_watch_tick)

    def refresh_ports(self) -> None:
        items = ["自动识别"]
        native_port = None
        for p in serial.tools.list_ports.comports():
            is_sp = (p.vid == 0x0483 and p.pid == 0x5710) or ("Serprog" in (p.description or ""))
            if is_sp:
                native_port = p.device
            tag = " ★585-Serprog" if is_sp else ""
            items.append(f"{p.device}{tag}")
        self.cb_port["values"] = items
        if self.var_port.get() not in items:
            self.cb_port.current(0)

        if native_port:
            self.lbl_conn.config(text=f"● 已识别 585 原生 USB-C ({native_port})", bg="#14532d", fg="#4ade80")
        elif core.openocd():
            self.lbl_conn.config(text="● 已安装 OpenOCD · 可尝试 SWD", bg="#172554", fg=ACCENT)
        else:
            self.lbl_conn.config(text="● 等待连接 STM32U585", bg="#451a03", fg="#fbbf24")

    def _set_busy(self, busy: bool, phase: str = "") -> None:
        self.busy = busy
        st = "disabled" if busy else "normal"
        for b in (self.btn_probe, self.btn_self, self.btn_read, self.btn_erase, self.btn_pick):
            b.config(state=st)
        self.btn_save.config(state="normal" if (not busy and len(self.last_dump_bytes) > 0) else "disabled")
        has_file = len(self.loaded_bytes) > 0
        self.btn_write.config(state="normal" if (not busy and has_file) else "disabled")
        self.btn_verify.config(state="normal" if (not busy and has_file) else "disabled")
        if phase:
            self.lbl_phase.config(text=phase, fg=ACCENT)

    def _update_chip_ui(self, info: Dict[str, Any]) -> None:
        self.kv_labels["tp"].config(text=info.get("transport_type", "--"))
        self.kv_labels["jedec"].config(text=info.get("jedec_id", "--"))
        conn = info.get("connected", False)
        self.kv_labels["model"].config(
            text=info["chip_name"] if conn else f"未连接 ({info.get('jedec_id', '--')})",
            fg=GREEN if conn else ORANGE,
        )
        if conn and info.get("chip_size"):
            self.chip_total_bytes = int(info["chip_size"])
        self.kv_labels["cap"].config(
            text=f"{info['chip_size_kb']} KB ({info['chip_size']:,} B)" if conn else "默认 512 KB (4Mbit)"
        )
        if info.get("sr1"):
            lock_txt = " [含写保护]" if info.get("bp_locked") else " [未锁]"
            self.kv_labels["sr"].config(text=f"{info['sr1']} / {info['sr2']}{lock_txt}")
        else:
            self.kv_labels["sr"].config(text="--")
        self.kv_labels["uid"].config(text=info.get("uid") or "--")

    def _drain_queue(self) -> None:
        try:
            while True:
                ev = self.ui_q.get_nowait()
                kind = ev[0]
                if kind == "log":
                    self.log(ev[1])
                elif kind == "prog":
                    phase, pct, kbps = ev[1], ev[2], ev[3]
                    self.cur_pct = pct
                    self.cur_kbps = kbps
                    el = max(time.time() - self.t_start, 0.0)
                    self.lbl_phase.config(text=phase, fg=ACCENT)
                    self.pbar["value"] = pct
                    self.lbl_stat.config(text=f"{pct:5.1f}%  |  {kbps:6.1f} KB/s  |  {el:4.1f}s")
                elif kind == "sector":
                    self._set_sector_color(ev[1], ev[2])
                elif kind == "reset_sectors":
                    self._reset_sectors(ev[1])
                elif kind == "chip":
                    self._update_chip_ui(ev[1])
                elif kind == "hex":
                    self.set_hex_view(ev[1], ev[2])
                elif kind == "done":
                    msg = ev[1]
                    el = max(time.time() - self.t_start, 0.0)
                    self.pbar["value"] = 100.0
                    self.lbl_phase.config(text="✔ " + msg, fg=GREEN)
                    self.lbl_stat.config(text=f"100.0%  |  完成  |  耗时 {el:.2f}s")
                    self.log("✔ " + msg)
                    self._set_busy(False)
                elif kind == "err":
                    err = ev[1]
                    self.lbl_phase.config(text="✖ 出错: " + err[:60], fg=RED)
                    self.log("✖ 错误: " + err)
                    self._set_busy(False)
                    messagebox.showerror("操作失败", err)
        except queue.Empty:
            pass

        # Live elapsed clock while running long operations (e.g. Chip Erase)
        if self.busy and self.t_start > 0:
            el = max(time.time() - self.t_start, 0.0)
            self.lbl_stat.config(text=f"{self.cur_pct:5.1f}%  |  {self.cur_kbps:6.1f} KB/s  |  {el:4.1f}s")

        self.after(60, self._drain_queue)

    def _run_bg(self, phase: str, target, *args) -> None:
        if self.busy:
            return
        self.t_start = time.time()
        self.cur_pct = 0.0
        self.cur_kbps = 0.0
        self.pbar["value"] = 0.0
        self._set_busy(True, phase)
        threading.Thread(target=target, args=args, daemon=True).start()

    def _probe_dict(self, tp) -> Dict[str, Any]:
        mgr = core.SPIFlashManager(tp)
        mfg, mtype, cap = mgr.read_jedec_id()
        connected = (mfg, mtype, cap) not in ((0xFF, 0xFF, 0xFF), (0x00, 0x00, 0x00))
        name, size = mgr.detect_chip(require_valid=False)
        info = {
            "connected": connected,
            "transport_type": "585 原生 USB-C (serprog)" if isinstance(tp, core.SerprogUSBTransport) else "PWLink Lite (USB-SWD)",
            "jedec_id": f"{mfg:02X} {mtype:02X} {cap:02X}",
            "chip_name": name,
            "chip_size": size,
            "chip_size_kb": size // 1024,
            "sr1": None,
            "sr2": None,
            "bp_locked": False,
            "uid": "",
        }
        if connected:
            sr1 = mgr.read_sr1()
            sr2 = mgr.read_sr2()
            uid = mgr.read_uid()
            info.update({
                "sr1": f"0x{sr1:02X}",
                "sr2": f"0x{sr2:02X}",
                "bp_locked": (sr1 & 0xFC) != 0,
                "uid": uid.hex(" ").upper(),
            })
        return info

    # --- Actions ---
    def on_pick_file(self) -> None:
        fp = filedialog.askopenfilename(
            title="选择要烧写到 NB25WD40 的固件文件 (.bin / .hex)",
            filetypes=[("固件镜像 (*.bin;*.hex;*.rom)", "*.bin;*.hex;*.ihx;*.rom"), ("所有文件", "*.*")],
        )
        if not fp:
            return
        try:
            path = Path(fp)
            base, data = core.load_image_file(path)
            self.loaded_path = path
            self.loaded_base = base
            self.loaded_bytes = data
            sha = hashlib.sha256(data).hexdigest()
            self.lbl_file.config(text=f"{path.name}  ({len(data):,} 字节)", fg=FG_TEXT)
            self.var_addr.set(f"0x{base:06X}")
            self.set_hex_view(hex_preview(data, base, 32), sha)
            self.btn_write.config(state="normal")
            self.btn_verify.config(state="normal")
            self.log(f"📂 已载入 '{path.name}' ({len(data):,} B, 起始 0x{base:06X}, SHA256={sha[:16]}...)")
        except Exception as exc:
            messagebox.showerror("文件解析失败", str(exc))

    def on_save_dump(self) -> None:
        if not self.last_dump_bytes:
            return
        fp = filedialog.asksaveasfilename(
            title="保存读取的 Flash 备份文件",
            initialfile=self.last_dump_name,
            defaultextension=".bin",
            filetypes=[("Binary 文件 (*.bin)", "*.bin"), ("所有文件", "*.*")],
        )
        if fp:
            Path(fp).write_bytes(self.last_dump_bytes)
            self.log(f"💾 已另存为: {Path(fp).name}")

    def on_probe(self) -> None:
        cfg = self._get_cfg()
        self._run_bg("正在连接 STM32U585 并探测 NB25WD40...", self._w_probe, cfg)

    def _w_probe(self, cfg: Dict[str, Any]) -> None:
        tp = None
        try:
            tp = core.open_programmer(cfg["port"], cfg["transport"], cfg["freq"])
            info = self._probe_dict(tp)
            self.ui_q.put(("chip", info))
            if info["connected"]:
                self.ui_q.put(("done", f"识别到 {info['chip_name']} ({info['chip_size_kb']} KB), JEDEC={info['jedec_id']}"))
            else:
                self.ui_q.put(("done", f"STM32U585 在线 ({info['transport_type']})，未检测到 Flash (JEDEC={info['jedec_id']})"))
        except Exception as exc:
            self.ui_q.put(("err", str(exc)))
        finally:
            if tp:
                try:
                    tp.set_pin_state(False)
                except Exception:
                    pass
                tp.close()

    def on_selftest(self) -> None:
        cfg = self._get_cfg()
        self._run_bg("正在执行 STM32U585 硬件与协议自检...", self._w_selftest, cfg)

    def _w_selftest(self, cfg: Dict[str, Any]) -> None:
        tp = None
        try:
            tp = core.open_programmer(cfg["port"], cfg["transport"], cfg["freq"])
            freqs = [f"{tp.set_spi_freq(f)/1e6:.2f}M" for f in (1_250_000, 5_000_000, 10_000_000, 20_000_000)]
            tp.set_spi_freq(cfg["freq"])
            if isinstance(tp, core.SWDMailboxTransport):
                rsp = tp.test_serprog_engine(bytes([core.S_CMD_SYNCNOP, core.S_CMD_Q_PGMNAME]))
                assert rsp[:2] == bytes([core.S_NAK, core.S_ACK])
            info = self._probe_dict(tp)
            self.ui_q.put(("chip", info))
            self.ui_q.put(("done", f"自检通过！通道={info['transport_type']} | 动态分频={freqs} | RDID={info['jedec_id']}"))
        except Exception as exc:
            self.ui_q.put(("err", str(exc)))
        finally:
            if tp:
                try:
                    tp.set_pin_state(False)
                except Exception:
                    pass
                tp.close()

    def on_read(self) -> None:
        cfg = self._get_cfg()
        self._run_bg("准备读取整片 NB25WD40...", self._w_read, cfg)

    def _w_read(self, cfg: Dict[str, Any]) -> None:
        tp = None
        try:
            self.ui_q.put(("reset_sectors", "#1e293b"))
            tp = core.open_programmer(cfg["port"], cfg["transport"], cfg["freq"])
            info = self._probe_dict(tp)
            self.ui_q.put(("chip", info))
            if not info["connected"]:
                raise RuntimeError(f"未检测到 SPI Flash 芯片 (JEDEC={info['jedec_id']})，请检查接线。")

            size = info["chip_size"]
            chunk_max = min(tp.max_rd_n, 4096)
            out = bytearray()
            t0 = time.time()
            while len(out) < size:
                cur = len(out)
                n = min(chunk_max, size - cur)
                cmd = bytes([core.CMD_READ, (cur >> 16) & 0xFF, (cur >> 8) & 0xFF, cur & 0xFF])
                out.extend(tp.spi_op(cmd, n))
                self.ui_q.put(("sector", self._addr_to_cell(cur), ACCENT))
                dt = max(time.time() - t0, 1e-3)
                kbps = (len(out) / 1024.0) / dt
                pct = len(out) * 100.0 / size
                self.ui_q.put(("prog", f"读取 Flash 0x{cur+n:06X} / {size//1024} KB", pct, kbps))

            data = bytes(out)
            sha = hashlib.sha256(data).hexdigest()
            fname = f"nb25wd40_backup_{time.strftime('%Y%m%d_%H%M%S')}.bin"
            save_p = BACKUP_DIR / fname
            save_p.write_bytes(data)
            self.last_dump_bytes = data
            self.last_dump_name = fname
            self.ui_q.put(("hex", hex_preview(data, 0, 32), sha))
            self.ui_q.put(("done", f"读取完成 ({size//1024} KB)，已自动备份至 backups/{fname}"))
        except Exception as exc:
            self.ui_q.put(("err", str(exc)))
        finally:
            if tp:
                try:
                    tp.set_pin_state(False)
                except Exception:
                    pass
                tp.close()

    def on_erase(self) -> None:
        if not messagebox.askyesno("确认全片擦除", "确定要对 NB25WD40 执行全片擦除 (0xC7) 吗？\n芯片内所有数据将被清空为 0xFF。"):
            return
        cfg = self._get_cfg()
        self._run_bg("正在解除写保护并全片擦除...", self._w_erase, cfg)

    def _w_erase(self, cfg: Dict[str, Any]) -> None:
        tp = None
        try:
            self.ui_q.put(("reset_sectors", ORANGE))
            tp = core.open_programmer(cfg["port"], cfg["transport"], cfg["freq"])
            info = self._probe_dict(tp)
            self.ui_q.put(("chip", info))
            if not info["connected"]:
                raise RuntimeError(f"未检测到 SPI Flash 芯片 (JEDEC={info['jedec_id']})，请检查接线。")
            mgr = core.SPIFlashManager(tp)
            mgr.unlock_protection()
            mgr.write_enable()
            tp.spi_op(bytes([core.CMD_CE]), 0)
            t0 = time.time()
            while (mgr.read_sr1() & 0x01) != 0:
                el = time.time() - t0
                if el > 30.0:
                    raise TimeoutError("全片擦除超时")
                self.ui_q.put(("prog", "正在执行全片擦除 (0xC7)...", min(95.0, 20.0 + el * 18.0), 0.0))
                time.sleep(0.05)
            self.ui_q.put(("reset_sectors", GREEN))
            self.ui_q.put(("chip", self._probe_dict(tp)))
            self.ui_q.put(("done", f"全片擦除完成 (耗时 {time.time()-t0:.2f}s)"))
        except Exception as exc:
            self.ui_q.put(("err", str(exc)))
        finally:
            if tp:
                try:
                    tp.set_pin_state(False)
                except Exception:
                    pass
                tp.close()

    def on_write(self, verify_only: bool) -> None:
        if not self.loaded_bytes:
            return
        cfg = self._get_cfg()
        label = "开始比对校验..." if verify_only else "开始智能擦写与校验..."
        self._run_bg(label, self._w_write, cfg, self.loaded_bytes, verify_only)

    def _w_write(self, cfg: Dict[str, Any], image: bytes, verify_only: bool) -> None:
        tp = None
        try:
            self.ui_q.put(("reset_sectors", "#1e293b"))
            tp = core.open_programmer(cfg["port"], cfg["transport"], cfg["freq"])
            info = self._probe_dict(tp)
            self.ui_q.put(("chip", info))
            if not info["connected"]:
                raise RuntimeError(f"未检测到 SPI Flash 芯片 (JEDEC={info['jedec_id']})，请检查接线。")

            chip_size = info["chip_size"]
            base_addr = cfg["addr"]
            if base_addr + len(image) > chip_size:
                raise ValueError(f"固件末尾 0x{base_addr + len(image):X} 超出芯片容量 {chip_size//1024} KB！")

            mgr = core.SPIFlashManager(tp)

            if not verify_only:
                mgr.unlock_protection()
                if cfg["chip_erase"]:
                    self.ui_q.put(("reset_sectors", ORANGE))
                    self.ui_q.put(("prog", "正在全片擦除 (0xC7)...", 5.0, 0.0))
                    mgr.write_enable()
                    tp.spi_op(bytes([core.CMD_CE]), 0)
                    mgr.wait_ready(timeout=30.0)
                    total_pages = (len(image) + 255) // 256
                    t0 = time.time()
                    for p_idx in range(total_pages):
                        off = p_idx * 256
                        chunk = image[off : off + 256]
                        if len(chunk) < 256:
                            chunk += b"\xFF" * (256 - len(chunk))
                        mgr._program_page(base_addr + off, chunk)
                        self.ui_q.put(("sector", self._addr_to_cell(base_addr + off), PURPLE))
                        if (p_idx & 7) == 0 or p_idx + 1 == total_pages:
                            dt = max(time.time() - t0, 1e-3)
                            kbps = ((p_idx + 1) * 256 / 1024.0) / dt
                            pct = 10.0 + 60.0 * ((p_idx + 1) / max(total_pages, 1))
                            self.ui_q.put(("prog", f"写入页 {p_idx+1}/{total_pages}", pct, kbps))
                else:
                    start_sec = (base_addr // 4096) * 4096
                    end_sec = ((base_addr + len(image) + 4095) // 4096) * 4096
                    span = end_sec - start_sec
                    total_secs = span // 4096
                    existing = bytearray()
                    t0 = time.time()
                    for s_idx in range(total_secs):
                        s_addr = start_sec + s_idx * 4096
                        cmd = bytes([core.CMD_READ, (s_addr >> 16) & 0xFF, (s_addr >> 8) & 0xFF, s_addr & 0xFF])
                        existing.extend(tp.spi_op(cmd, 4096))
                        self.ui_q.put(("sector", self._addr_to_cell(s_addr), ACCENT))
                        dt = max(time.time() - t0, 1e-3)
                        self.ui_q.put(("prog", f"预读比对扇区 {s_idx+1}/{total_secs}", 25.0 * (s_idx + 1) / total_secs, (len(existing) / 1024.0) / dt))

                    target = bytearray(existing)
                    rel = base_addr - start_sec
                    target[rel : rel + len(image)] = image

                    erased, skipped = 0, 0
                    t1 = time.time()
                    for s_idx in range(total_secs):
                        s_off = s_idx * 4096
                        s_addr = start_sec + s_off
                        old_s = existing[s_off : s_off + 4096]
                        new_s = target[s_off : s_off + 4096]
                        cell = self._addr_to_cell(s_addr)
                        if old_s == new_s:
                            skipped += 1
                            self.ui_q.put(("sector", cell, GREEN_DK))
                        else:
                            if any((~o & n) & 0xFF for o, n in zip(old_s, new_s)):
                                self.ui_q.put(("sector", cell, ORANGE))
                                mgr.write_enable()
                                tp.spi_op(bytes([core.CMD_SE_4K, (s_addr >> 16) & 0xFF, (s_addr >> 8) & 0xFF, s_addr & 0xFF]), 0)
                                mgr.wait_ready(timeout=2.0)
                                erased += 1
                                old_after = b"\xFF" * 4096
                            else:
                                old_after = bytes(old_s)
                            self.ui_q.put(("sector", cell, PURPLE))
                            for p_off in range(0, 4096, 256):
                                np = bytes(new_s[p_off : p_off + 256])
                                op = old_after[p_off : p_off + 256]
                                if np != op:
                                    mgr._program_page(s_addr + p_off, np)
                        dt = max(time.time() - t1, 1e-3)
                        pct = 25.0 + 45.0 * ((s_idx + 1) / max(total_secs, 1))
                        self.ui_q.put(("prog", f"智能擦写 {s_idx+1}/{total_secs} (擦除{erased}, 跳过{skipped})", pct, ((s_idx + 1) * 4.0) / dt))

            got = bytearray()
            t2 = time.time()
            while len(got) < len(image):
                cur = base_addr + len(got)
                n = min(4096, len(image) - len(got))
                cmd = bytes([core.CMD_READ, (cur >> 16) & 0xFF, (cur >> 8) & 0xFF, cur & 0xFF])
                chunk = tp.spi_op(cmd, n)
                got.extend(chunk)
                self.ui_q.put(("sector", self._addr_to_cell(cur), GREEN))
                dt = max(time.time() - t2, 1e-3)
                pct = 70.0 + 30.0 * (len(got) / max(len(image), 1))
                self.ui_q.put(("prog", f"SHA-256 读回校验 {len(got)//1024}/{len(image)//1024} KB", pct, (len(got) / 1024.0) / dt))

            if bytes(got) != image:
                for idx, (a, b) in enumerate(zip(image, got)):
                    if a != b:
                        self.ui_q.put(("sector", self._addr_to_cell(base_addr + idx), RED))
                        raise RuntimeError(f"校验失败 @ 0x{base_addr + idx:06X}: 期望 0x{a:02X}, 实际 0x{b:02X}")

            sha = hashlib.sha256(got).hexdigest()
            self.ui_q.put(("hex", hex_preview(bytes(got), base_addr, 32), sha))
            self.ui_q.put(("done", f"{'校验' if verify_only else '烧写+校验'} 100% 通过！SHA-256 = {sha[:20]}..."))
        except Exception as exc:
            self.ui_q.put(("err", str(exc)))
        finally:
            if tp:
                try:
                    tp.set_pin_state(False)
                except Exception:
                    pass
                tp.close()


if __name__ == "__main__":
    app = NB25WD40App(auto_probe=True)
    app.mainloop()
