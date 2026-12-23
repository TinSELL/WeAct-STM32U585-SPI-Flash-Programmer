#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Visual Web GUI for WeAct STM32U585CIU6 USB-to-SPI Flash Programmer (NB25WD40)
Supports both Native USB-C CDC (serprog) and PWLink Lite USB-SWD transports.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import socket
import sys
import threading
import time
import traceback
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional

import serial.tools.list_ports

import nb25wd40_tool as core

HERE = Path(__file__).resolve().parent
BACKUP_DIR = HERE / "backups"
BACKUP_DIR.mkdir(parents=True, exist_ok=True)

HW_LOCK = threading.Lock()


class JobState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.running = False
        self.task = "idle"
        self.phase = "就绪"
        self.percent = 0.0
        self.kbps = 0.0
        self.logs: list[str] = []
        self.error: Optional[str] = None
        self.result: Dict[str, Any] = {}
        self.last_read_bytes: bytes = b""
        self.last_read_name: str = "nb25wd40_dump.bin"

    def start(self, task: str, phase: str) -> None:
        with self.lock:
            self.running = True
            self.task = task
            self.phase = phase
            self.percent = 0.0
            self.kbps = 0.0
            self.error = None
            self.result = {}
            self.logs.append(f"[{time.strftime('%H:%M:%S')}] ▶ 开始: {phase}")
            if len(self.logs) > 300:
                self.logs = self.logs[-300:]

    def update(self, phase: Optional[str] = None, percent: Optional[float] = None, kbps: Optional[float] = None, log: Optional[str] = None) -> None:
        with self.lock:
            if phase is not None:
                self.phase = phase
            if percent is not None:
                self.percent = max(0.0, min(100.0, float(percent)))
            if kbps is not None:
                self.kbps = float(kbps)
            if log:
                self.logs.append(f"[{time.strftime('%H:%M:%S')}] {log}")
                if len(self.logs) > 300:
                    self.logs = self.logs[-300:]

    def finish(self, result: Optional[Dict[str, Any]] = None, log: Optional[str] = None) -> None:
        with self.lock:
            self.running = False
            self.percent = 100.0
            self.phase = "完成"
            if result is not None:
                self.result = result
            if log:
                self.logs.append(f"[{time.strftime('%H:%M:%S')}] ✔ {log}")

    def fail(self, err: str) -> None:
        with self.lock:
            self.running = False
            self.phase = "出错"
            self.error = err
            self.logs.append(f"[{time.strftime('%H:%M:%S')}] ✖ 错误: {err}")

    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "running": self.running,
                "task": self.task,
                "phase": self.phase,
                "percent": round(self.percent, 1),
                "kbps": round(self.kbps, 1),
                "error": self.error,
                "result": self.result,
                "logs": list(self.logs[-120:]),
                "has_dump": len(self.last_read_bytes) > 0,
                "dump_size": len(self.last_read_bytes),
                "dump_name": self.last_read_name,
            }


STATE = JobState()


def hex_preview(data: bytes, base_addr: int = 0, max_rows: int = 32) -> str:
    lines = []
    limit = min(len(data), max_rows * 16)
    for off in range(0, limit, 16):
        chunk = data[off : off + 16]
        hex_part = " ".join(f"{b:02X}" for b in chunk).ljust(47)
        asc_part = "".join(chr(b) if 32 <= b <= 126 else "." for b in chunk)
        lines.append(f"{base_addr + off:06X}  {hex_part}  |{asc_part}|")
    if len(data) > limit:
        lines.append(f"... (共 {len(data):,} 字节，仅预览前 {limit} 字节)")
    return "\n".join(lines)


def list_connections() -> Dict[str, Any]:
    ports = []
    has_native_usb = False
    for p in serial.tools.list_ports.comports():
        is_serprog = (p.vid == 0x0483 and p.pid == 0x5710) or ("Serprog" in (p.description or ""))
        if is_serprog:
            has_native_usb = True
        ports.append({
            "device": p.device,
            "description": p.description or p.device,
            "vid_pid": f"{p.vid:04X}:{p.pid:04X}" if (p.vid and p.pid) else "",
            "is_serprog": is_serprog,
        })
    ports.sort(key=lambda x: (not x["is_serprog"], x["device"]))
    return {
        "ports": ports,
        "has_native_usb": has_native_usb,
        "openocd_available": core.openocd() is not None,
    }


def connect_tp(cfg: Dict[str, Any]):
    port = (cfg.get("port") or "").strip() or None
    transport = (cfg.get("transport") or "auto").strip()
    freq = int(cfg.get("freq") or 10_000_000)
    return core.open_programmer(port, transport, freq)


def probe_chip_dict(tp) -> Dict[str, Any]:
    mgr = core.SPIFlashManager(tp)
    mfg, mtype, cap = mgr.read_jedec_id()
    connected = (mfg, mtype, cap) not in ((0xFF, 0xFF, 0xFF), (0x00, 0x00, 0x00))
    name, size = mgr.detect_chip(require_valid=False)
    info: Dict[str, Any] = {
        "connected": connected,
        "programmer": tp.pgm_name,
        "transport_type": "Native USB-C (serprog)" if isinstance(tp, core.SerprogUSBTransport) else "PWLink Lite (USB-SWD)",
        "jedec_id": f"{mfg:02X} {mtype:02X} {cap:02X}",
        "chip_name": name,
        "chip_size": size,
        "chip_size_kb": size // 1024,
        "sr1": None,
        "sr2": None,
        "bp_locked": False,
        "uid": "",
        "sfdp": "",
    }
    if connected:
        sr1 = mgr.read_sr1()
        sr2 = mgr.read_sr2()
        uid = mgr.read_uid()
        sfdp = mgr.read_sfdp_header()
        info.update({
            "sr1": f"0x{sr1:02X}",
            "sr2": f"0x{sr2:02X}",
            "bp_locked": (sr1 & 0xFC) != 0,
            "uid": uid.hex(" ").upper(),
            "sfdp": f"{sfdp.hex(' ').upper()} ({sfdp[:4].decode('ascii', errors='replace')})",
        })
    return info


def gui_read_range(mgr: core.SPIFlashManager, addr: int, length: int, label: str) -> bytes:
    chunk_max = min(mgr.tp.max_rd_n, 16384)
    out = bytearray()
    t0 = time.time()
    while len(out) < length:
        cur = addr + len(out)
        n = min(chunk_max, length - len(out))
        cmd = bytes([core.CMD_READ, (cur >> 16) & 0xFF, (cur >> 8) & 0xFF, cur & 0xFF])
        out.extend(mgr.tp.spi_op(cmd, n))
        dt = max(time.time() - t0, 1e-3)
        kbps = (len(out) / 1024.0) / dt
        pct = len(out) * 100.0 / max(length, 1)
        STATE.update(phase=f"{label} (0x{cur+n:06X}/{length//1024}KB)", percent=pct, kbps=kbps)
    return bytes(out)


def worker_read(cfg: Dict[str, Any]) -> None:
    with HW_LOCK:
        STATE.start("read", "正在连接 STM32U585 并探测 Flash...")
        tp = None
        try:
            tp = connect_tp(cfg)
            info = probe_chip_dict(tp)
            if not info["connected"]:
                raise RuntimeError(f"未检测到 SPI Flash 芯片 (JEDEC ID = {info['jedec_id']})，请检查 PA4~PA7 / 3V3 / GND 接线。")
            mgr = core.SPIFlashManager(tp)
            addr = int(cfg.get("addr") or 0)
            size = int(cfg.get("size") or 0) or (info["chip_size"] - addr)
            STATE.update(log=f"识别到芯片 {info['chip_name']} ({info['chip_size_kb']} KB)，开始读取 {size} 字节...")
            t0 = time.time()
            data = gui_read_range(mgr, addr, size, "读取 Flash")
            dt = max(time.time() - t0, 1e-3)
            sha = hashlib.sha256(data).hexdigest()
            ts = time.strftime("%Y%m%d_%H%M%S")
            fname = f"nb25wd40_read_{ts}.bin"
            save_path = BACKUP_DIR / fname
            save_path.write_bytes(data)

            with STATE.lock:
                STATE.last_read_bytes = data
                STATE.last_read_name = fname

            blank_cnt = data.count(0xFF)
            res = {
                "chip": info,
                "size": len(data),
                "sha256": sha,
                "saved_path": save_path.relative_to(HERE).as_posix(),
                "download_name": fname,
                "blank_pct": round(blank_cnt * 100.0 / max(len(data), 1), 2),
                "preview": hex_preview(data, addr, 32),
            }
            STATE.finish(res, f"读取完成: {len(data):,} 字节 ({dt:.2f}s)，已自动备份至 backups/{fname}，SHA-256={sha[:16]}...")
        except Exception as exc:
            STATE.fail(str(exc))
        finally:
            if tp:
                try:
                    tp.set_pin_state(False)
                except Exception:
                    pass
                tp.close()


def worker_erase(cfg: Dict[str, Any]) -> None:
    with HW_LOCK:
        STATE.start("erase", "正在连接并解除写保护...")
        tp = None
        try:
            tp = connect_tp(cfg)
            info = probe_chip_dict(tp)
            if not info["connected"]:
                raise RuntimeError(f"未检测到 SPI Flash 芯片 (JEDEC ID = {info['jedec_id']})，请检查接线。")
            mgr = core.SPIFlashManager(tp)
            mgr.unlock_protection()
            STATE.update(phase="正在执行整片擦除 (0xC7)...", percent=30.0, log=f"正在整片擦除 {info['chip_name']}...")
            t0 = time.time()
            mgr.write_enable()
            tp.spi_op(bytes([core.CMD_CE]), 0)
            while True:
                sr1 = mgr.read_sr1()
                if (sr1 & 0x01) == 0:
                    break
                el = time.time() - t0
                if el > 30.0:
                    raise TimeoutError(f"整片擦除超时 (SR1=0x{sr1:02X})")
                STATE.update(percent=min(95.0, 30.0 + el * 15.0))
                time.sleep(0.05)
            dt = time.time() - t0
            STATE.finish({"chip": probe_chip_dict(tp)}, f"整片擦除完成 (耗时 {dt:.2f}s)")
        except Exception as exc:
            STATE.fail(str(exc))
        finally:
            if tp:
                try:
                    tp.set_pin_state(False)
                except Exception:
                    pass
                tp.close()


def parse_uploaded_payload(filename: str, raw_bytes: bytes) -> tuple[int, bytes]:
    ext = Path(filename).suffix.lower()
    if ext in (".hex", ".ihx"):
        base, data = core.parse_intel_hex(raw_bytes.decode("utf-8", errors="ignore"))
        if base != 0 and base < 0x80000:
            data = (b"\xFF" * base) + data
            base = 0
        return base, data
    return 0, raw_bytes


def worker_write_or_verify(cfg: Dict[str, Any], raw_bytes: bytes, filename: str, verify_only: bool = False) -> None:
    with HW_LOCK:
        mode_str = "校验" if verify_only else "烧写 + SHA-256 校验"
        STATE.start("verify" if verify_only else "write", f"正在准备{mode_str} ({filename})...")
        tp = None
        try:
            file_base, image = parse_uploaded_payload(filename, raw_bytes)
            user_addr = int(cfg.get("addr") or 0)
            base_addr = user_addr if user_addr != 0 else file_base
            chip_erase = bool(cfg.get("chip_erase"))

            if len(image) == 0:
                raise ValueError("固件数据为空 (0 字节)")

            tp = connect_tp(cfg)
            info = probe_chip_dict(tp)
            if not info["connected"]:
                raise RuntimeError(f"未检测到 SPI Flash 芯片 (JEDEC ID = {info['jedec_id']})，请检查接线。")

            chip_size = info["chip_size"]
            if base_addr + len(image) > chip_size:
                raise ValueError(f"固件末尾地址 0x{base_addr + len(image):X} 超出芯片容量 {chip_size // 1024} KB！")

            mgr = core.SPIFlashManager(tp)
            STATE.update(log=f"目标芯片: {info['chip_name']} ({info['chip_size_kb']} KB) | 文件: {filename} ({len(image):,} B @ 0x{base_addr:06X})")

            if not verify_only:
                mgr.unlock_protection()
                if chip_erase:
                    STATE.update(phase="整片擦除中 (0xC7)...", percent=5.0, log="执行整片擦除 (0xC7)...")
                    mgr.write_enable()
                    tp.spi_op(bytes([core.CMD_CE]), 0)
                    mgr.wait_ready(timeout=30.0)

                    total_pages = (len(image) + mgr.PAGE_SIZE - 1) // mgr.PAGE_SIZE
                    t0 = time.time()
                    for p_idx in range(total_pages):
                        off = p_idx * mgr.PAGE_SIZE
                        chunk = image[off : off + mgr.PAGE_SIZE]
                        if len(chunk) < mgr.PAGE_SIZE:
                            chunk = chunk + (b"\xFF" * (mgr.PAGE_SIZE - len(chunk)))
                        mgr._program_page(base_addr + off, chunk)
                        if (p_idx & 7) == 0 or p_idx + 1 == total_pages:
                            dt = max(time.time() - t0, 1e-3)
                            kbps = ((p_idx + 1) * mgr.PAGE_SIZE / 1024.0) / dt
                            pct = 10.0 + 60.0 * ((p_idx + 1) / max(total_pages, 1))
                            STATE.update(phase=f"写入页 {p_idx+1}/{total_pages}", percent=pct, kbps=kbps)
                else:
                    start_sec = (base_addr // mgr.SECTOR_SIZE) * mgr.SECTOR_SIZE
                    end_sec = ((base_addr + len(image) + mgr.SECTOR_SIZE - 1) // mgr.SECTOR_SIZE) * mgr.SECTOR_SIZE
                    span = end_sec - start_sec
                    STATE.update(phase="预读扇区做智能差量比对...", percent=5.0, log=f"预读 0x{start_sec:06X}..0x{end_sec:06X} ({span//1024} KB)...")
                    existing = bytearray(gui_read_range(mgr, start_sec, span, "预读比对"))

                    target = bytearray(existing)
                    rel = base_addr - start_sec
                    target[rel : rel + len(image)] = image

                    total_secs = span // mgr.SECTOR_SIZE
                    erased_secs = 0
                    skipped_secs = 0
                    t0 = time.time()

                    for s_idx in range(total_secs):
                        s_off = s_idx * mgr.SECTOR_SIZE
                        s_addr = start_sec + s_off
                        old_sec = existing[s_off : s_off + mgr.SECTOR_SIZE]
                        new_sec = target[s_off : s_off + mgr.SECTOR_SIZE]

                        if old_sec == new_sec:
                            skipped_secs += 1
                        else:
                            needs_erase = any((~o & n) & 0xFF for o, n in zip(old_sec, new_sec))
                            if needs_erase:
                                mgr.write_enable()
                                tp.spi_op(bytes([core.CMD_SE_4K, (s_addr >> 16) & 0xFF, (s_addr >> 8) & 0xFF, s_addr & 0xFF]), 0)
                                mgr.wait_ready(timeout=2.0)
                                erased_secs += 1
                                old_after = b"\xFF" * mgr.SECTOR_SIZE
                            else:
                                old_after = bytes(old_sec)

                            for p_off in range(0, mgr.SECTOR_SIZE, mgr.PAGE_SIZE):
                                np = bytes(new_sec[p_off : p_off + mgr.PAGE_SIZE])
                                op = old_after[p_off : p_off + mgr.PAGE_SIZE]
                                if np != op:
                                    mgr._program_page(s_addr + p_off, np)

                        dt = max(time.time() - t0, 1e-3)
                        kbps = ((s_idx + 1) * mgr.SECTOR_SIZE / 1024.0) / dt
                        pct = 25.0 + 45.0 * ((s_idx + 1) / max(total_secs, 1))
                        STATE.update(
                            phase=f"智能擦写扇区 {s_idx+1}/{total_secs} (更新 {s_idx+1-skipped_secs}, 跳过相同 {skipped_secs})",
                            percent=pct,
                            kbps=kbps,
                        )
                    STATE.update(log=f"扇区写入完成：擦除 {erased_secs} 个扇区，跳过 {skipped_secs} 个未变化扇区。")

            # Readback SHA-256 verification
            STATE.update(phase="读回数据进行 100% SHA-256 校验...", percent=72.0, log=f"正在读回 {len(image):,} 字节校验...")
            got = gui_read_range(mgr, base_addr, len(image), "读回校验")
            if got != image:
                for idx, (a, b) in enumerate(zip(image, got)):
                    if a != b:
                        raise RuntimeError(f"校验失败 @ 0x{base_addr + idx:06X}: 期望 0x{a:02X}, 实际读回 0x{b:02X}")
            sha = hashlib.sha256(got).hexdigest()
            STATE.finish(
                {"chip": info, "size": len(image), "addr": base_addr, "sha256": sha, "preview": hex_preview(got, base_addr, 32)},
                f"{mode_str} 100% 通过！SHA-256 = {sha}",
            )
        except Exception as exc:
            STATE.fail(str(exc))
        finally:
            if tp:
                try:
                    tp.set_pin_state(False)
                except Exception:
                    pass
                tp.close()


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>WeAct STM32U585 · NB25WD40 USB-SPI 可视化烧录器</title>
<style>
  :root {
    --bg: #0f172a;
    --panel: #1e293b;
    --panel-2: #0b1120;
    --border: #334155;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --accent-2: #0284c7;
    --ok: #22c55e;
    --warn: #f59e0b;
    --err: #ef4444;
    --mono: 'JetBrains Mono', 'Cascadia Mono', Consolas, monospace;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 20px;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    background: radial-gradient(circle at top right, #172554, var(--bg) 55%);
    color: var(--text);
    min-height: 100vh;
  }
  .wrap { max-width: 1160px; margin: 0 auto; }
  header {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 12px; padding: 16px 20px; background: rgba(30,41,59,0.88);
    border: 1px solid var(--border); border-radius: 14px; margin-bottom: 16px;
    backdrop-filter: blur(8px);
  }
  .title-box h1 { margin: 0; font-size: 20px; font-weight: 700; display: flex; align-items: center; gap: 10px; }
  .title-box p { margin: 4px 0 0; font-size: 13px; color: var(--muted); }
  .badge {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 5px 12px; border-radius: 999px; font-size: 12px; font-weight: 600;
    background: rgba(56,189,248,0.14); color: var(--accent); border: 1px solid rgba(56,189,248,0.35);
  }
  .badge.ok { background: rgba(34,197,94,0.15); color: #4ade80; border-color: rgba(34,197,94,0.4); }
  .badge.warn { background: rgba(245,158,11,0.15); color: #fbbf24; border-color: rgba(245,158,11,0.4); }

  .grid { display: grid; grid-template-columns: 1.15fr 0.85fr; gap: 16px; }
  @media (max-width: 940px) { .grid { grid-template-columns: 1fr; } }

  .card {
    background: rgba(30,41,59,0.9); border: 1px solid var(--border);
    border-radius: 14px; padding: 18px; margin-bottom: 16px;
  }
  .card h2 {
    margin: 0 0 14px; font-size: 15px; font-weight: 600; color: #e2e8f0;
    display: flex; align-items: center; justify-content: space-between;
  }
  .row { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-bottom: 12px; }
  label { font-size: 12px; color: var(--muted); display: flex; flex-direction: column; gap: 5px; flex: 1; min-width: 130px; }
  select, input[type="text"] {
    background: var(--panel-2); color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 8px 10px; font-size: 13px; outline: none;
  }
  select:focus, input[type="text"]:focus { border-color: var(--accent); }

  .btns { display: flex; flex-wrap: wrap; gap: 8px; }
  button {
    cursor: pointer; border: 1px solid var(--border); background: #273549; color: var(--text);
    padding: 9px 14px; border-radius: 9px; font-size: 13px; font-weight: 600;
    transition: all 0.15s ease; display: inline-flex; align-items: center; gap: 6px;
  }
  button:hover:not(:disabled) { border-color: var(--accent); transform: translateY(-1px); }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
  button.primary { background: linear-gradient(135deg, #0284c7, #0ea5e9); border-color: #38bdf8; color: #fff; }
  button.success { background: linear-gradient(135deg, #15803d, #16a34a); border-color: #4ade80; color: #fff; }
  button.danger { background: rgba(239,68,68,0.16); border-color: rgba(239,68,68,0.45); color: #fca5a5; }

  .kv-grid {
    display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px;
    background: var(--panel-2); padding: 12px; border-radius: 10px; border: 1px solid #1e293b;
  }
  .kv { font-size: 12px; }
  .kv span { color: var(--muted); display: block; margin-bottom: 2px; }
  .kv strong { font-family: var(--mono); font-size: 13px; color: #f8fafc; word-break: break-all; }

  .dropzone {
    border: 2px dashed #475569; border-radius: 12px; padding: 20px; text-align: center;
    background: rgba(11,17,32,0.65); cursor: pointer; transition: all 0.2s; margin-bottom: 12px;
  }
  .dropzone:hover, .dropzone.dragover { border-color: var(--accent); background: rgba(56,189,248,0.08); }
  .dropzone .big { font-size: 14px; font-weight: 600; color: #e2e8f0; }
  .dropzone .sub { font-size: 12px; color: var(--muted); margin-top: 4px; }

  .progress-box {
    background: var(--panel-2); border: 1px solid var(--border); border-radius: 10px; padding: 12px; margin-top: 8px;
  }
  .progress-top { display: flex; justify-content: space-between; font-size: 12px; margin-bottom: 7px; color: #cbd5e1; }
  .bar-bg { height: 10px; background: #1e293b; border-radius: 999px; overflow: hidden; }
  .bar-fill {
    height: 100%; width: 0%; background: linear-gradient(90deg, #0ea5e9, #22c55e);
    transition: width 0.2s ease;
  }

  pre.console, pre.hexview {
    margin: 0; padding: 12px; background: var(--panel-2); border: 1px solid #1e293b;
    border-radius: 10px; font-family: var(--mono); font-size: 12px; line-height: 1.5;
    color: #cbd5e1; overflow: auto;
  }
  pre.console { height: 190px; }
  pre.hexview { height: 220px; color: #93c5fd; }

  /* Pinout SVG diagram */
  .pinout-box {
    background: var(--panel-2); border-radius: 10px; padding: 12px; border: 1px solid #1e293b;
  }
  .warn-tip {
    margin-top: 10px; padding: 9px 12px; border-radius: 8px; font-size: 12px; line-height: 1.5;
    background: rgba(245,158,11,0.12); border: 1px solid rgba(245,158,11,0.35); color: #fde68a;
  }
  .chk-line { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; color: #cbd5e1; cursor: pointer; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="title-box">
      <h1>⚡ WeAct STM32U585CIU6 → NB25WD40 USB-SPI 烧录工作台</h1>
      <p>支持 585 原生 USB-C (serprog) 与 PWLink Lite (USB-SWD) 双通道免切换 · 自动解锁写保护 + 扇区智能差量擦写 + SHA-256 校验</p>
    </div>
    <div id="connBadge" class="badge">正在检测连接...</div>
  </header>

  <div class="grid">
    <!-- Left Column: Controls & Operations -->
    <div>
      <div class="card">
        <h2>
          <span>1. 连接设置与芯片探测</span>
          <button onclick="refreshPorts()" style="padding:5px 10px;font-size:12px;">🔄 刷新端口</button>
        </h2>
        <div class="row">
          <label>
            USB 传输通道
            <select id="transport">
              <option value="auto" selected>自动选择 (优先 585 原生 USB-C，其次 PWLink Lite)</option>
              <option value="usb">仅 585 板载原生 USB-C (serprog CDC)</option>
              <option value="swd">仅 PWLink Lite (USB-SWD 内存邮箱)</option>
            </select>
          </label>
          <label style="max-width:170px;">
            指定串口 (可选)
            <select id="port"><option value="">自动识别</option></select>
          </label>
          <label style="max-width:155px;">
            SPI1 时钟频率
            <select id="freq">
              <option value="20000000">20.0 MHz (短线极速)</option>
              <option value="10000000" selected>10.0 MHz (推荐标准)</option>
              <option value="5000000">5.0 MHz (杜邦线稳健)</option>
              <option value="2500000">2.5 MHz (长飞线/在线夹)</option>
              <option value="1250000">1.25 MHz (强抗干扰)</option>
            </select>
          </label>
        </div>

        <div class="btns" style="margin-bottom:14px;">
          <button class="primary" id="btnProbe" onclick="probeChip()">🔍 检测 NB25WD40 芯片</button>
          <button id="btnSelftest" onclick="runSelftest()">🩺 STM32U585 硬件自检</button>
          <button id="btnRead" onclick="startRead()">📥 读取备份整片 Flash</button>
          <button id="btnDownload" onclick="downloadDump()" disabled>💾 下载备份 .bin</button>
          <button class="danger" id="btnErase" onclick="startErase()">🧹 全片擦除</button>
        </div>

        <div class="kv-grid">
          <div class="kv"><span>当前活动通道</span><strong id="kvTp">--</strong></div>
          <div class="kv"><span>JEDEC ID (0x9F)</span><strong id="kvJedec">--</strong></div>
          <div class="kv"><span>芯片型号</span><strong id="kvModel">--</strong></div>
          <div class="kv"><span>芯片容量</span><strong id="kvCap">--</strong></div>
          <div class="kv"><span>状态寄存器 (SR1 / SR2)</span><strong id="kvSr">--</strong></div>
          <div class="kv"><span>64-bit Unique ID (0x4B)</span><strong id="kvUid">--</strong></div>
        </div>
      </div>

      <div class="card">
        <h2><span>2. 固件烧写与 SHA-256 校验（支持 .bin / Intel .hex）</span></h2>
        <input type="file" id="fileInput" accept=".bin,.rom,.hex,.ihx,*/*" style="display:none" onchange="onFilePicked(this.files[0])">
        <div id="dropzone" class="dropzone" onclick="document.getElementById('fileInput').click()">
          <div class="big" id="fileTitle">📂 点击选择或拖拽要刷入 NB25WD40 的 .bin / .hex 固件到这里</div>
          <div class="sub" id="fileMeta">支持任意二进制镜像及 Intel HEX（自动计算 SHA-256 并预览）</div>
        </div>

        <div class="row" style="justify-content:space-between;">
          <div style="display:flex;gap:14px;align-items:center;flex-wrap:wrap;">
            <label style="flex-direction:row;align-items:center;min-width:auto;">
              起始偏移:
              <input type="text" id="writeAddr" value="0x000000" style="width:100px;font-family:var(--mono);">
            </label>
            <label class="chk-line" style="flex-direction:row;min-width:auto;">
              <input type="checkbox" id="chipErase"> 写入前强制全片擦除 (默认扇区智能差量擦写)
            </label>
          </div>
          <div class="btns">
            <button class="success" id="btnWrite" onclick="startWrite(false)" disabled>🚀 一键烧写并校验</button>
            <button id="btnVerify" onclick="startWrite(true)" disabled>✅ 仅比对校验</button>
          </div>
        </div>

        <div class="progress-box">
          <div class="progress-top">
            <span id="progPhase">就绪</span>
            <span id="progStat">0.0%</span>
          </div>
          <div class="bar-bg"><div class="bar-fill" id="progBar"></div></div>
        </div>
      </div>

      <div class="card" style="margin-bottom:0;">
        <h2>
          <span>3. 实时运行日志</span>
          <span style="font-size:12px;color:var(--muted);font-weight:normal;">完成后自动将 PA2~PA7 置为高阻态 (Hi-Z)</span>
        </h2>
        <pre class="console" id="logBox">等待操作...</pre>
      </div>
    </div>

    <!-- Right Column: Visual Pinout & Hex Inspector -->
    <div>
      <div class="card">
        <h2><span>WeAct STM32U585 ↔ NB25WD40 可视化接线图 (3.3V)</span></h2>
        <div class="pinout-box">
          <svg viewBox="0 0 460 225" width="100%" height="auto" xmlns="http://www.w3.org/2000/svg" style="display:block;">
            <rect x="8" y="16" width="132" height="192" rx="10" fill="#172554" stroke="#3b82f6" stroke-width="1.5"/>
            <text x="74" y="38" fill="#93c5fd" font-size="12" font-weight="bold" text-anchor="middle">WeAct STM32U585</text>
            <text x="74" y="53" fill="#64748b" font-size="10" text-anchor="middle">(3.3V IO 电平)</text>

            <!-- Chip body -->
            <rect x="275" y="28" width="155" height="168" rx="8" fill="#1e293b" stroke="#94a3b8" stroke-width="1.8"/>
            <circle cx="293" cy="46" r="5" fill="#38bdf8"/>
            <text x="352" y="108" fill="#f8fafc" font-size="13" font-weight="bold" text-anchor="middle">NB25WD40</text>
            <text x="352" y="125" fill="#94a3b8" font-size="10" text-anchor="middle">USON-8 / SOP-8 (512KB)</text>
            <text x="352" y="140" fill="#64748b" font-size="9.5" text-anchor="middle">1.65V ~ 3.6V Wide-V</text>

            <!-- Left pins 1..4 & wires -->
            <line x1="140" y1="72" x2="275" y2="72" stroke="#f59e0b" stroke-width="2"/>
            <text x="128" y="76" fill="#fde68a" font-size="11.5" font-weight="bold" text-anchor="end">PA4</text>
            <text x="285" y="76" fill="#fde68a" font-size="11" font-weight="bold">1  CS#</text>

            <line x1="140" y1="104" x2="275" y2="104" stroke="#22c55e" stroke-width="2"/>
            <text x="128" y="108" fill="#86efac" font-size="11.5" font-weight="bold" text-anchor="end">PA6 (MISO)</text>
            <text x="285" y="108" fill="#86efac" font-size="11" font-weight="bold">2  SO / IO1</text>

            <line x1="140" y1="136" x2="275" y2="136" stroke="#a855f7" stroke-width="1.6" stroke-dasharray="4,3"/>
            <text x="128" y="140" fill="#d8b4fe" font-size="11.5" font-weight="bold" text-anchor="end">PA2 / 3V3</text>
            <text x="285" y="140" fill="#d8b4fe" font-size="11">3  WP# (高)</text>

            <line x1="140" y1="168" x2="275" y2="168" stroke="#94a3b8" stroke-width="2"/>
            <text x="128" y="172" fill="#cbd5e1" font-size="11.5" font-weight="bold" text-anchor="end">GND</text>
            <text x="285" y="172" fill="#cbd5e1" font-size="11" font-weight="bold">4  VSS (GND)</text>

            <!-- Right pins 8..5 -->
            <text x="420" y="76" fill="#fca5a5" font-size="11" font-weight="bold" text-anchor="end">VCC (3.3V)  8</text>
            <text x="454" y="76" fill="#fca5a5" font-size="10.5" font-weight="bold" text-anchor="end">←3V3</text>

            <text x="420" y="108" fill="#94a3b8" font-size="11" text-anchor="end">NC / HOLD#  7</text>
            <text x="454" y="108" fill="#94a3b8" font-size="10" text-anchor="end">←PA3</text>

            <text x="420" y="140" fill="#38bdf8" font-size="11" font-weight="bold" text-anchor="end">SCLK  6</text>
            <text x="454" y="140" fill="#38bdf8" font-size="10.5" font-weight="bold" text-anchor="end">←PA5</text>

            <text x="420" y="172" fill="#fb923c" font-size="11" font-weight="bold" text-anchor="end">SI / IO0  5</text>
            <text x="454" y="172" fill="#fb923c" font-size="10.5" font-weight="bold" text-anchor="end">←PA7</text>

            <!-- Bottom legends for PA5 / PA7 -->
            <text x="74" y="196" fill="#38bdf8" font-size="10.5" font-weight="bold" text-anchor="middle">PA5→Pin6(SCLK) · PA7→Pin5(SI)</text>
          </svg>
          <div class="warn-tip">
            ⚠️ <strong>以 Flash 的引脚方向为准</strong>：<br>
            • Flash <strong>Pin 2 (SO 输出)</strong> → <strong>PA6 (MISO)</strong><br>
            • Flash <strong>Pin 5 (SI 输入)</strong> ← <strong>PA7 (MOSI)</strong><br>
            • 共地、确认 3.3V 电平并隔离其他主控，勿并联两路电源。
          </div>
        </div>
      </div>

      <div class="card" style="margin-bottom:0;">
        <h2>
          <span>Hex 数据预览器 (前 512 字节)</span>
          <span id="shaTag" style="font-size:11px;font-family:var(--mono);color:var(--accent);"></span>
        </h2>
        <pre class="hexview" id="hexBox">选择固件文件或读取芯片后在此显示十六进制内容...</pre>
      </div>
    </div>
  </div>
</div>

<script>
let currentFileName = "";
let currentFileB64 = "";
let pollTimer = null;

function getCfg() {
  return {
    transport: document.getElementById('transport').value,
    port: document.getElementById('port').value,
    freq: parseInt(document.getElementById('freq').value, 10),
    addr: parseInt(document.getElementById('writeAddr').value || "0", 0) || 0,
    chip_erase: document.getElementById('chipErase').checked
  };
}

async function api(path, body) {
  const opts = body ? {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body)
  } : { method: 'GET' };
  const r = await fetch(path, opts);
  const j = await r.json();
  if (!r.ok || j.ok === false) throw new Error(j.error || ('HTTP ' + r.status));
  return j;
}

async function refreshPorts() {
  try {
    const d = await api('/api/ports');
    const sel = document.getElementById('port');
    const prev = sel.value;
    sel.innerHTML = '<option value="">自动识别</option>';
    for (const p of d.ports) {
      const opt = document.createElement('option');
      opt.value = p.device;
      opt.textContent = `${p.device} ${p.is_serprog ? '★585-Serprog' : ''} (${p.description})`;
      sel.appendChild(opt);
    }
    if (prev) sel.value = prev;
    const badge = document.getElementById('connBadge');
    if (d.has_native_usb) {
      badge.className = 'badge ok';
      badge.textContent = '● 已识别 585 原生 USB-C (Serprog)';
    } else if (d.openocd_available) {
      badge.className = 'badge ok';
      badge.textContent = '● 已安装 OpenOCD · 可尝试 SWD';
    } else {
      badge.className = 'badge warn';
      badge.textContent = '等待连接 STM32U585';
    }
  } catch (e) {
    console.error(e);
  }
}

function renderChip(c) {
  if (!c) return;
  document.getElementById('kvTp').textContent = c.transport_type || '--';
  document.getElementById('kvJedec').textContent = c.jedec_id || '--';
  document.getElementById('kvModel').textContent = c.connected ? c.chip_name : '未连接芯片 (读回 ' + c.jedec_id + ')';
  document.getElementById('kvModel').style.color = c.connected ? '#4ade80' : '#fbbf24';
  document.getElementById('kvCap').textContent = c.connected ? `${c.chip_size_kb} KB (${c.chip_size.toLocaleString()} B)` : '默认 512 KB (4Mbit)';
  document.getElementById('kvSr').textContent = c.sr1 ? `${c.sr1} / ${c.sr2} ${c.bp_locked ? '(含写保护,烧写自动解锁)' : '(未锁定)'}` : '--';
  document.getElementById('kvUid').textContent = c.uid || '--';
}

async function probeChip() {
  setBusy(true, '正在探测芯片...');
  try {
    const r = await api('/api/info', getCfg());
    renderChip(r.chip);
    appendLocalLog(r.chip.connected
      ? `✔ 识别成功: ${r.chip.chip_name} (JEDEC=${r.chip.jedec_id}, SR1=${r.chip.sr1}, UID=${r.chip.uid})`
      : `⚠ STM32U585 通信正常 (${r.chip.transport_type})，但 SPI1 未读到芯片 (JEDEC=${r.chip.jedec_id})，请接好 NB25WD40。`);
  } catch (e) {
    appendLocalLog('✖ 探测失败: ' + e.message);
  } finally {
    setBusy(false);
  }
}

async function runSelftest() {
  setBusy(true, '正在执行 STM32U585 在板硬件自检...');
  try {
    const r = await api('/api/selftest', getCfg());
    renderChip(r.chip);
    appendLocalLog('✔ 自检通过: ' + r.summary);
  } catch (e) {
    appendLocalLog('✖ 自检失败: ' + e.message);
  } finally {
    setBusy(false);
  }
}

function arrayBufferToBase64(buffer) {
  let binary = '';
  const bytes = new Uint8Array(buffer);
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  }
  return btoa(binary);
}

async function onFilePicked(file) {
  if (!file) return;
  const buf = await file.arrayBuffer();
  currentFileName = file.name;
  currentFileB64 = arrayBufferToBase64(buf);
  try {
    const r = await api('/api/parse_file', { filename: currentFileName, data_b64: currentFileB64 });
    document.getElementById('fileTitle').textContent = `📄 已加载: ${file.name} (${r.size.toLocaleString()} 字节)`;
    document.getElementById('fileMeta').textContent = `SHA-256: ${r.sha256}`;
    document.getElementById('writeAddr').value = '0x' + r.base_addr.toString(16).toUpperCase().padStart(6, '0');
    document.getElementById('hexBox').textContent = r.preview;
    document.getElementById('shaTag').textContent = 'SHA256: ' + r.sha256.slice(0, 16) + '...';
    document.getElementById('btnWrite').disabled = false;
    document.getElementById('btnVerify').disabled = false;
    appendLocalLog(`📂 已载入固件 '${file.name}': 有效长度 ${r.size.toLocaleString()} B, 起始地址 0x${r.base_addr.toString(16).toUpperCase()}`);
  } catch (e) {
    appendLocalLog('✖ 文件解析失败: ' + e.message);
  }
}

async function startRead() {
  try {
    await api('/api/read', getCfg());
    startPolling();
  } catch (e) {
    appendLocalLog('✖ 无法启动读取: ' + e.message);
  }
}

async function startErase() {
  if (!confirm('确定要对 NB25WD40 执行整片擦除 (0xC7) 吗？芯片内原有数据将全部变为 0xFF。')) return;
  try {
    await api('/api/erase', getCfg());
    startPolling();
  } catch (e) {
    appendLocalLog('✖ 无法启动擦除: ' + e.message);
  }
}

async function startWrite(verifyOnly) {
  if (!currentFileB64) return alert('请先选择 .bin 或 .hex 固件文件！');
  try {
    await api(verifyOnly ? '/api/verify' : '/api/write', {
      ...getCfg(),
      filename: currentFileName,
      data_b64: currentFileB64
    });
    startPolling();
  } catch (e) {
    appendLocalLog('✖ 启动失败: ' + e.message);
  }
}

function downloadDump() {
  window.location.href = '/api/download_dump';
}

function setBusy(b, phaseText) {
  for (const id of ['btnProbe','btnSelftest','btnRead','btnErase']) {
    document.getElementById(id).disabled = b;
  }
  if (currentFileB64) {
    document.getElementById('btnWrite').disabled = b;
    document.getElementById('btnVerify').disabled = b;
  }
  if (phaseText) document.getElementById('progPhase').textContent = phaseText;
}

function appendLocalLog(msg) {
  const box = document.getElementById('logBox');
  const ts = new Date().toTimeString().slice(0, 8);
  box.textContent = (box.textContent === '等待操作...' ? '' : box.textContent + '\n') + `[${ts}] ${msg}`;
  box.scrollTop = box.scrollHeight;
}

function startPolling() {
  if (pollTimer) clearInterval(pollTimer);
  setBusy(true);
  pollTimer = setInterval(pollOnce, 250);
}

async function pollOnce() {
  try {
    const s = await api('/api/status');
    document.getElementById('progPhase').textContent = s.error ? ('错误: ' + s.error) : s.phase;
    document.getElementById('progStat').textContent = `${s.percent.toFixed(1)}%` + (s.kbps > 0 ? ` · ${s.kbps.toFixed(1)} KB/s` : '');
    document.getElementById('progBar').style.width = `${s.percent}%`;
    document.getElementById('progBar').style.background = s.error ? '#ef4444' : 'linear-gradient(90deg, #0ea5e9, #22c55e)';
    if (s.logs && s.logs.length) {
      const box = document.getElementById('logBox');
      box.textContent = s.logs.join('\n');
      box.scrollTop = box.scrollHeight;
    }
    document.getElementById('btnDownload').disabled = !s.has_dump;
    if (!s.running) {
      clearInterval(pollTimer);
      pollTimer = null;
      setBusy(false);
      if (s.result && s.result.chip) renderChip(s.result.chip);
      if (s.result && s.result.preview) {
        document.getElementById('hexBox').textContent = s.result.preview;
      }
      if (s.result && s.result.sha256) {
        document.getElementById('shaTag').textContent = 'SHA256: ' + s.result.sha256.slice(0, 16) + '...';
      }
    }
  } catch (e) {
    console.error(e);
  }
}

const dz = document.getElementById('dropzone');
dz.addEventListener('dragover', e => { e.preventDefault(); dz.classList.add('dragover'); });
dz.addEventListener('dragleave', () => dz.classList.remove('dragover'));
dz.addEventListener('drop', e => {
  e.preventDefault(); dz.classList.remove('dragover');
  if (e.dataTransfer.files && e.dataTransfer.files[0]) onFilePicked(e.dataTransfer.files[0]);
});

refreshPorts();
api('/api/status').then(s => {
  if (s.has_dump) document.getElementById('btnDownload').disabled = false;
});
</script>
</body>
</html>
"""


class GuiHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return  # Keep console clean

    def _send_json(self, obj: Dict[str, Any], code: int = 200) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self) -> None:
        if self.path in ("/", "/index.html"):
            raw = HTML_PAGE.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        if self.path == "/api/ports":
            self._send_json({"ok": True, **list_connections()})
            return

        if self.path == "/api/status":
            self._send_json({"ok": True, **STATE.snapshot()})
            return

        if self.path == "/api/download_dump":
            with STATE.lock:
                data = STATE.last_read_bytes
                fname = STATE.last_read_name
            if not data:
                self._send_json({"ok": False, "error": "尚无读取备份数据"}, 404)
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        self._send_json({"ok": False, "error": "Not found"}, 404)

    def do_POST(self) -> None:
        try:
            body = self._read_json()

            if self.path == "/api/parse_file":
                fname = body.get("filename") or "firmware.bin"
                raw = base64.b64decode(body.get("data_b64") or "")
                base, parsed = parse_uploaded_payload(fname, raw)
                self._send_json({
                    "ok": True,
                    "base_addr": base,
                    "size": len(parsed),
                    "sha256": hashlib.sha256(parsed).hexdigest(),
                    "preview": hex_preview(parsed, base, 32),
                })
                return

            if STATE.snapshot()["running"]:
                self._send_json({"ok": False, "error": "当前有烧录/读取任务正在执行，请稍候"}, 409)
                return

            if self.path == "/api/info":
                with HW_LOCK:
                    tp = connect_tp(body)
                    try:
                        chip = probe_chip_dict(tp)
                    finally:
                        try:
                            tp.set_pin_state(False)
                        except Exception:
                            pass
                        tp.close()
                self._send_json({"ok": True, "chip": chip})
                return

            if self.path == "/api/selftest":
                with HW_LOCK:
                    tp = connect_tp(body)
                    try:
                        freqs = []
                        for f in (1_250_000, 5_000_000, 10_000_000, 20_000_000):
                            freqs.append(f"{tp.set_spi_freq(f)/1e6:.2f}MHz")
                        tp.set_spi_freq(int(body.get("freq") or 10_000_000))
                        if isinstance(tp, core.SWDMailboxTransport):
                            rsp = tp.test_serprog_engine(bytes([core.S_CMD_SYNCNOP, core.S_CMD_Q_PGMNAME]))
                            assert rsp[:2] == bytes([core.S_NAK, core.S_ACK])
                        chip = probe_chip_dict(tp)
                        summary = f"通道={chip['transport_type']} | 动态分频=[{', '.join(freqs)}] | SPI1 RDID={chip['jedec_id']}"
                    finally:
                        try:
                            tp.set_pin_state(False)
                        except Exception:
                            pass
                        tp.close()
                self._send_json({"ok": True, "chip": chip, "summary": summary})
                return

            if self.path == "/api/read":
                threading.Thread(target=worker_read, args=(body,), daemon=True).start()
                self._send_json({"ok": True})
                return

            if self.path == "/api/erase":
                threading.Thread(target=worker_erase, args=(body,), daemon=True).start()
                self._send_json({"ok": True})
                return

            if self.path in ("/api/write", "/api/verify"):
                fname = body.get("filename") or "firmware.bin"
                raw = base64.b64decode(body.get("data_b64") or "")
                verify_only = (self.path == "/api/verify")
                threading.Thread(
                    target=worker_write_or_verify,
                    args=(body, raw, fname, verify_only),
                    daemon=True,
                ).start()
                self._send_json({"ok": True})
                return

            self._send_json({"ok": False, "error": "Unknown endpoint"}, 404)
        except Exception as exc:
            traceback.print_exc()
            self._send_json({"ok": False, "error": str(exc)}, 500)


def pick_port(preferred: int = 8765) -> int:
    for p in range(preferred, preferred + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", p)) != 0:
                return p
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="WeAct STM32U585 NB25WD40 Web GUI")
    ap.add_argument("--port", type=int, default=8765, help="Local HTTP port (default: 8765)")
    ap.add_argument("--no-browser", action="store_true", help="Do not auto-open web browser")
    args = ap.parse_args()

    port = pick_port(args.port)
    srv = ThreadingHTTPServer(("127.0.0.1", port), GuiHandler)
    url = f"http://127.0.0.1:{port}"
    print(f"[GUI] NB25WD40 可视化烧录工作台已启动: {url}")
    if not args.no_browser:
        threading.Timer(0.3, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[GUI] 已关闭。")
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
