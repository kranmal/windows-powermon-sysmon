#!/usr/bin/env python3
"""Powermon for Windows: transparent desktop overlay showing electricity use and cost.

Windows port of Linux Powermon. Sensors:
  CPU  - the Windows "Energy Meter" performance counter (RAPL package power) when the
         CPU/driver exposes it (works on this Ryzen), else an estimate from CPU load.
  GPU  - ESTIMATED from the busiest GPU engine's load, scaled between idle and the
         "GPU max power" you set in Settings (Windows has no vendor-neutral GPU watts).
  Other parts are a number you set; wall draw = DC watts / PSU efficiency.
Energy Saver switches the Windows power plan to "Power saver" and back (no admin needed).

Drag with left mouse. Right-click for menu (settings, reset, opacity, quit).
Usage totals persist in %LOCALAPPDATA%\\powermon\\usage.json (counts only while running).
"""
import argparse
import ctypes
import json
import math
import os
import re
import sys
import time
import uuid
from collections import deque
from ctypes import wintypes
from datetime import date

import psutil
from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QApplication, QDialog, QDialogButtonBox,
                               QDoubleSpinBox, QFormLayout, QLabel, QLineEdit,
                               QMenu, QSystemTrayIcon, QWidget)

HIST = 60  # samples (1/s)
W, H = 380, 282       # logical layout size
CORNERS = ("top-left", "top-right", "bottom-left", "bottom-right")
PIN = None            # one of CORNERS (always-on-top overlay), or None for a normal window
PIN_MARGIN = 16       # px from the screen edges (inside the taskbar)
S = 0.85               # overall scale: window is W*S x H*S
CFG_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "powermon")
DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "powermon")
CFG_FILE = os.path.join(CFG_DIR, "config.json")
USAGE_FILE = os.path.join(DATA_DIR, "usage.json")
BASE_FILE = os.path.join(DATA_DIR, "baseline.json")  # avg wall watts with saver OFF
SAVER_FILE = os.path.join(DATA_DIR, "saver.json")    # power plan to restore
DEFAULTS = {"rate": 25.0, "currency": "£", "other_w": 35.0, "psu_eff": 90.0, "gpu_max_w": 185.0}
GPU_IDLE_FRAC = 0.05            # estimated GPU idle power as a fraction of its max
CPU_TDP, CPU_IDLE = 65.0, 10.0  # fallback estimate when no CPU energy sensor

POWER_SAVER = "a1841308-3541-4fab-bc81-f71556f20b4a"
BALANCED = "381b4222-f694-41f0-9685-ff5bb260df2e"


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError:
        pass


# ---- Windows performance counters (PDH) ----
_pdh = ctypes.WinDLL("pdh")
_pdh.PdhOpenQueryW.restype = wintypes.DWORD
_pdh.PdhOpenQueryW.argtypes = [ctypes.c_wchar_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_void_p)]
_pdh.PdhAddEnglishCounterW.restype = wintypes.DWORD
_pdh.PdhAddEnglishCounterW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_size_t,
                                       ctypes.POINTER(ctypes.c_void_p)]
_pdh.PdhCollectQueryData.restype = wintypes.DWORD
_pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
_pdh.PdhGetFormattedCounterArrayW.restype = wintypes.DWORD
_pdh.PdhGetFormattedCounterArrayW.argtypes = [ctypes.c_void_p, wintypes.DWORD,
                                              ctypes.POINTER(wintypes.DWORD),
                                              ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
PDH_MORE_DATA = 0x800007D2
PDH_FMT_DOUBLE = 0x200


class _Item(ctypes.Structure):  # PDH_FMT_COUNTERVALUE_ITEM_W with a double value
    _fields_ = [("name", ctypes.c_wchar_p), ("status", wintypes.DWORD), ("value", ctypes.c_double)]


class Counter:
    """One PDH counter path (wildcards allowed). values() -> [(instance, value)]."""

    def __init__(self, path):
        self.q, self.c = ctypes.c_void_p(), ctypes.c_void_p()
        self.ok = (_pdh.PdhOpenQueryW(None, 0, ctypes.byref(self.q)) == 0
                   and _pdh.PdhAddEnglishCounterW(self.q, path, 0, ctypes.byref(self.c)) == 0)
        if self.ok:
            _pdh.PdhCollectQueryData(self.q)

    def values(self):
        if not self.ok or _pdh.PdhCollectQueryData(self.q) != 0:
            return []
        size, count = wintypes.DWORD(0), wintypes.DWORD(0)
        r = _pdh.PdhGetFormattedCounterArrayW(self.c, PDH_FMT_DOUBLE, ctypes.byref(size),
                                              ctypes.byref(count), None)
        if r != PDH_MORE_DATA or not size.value:
            return []
        buf = ctypes.create_string_buffer(size.value)
        r = _pdh.PdhGetFormattedCounterArrayW(self.c, PDH_FMT_DOUBLE, ctypes.byref(size),
                                              ctypes.byref(count), buf)
        if r != 0:
            return []
        items = ctypes.cast(buf, ctypes.POINTER(_Item))
        return [(items[i].name, items[i].value) for i in range(count.value)
                if items[i].status in (0, 1)]  # valid / new data


class CpuPower:
    """Windows Energy Meter RAPL package power (reported in milliwatts)."""

    def __init__(self):
        self.ctr = Counter(r"\Energy Meter(RAPL_Package0_PKG)\Power")

    def read_w(self):
        v = self.ctr.values()
        w = v[0][1] / 1000.0 if v else 0.0
        return w if w > 0 else None  # a rate counter reads 0 on its first sample


class GpuLoad:
    """Busiest GPU engine's utilisation (%), like Task Manager's GPU figure."""

    def __init__(self):
        self.ctr = Counter(r"\GPU Engine(*)\Utilization Percentage")

    def read_util(self):
        engines = {}
        for name, val in self.ctr.values():
            key = name.split("_luid_", 1)[-1]  # one entry per physical engine, all pids summed
            engines[key] = engines.get(key, 0.0) + val
        return min(max(engines.values(), default=0.0), 100.0)


def open_cpu_counter():
    c = CpuPower()
    return c if c.ctr.ok and c.ctr.values() else None  # counter exists (first read is 0)


def open_gpu_counter():
    g = GpuLoad()
    return g if g.ctr.ok else None


# ---- Windows power plan (Energy Saver) ----
_pp = ctypes.WinDLL("powrprof")
_k32 = ctypes.WinDLL("kernel32")
_pp.PowerGetActiveScheme.restype = wintypes.DWORD
_pp.PowerGetActiveScheme.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
_pp.PowerSetActiveScheme.restype = wintypes.DWORD
_pp.PowerSetActiveScheme.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
_k32.LocalFree.argtypes = [ctypes.c_void_p]


def get_scheme():
    p = ctypes.c_void_p()
    if _pp.PowerGetActiveScheme(None, ctypes.byref(p)) != 0 or not p.value:
        return None
    try:
        return str(uuid.UUID(bytes_le=ctypes.string_at(p.value, 16)))
    finally:
        _k32.LocalFree(p)


def set_scheme(guid):
    return _pp.PowerSetActiveScheme(None, uuid.UUID(guid).bytes_le) == 0


def eco_active():
    return get_scheme() == POWER_SAVER


def set_eco(on):
    """Switch to the Power saver plan (remembering the old one) or restore it."""
    if on:
        cur = get_scheme()
        if cur is None:
            return False
        if cur != POWER_SAVER:
            save_json(SAVER_FILE, {"prev": cur})
        return set_scheme(POWER_SAVER)
    prev = load_json(SAVER_FILE, {}).get("prev") or BALANCED
    if prev == POWER_SAVER:
        prev = BALANCED
    return set_scheme(prev) or set_scheme(BALANCED)


def app_icon():
    ic = QIcon(os.path.join(os.path.dirname(os.path.realpath(__file__)), "icon.svg"))
    return ic


class SettingsDialog(QDialog):
    def __init__(self, cfg, first=False):
        super().__init__()
        self.setWindowTitle("Powermon settings")
        form = QFormLayout(self)
        if first:
            form.addRow(QLabel("Welcome! Enter your electricity tariff.\n"
                               "Unit rate is on your bill, e.g. 24.5p per kWh."))
        self.cur = QLineEdit(cfg["currency"])
        self.cur.setMaxLength(3)
        self.rate = QDoubleSpinBox()
        self.rate.setRange(0.0, 1000.0)
        self.rate.setDecimals(2)
        self.rate.setSuffix(" pence/cents per kWh")
        self.rate.setValue(cfg["rate"])
        self.other = QDoubleSpinBox()
        self.other.setRange(0.0, 1000.0)
        self.other.setSuffix(" W")
        self.other.setValue(cfg["other_w"])
        self.eff = QDoubleSpinBox()
        self.eff.setRange(50.0, 100.0)
        self.eff.setSuffix(" %")
        self.eff.setValue(cfg["psu_eff"])
        self.gpu = QDoubleSpinBox()
        self.gpu.setRange(10.0, 1000.0)
        self.gpu.setSuffix(" W")
        self.gpu.setValue(cfg.get("gpu_max_w", DEFAULTS["gpu_max_w"]))
        form.addRow("Currency symbol", self.cur)
        form.addRow("Unit rate", self.rate)
        form.addRow("Other parts (board, RAM,\ndrives, fans, est.)", self.other)
        form.addRow("PSU efficiency", self.eff)
        form.addRow("GPU max power\n(board power, est.)", self.gpu)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)

    def values(self):
        return {"rate": self.rate.value(), "currency": self.cur.text() or "£",
                "other_w": self.other.value(), "psu_eff": self.eff.value(),
                "gpu_max_w": self.gpu.value()}


class Powermon(QWidget):
    def __init__(self, cfg, demo=False):
        super().__init__()
        self.demo = demo
        edge = Qt.WindowStaysOnTopHint if PIN else Qt.WindowStaysOnBottomHint
        self.setWindowFlags(Qt.FramelessWindowHint | edge | Qt.Tool)
        self.pin_corner = PIN
        self._drag = None   # pinned: cursor offset while dragging by hand
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setWindowTitle("powermon")
        self.resize(round(W * S), round(H * S))
        self.cfg = cfg
        self.bg_alpha = 90
        self.cpu_ctr = open_cpu_counter()
        self.gpu_ctr = open_gpu_counter()
        self.cpu_est = self.cpu_ctr is None
        self.cpu_idle, self.cpu_tdp = CPU_IDLE, CPU_TDP
        self.hist = deque([0.0] * HIST, maxlen=HIST)
        self.p = {"cpu": 0.0, "gpu": 0.0, "other": 0.0, "dc": 0.0, "wall": 0.0}
        self._t = time.monotonic()
        self.session_kwh = 0.0
        self.usage = load_json(USAGE_FILE, {})  # "YYYY-MM-DD" -> wall kWh
        if demo:
            self.usage = {date.today().isoformat(): 1.84, date.today().strftime("%Y-%m-01"): 39.5}
            self.session_kwh = 0.62
        # learned "normal" wall draw (saver off) per CPU-load bin: draw depends on load
        self.base = load_json(BASE_FILE, {})
        if "bins" not in self.base:  # old single-average format: discard
            self.base = {"bins": {}}
        self._save_t = time.monotonic()
        self._seen = False
        self.btn_rect = QRectF()
        self.eco_rect = QRectF()
        self.eco = eco_active()
        self.eco_busy = False
        self.eco_msg = ""
        self.eco_proc = None
        psutil.cpu_percent()
        t = QTimer(self)
        t.timeout.connect(self.sample)
        t.start(1000)
        self.tray = self.make_tray()

    # ---- system tray ----
    def make_tray(self):
        """Tray icon: click toggles the overlay, tooltip shows live watts and cost."""
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return None
        tray = QSystemTrayIcon(app_icon(), self)
        tray.setToolTip("Powermon")
        m = QMenu(self)
        self.tray_toggle = QAction("Hide", m)
        self.tray_toggle.triggered.connect(self.toggle_visible)
        m.addAction(self.tray_toggle)
        for label, fn in (("Settings (rate, extras)…", self.settings),
                          ("Energy saver: on / off", self.toggle_eco)):
            a = QAction(label, m)
            a.triggered.connect(fn)
            m.addAction(a)
        m.addSeparator()
        q = QAction("Quit", m)
        q.triggered.connect(QApplication.quit)
        m.addAction(q)
        tray.setContextMenu(m)
        tray.activated.connect(lambda r: self.toggle_visible()
                               if r == QSystemTrayIcon.ActivationReason.Trigger else None)
        tray.show()
        return tray

    def toggle_visible(self):
        self.setVisible(not self.isVisible())
        if self.tray:
            self.tray_toggle.setText("Hide" if self.isVisible() else "Show")

    # ---- sampling ----
    def sample(self):
        now = time.monotonic()
        dt = now - self._t
        self._t = now
        cpu = None
        if not self.cpu_est:
            cpu = self.cpu_ctr.read_w()
        util = self.util = psutil.cpu_percent()
        if cpu is None:
            # Power also falls with clock speed (~f^2 with voltage), so the saver shows up.
            # Use the hardware max, not psutil's: that one drops to the minimum when the saver caps it.
            f = psutil.cpu_freq()
            top = f.max if f else 0
            self.fratio = min(1.0, f.current / top) if f and top else 1.0
            cpu = self.cpu_idle + util / 100 * (self.cpu_tdp - self.cpu_idle) * self.fratio ** 2
            if not self.cpu_est and self.p["cpu"]:
                cpu = self.p["cpu"]  # transient read glitch: keep last good value
        if not self.eco_busy:
            self.eco = False if self.demo else eco_active()
        gpu = self.gpu_power()
        if self.demo:
            cpu = 62 + 28 * math.sin(now / 5)
            gpu = 95 + 45 * math.sin(now / 9 + 1)
        other = self.cfg["other_w"]
        dc = cpu + gpu + other
        wall = dc / (self.cfg["psu_eff"] / 100)
        self.p = {"cpu": cpu, "gpu": gpu, "other": other, "dc": dc, "wall": wall}
        if not self._seen and self.demo:
            self.hist.extend(
                (cpu + gpu + other) / (self.cfg["psu_eff"] / 100) for cpu, gpu in
                ((62 + 28 * math.sin((now - i) / 5), 95 + 45 * math.sin((now - i) / 9 + 1))
                 for i in range(HIST, 0, -1)))
            self._seen = True
        if not self._seen:
            self.hist.extend([wall] * HIST)
            self._seen = True
        self.hist.append(wall)
        if self.tray:
            self.tray.setToolTip(f"Powermon\n{wall:.0f} W · {self.money(self.cost(wall / 1000))}/h"
                                 + ("\nEnergy saver on" if self.eco else ""))

        if self.demo:
            self.eco = True
            self.base = {"bins": {str(self.util_bin(util)): {"wall": wall + 41.0, "n": 999}}}
        elif not self.eco and not self.eco_busy:
            b = self.base["bins"].setdefault(str(self.util_bin(util)), {"wall": wall, "n": 0})
            b["n"] += 1  # running mean at first, then ~5 min moving average
            b["wall"] += max(1 / b["n"], 0.003) * (wall - b["wall"])
        kwh = wall * dt / 3.6e6
        if self.demo:
            self.update()
            return
        self.session_kwh += kwh
        today = date.today().isoformat()
        self.usage[today] = self.usage.get(today, 0.0) + kwh
        if now - self._save_t > 60:
            self.save()
        self.update()

    def gpu_power(self):
        """Estimated GPU board power: idle..max scaled by the busiest engine's load."""
        if not self.gpu_ctr:
            return 0.0
        mx = self.cfg.get("gpu_max_w", DEFAULTS["gpu_max_w"])
        idle = GPU_IDLE_FRAC * mx
        return idle + self.gpu_ctr.read_util() / 100 * (mx - idle)

    def save(self):
        self._save_t = time.monotonic()
        save_json(USAGE_FILE, self.usage)
        save_json(BASE_FILE, self.base)

    @staticmethod
    def util_bin(util):
        return min(int(util // 10), 9)

    def saved_watts(self):
        """Watts saved vs the learned normal draw at the same CPU load; None until
        that load level has about 30 s of saver-off data."""
        if self.cpu_est and not self.demo:
            # No CPU sensor, so the learned baseline is the same model: compute the saving
            # directly. Same work at full clock keeps the CPU busy util*r of the time at
            # full power; now it is busy util at power r^2. Difference = util*r*(1-r)*(tdp-idle).
            r = getattr(self, "fratio", 1.0)
            dc = self.util / 100 * r * (1 - r) * (self.cpu_tdp - self.cpu_idle)
            return dc / (self.cfg["psu_eff"] / 100)
        b = self.base["bins"].get(str(self.util_bin(getattr(self, "util", 0.0))))
        if not b or b["n"] < 30:
            return None
        return max(0.0, b["wall"] - self.p["wall"])

    def month_kwh(self):
        prefix = date.today().strftime("%Y-%m")
        return sum(v for k, v in self.usage.items() if k.startswith(prefix))

    def cost(self, kwh):
        return kwh * self.cfg["rate"] / 100

    def money(self, v):
        c = self.cfg["currency"]
        return f"{c}{v:,.2f}" if v < 1000 else f"{c}{v:,.0f}"

    # ---- drawing helpers (same look as sysmon) ----
    def text(self, p, x, y, s, color=QColor("white"), bold=False, size=10,
             align=Qt.AlignLeft, width=0):
        f = QFont("Consolas", size)
        f.setBold(bold)
        p.setFont(f)
        r = QRectF(x, y - 14, width or 300, 18)
        p.setPen(QColor(0, 0, 0, 200))
        p.drawText(r.translated(1, 1), align | Qt.AlignVCenter, s)
        p.setPen(color)
        p.drawText(r, align | Qt.AlignVCenter, s)

    def bar(self, p, x, y, w, pct, color):
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 40))
        p.drawRoundedRect(QRectF(x, y, w, 6), 3, 3)
        p.setBrush(color)
        p.drawRoundedRect(QRectF(x, y, w * min(max(pct, 0), 100) / 100, 6), 3, 3)

    def spark(self, p, x, y, w, h, data, color, maxv):
        data = list(data)
        n = len(data)
        path = QPainterPath()
        for i, v in enumerate(data):
            px = x + w * i / (n - 1)
            py = y + h - h * min(v / maxv, 1.0)
            path.moveTo(px, py) if i == 0 else path.lineTo(px, py)
        fill = QPainterPath(path)
        fill.lineTo(x + w, y + h)
        fill.lineTo(x, y + h)
        fill.closeSubpath()
        c = QColor(color)
        c.setAlpha(50)
        p.setPen(Qt.NoPen)
        p.fillPath(fill, c)
        p.setPen(QPen(color, 1.5))
        p.setBrush(Qt.NoBrush)
        p.drawPath(path)

    def section(self, p, x, y, w, title):
        self.text(p, x, y, title, QColor("#9ad1ff"), bold=True, size=9)
        p.setPen(QPen(QColor(255, 255, 255, 50), 1))
        p.drawLine(int(x + len(title) * 7 + 10), int(y - 5), int(x + w), int(y - 5))

    @staticmethod
    def watt_color(w):
        if w < 120:
            return QColor("#5fe3a1")
        if w < 250:
            return QColor("#ffcf5c")
        return QColor("#ff6b6b")

    def row(self, p, x, y, w, label, kwh, cost):
        self.text(p, x, y, label, QColor("#cccccc"), size=9)
        num = f"{kwh:.0f}" if kwh >= 1000 else f"{kwh:.1f}" if kwh >= 100 else f"{kwh:.2f}"
        self.text(p, x + 54, y, f"{num:>5}", bold=True, size=9)
        self.text(p, 0, y, cost, QColor("#ffcf5c"), bold=True, size=9,
                  align=Qt.AlignRight, width=x + w)

    def button(self, p, rect, label, col, filled=False):
        fill = QColor(col)
        fill.setAlpha(60 if filled else 25)
        p.setPen(QPen(col, 1))
        p.setBrush(fill)
        p.drawRoundedRect(rect, 8, 8)
        self.text(p, rect.x(), rect.y() + 19, label, col, bold=True, size=9,
                  align=Qt.AlignHCenter, width=rect.width())

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        p.scale(S, S)
        pw = self.p
        wall = pw["wall"]
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(10, 12, 18, self.bg_alpha))
        p.drawRoundedRect(QRectF(0, 0, W, self.height() / S), 14, 14)

        cw = (W - 42) // 2            # column width
        lx, rx = 14, 14 + cw + 14     # left / right column x
        c = self.cfg["currency"]
        sub = "p" if c == "£" else "¢" if c in "$€" else ""

        y = 26
        self.text(p, 14, y, time.strftime("%H:%M:%S"), size=16, bold=True)
        self.text(p, 0, y, f"{self.cfg['rate']:g}{sub}/kWh", QColor("#ffcf5c"), bold=True,
                  size=10, align=Qt.AlignHCenter, width=W)
        self.text(p, 0, y, time.strftime("%a %d %b"), QColor("#cccccc"),
                  align=Qt.AlignRight, width=W - 14)

        # left: power now
        y = 56
        self.section(p, lx, y, cw, "POWER NOW")
        col = self.watt_color(wall)
        self.text(p, lx, y + 30, f"{wall:.0f} W", col, bold=True, size=18)
        self.text(p, 0, y + 30, f"{self.money(self.cost(wall / 1000))}/h", QColor("#ffcf5c"),
                  bold=True, size=11, align=Qt.AlignRight, width=lx + cw)
        self.spark(p, lx, y + 44, cw, 38, self.hist, col, max(max(self.hist), 100.0))

        # right: breakdown
        self.section(p, rx, y, cw, "BREAKDOWN *=est")
        rows = [("CPU" + ("*" if self.cpu_est else ""), pw["cpu"], QColor("#5fb3ff")),
                ("GPU" + ("*" if self.gpu_ctr else "?"), pw["gpu"], QColor("#c58bff")),
                ("Other*", pw["other"], QColor("#8a93a6")),
                ("PSU loss*", wall - pw["dc"], QColor("#ff9f5c"))]
        ry = y + 26
        for label, w, rc in rows:
            self.text(p, rx, ry, label, QColor("#cccccc"), size=9)
            self.bar(p, rx + 66, ry - 8, cw - 66 - 46, 100 * w / wall if wall else 0, rc)
            self.text(p, 0, ry, f"{w:4.0f} W", rc, bold=True, size=9,
                      align=Qt.AlignRight, width=rx + cw)
            ry += 19

        # usage / projection
        y = 156
        self.section(p, lx, y, cw, "USAGE  kWh")
        self.section(p, rx, y, cw, "IF LEFT ON  kWh")
        for i, (label, kwh) in enumerate((("Today", self.usage.get(date.today().isoformat(), 0.0)),
                                          ("Session", self.session_kwh),
                                          ("Month", self.month_kwh()))):
            self.row(p, lx, y + 24 + i * 21, cw, label, kwh, self.money(self.cost(kwh)))
        for i, (label, hours) in enumerate((("Day", 24), ("Month", 24 * 30), ("Year", 24 * 365))):
            kwh = wall * hours / 1000
            self.row(p, rx, y + 24 + i * 21, cw, label, kwh, self.money(self.cost(kwh)))

        # buttons
        by = 240
        self.eco_rect = QRectF(14, by, 264, 28)
        if self.eco_busy:
            label = "APPLYING…"
        elif self.eco_msg:
            label = self.eco_msg
        else:
            sv = self.saved_watts()
            if not self.eco:
                label = "ENERGY SAVER: OFF (click = on)"
            elif sv is None:
                label = "SAVER ON: no baseline (click = off)"
            else:
                label = f"SAVER ON: saving ~{sv:.0f} W (click = off)"
        self.button(p, self.eco_rect, label,
                    QColor("#5fe3a1") if self.eco else QColor("#ffcf5c"), self.eco)
        self.btn_rect = QRectF(14 + 264 + 12, by, W - 28 - 264 - 12, 28)
        self.button(p, self.btn_rect, "SETTINGS", QColor("#9ad1ff"))

    # ---- interaction ----
    def mousePressEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        if self.btn_rect.contains(e.position() / S):
            self.settings()
        elif self.eco_rect.contains(e.position() / S):
            self.toggle_eco()
        elif self.pin_corner:
            # no window manager to move an unmanaged window: drag by hand
            self._drag = e.globalPosition().toPoint() - self.pos()
        elif self.windowHandle():
            self.windowHandle().startSystemMove()

    def mouseMoveEvent(self, e):
        if self._drag is not None:
            self.move(e.globalPosition().toPoint() - self._drag)

    def mouseReleaseEvent(self, e):
        self._drag = None

    def pin(self):
        """Move to the --pin corner of the screen's free area (panels excluded)."""
        geo = (self.screen() or QApplication.primaryScreen()).availableGeometry()
        c, m = self.pin_corner, PIN_MARGIN
        x = geo.left() + m if c.endswith("left") else geo.right() + 1 - m - self.width()
        y = geo.top() + m if c.startswith("top") else geo.bottom() + 1 - m - self.height()
        self.move(x, y)

    def contextMenuEvent(self, e):
        m = QMenu(self)
        s = QAction("Settings (rate, extras)…", m)
        s.triggered.connect(self.settings)
        m.addAction(s)
        eco = QAction("Energy saver: turn " + ("off" if self.eco else "on"), m)
        eco.triggered.connect(self.toggle_eco)
        m.addAction(eco)
        r = QAction("Reset today's + session totals", m)
        r.triggered.connect(self.reset)
        m.addAction(r)
        if self.tray:
            h = QAction("Hide to tray", m)
            h.triggered.connect(self.toggle_visible)
            m.addAction(h)
        m.addSeparator()
        for label, a in (("Opacity: clear", 0), ("Opacity: light", 60),
                         ("Opacity: medium", 130), ("Opacity: dark", 200)):
            act = QAction(label, m)
            act.triggered.connect(lambda _=False, a=a: self.set_alpha(a))
            m.addAction(act)
        m.addSeparator()
        q = QAction("Quit", m)
        q.triggered.connect(QApplication.quit)
        m.addAction(q)
        m.exec(e.globalPos())

    def toggle_eco(self):
        if self.eco_busy:
            return
        if self.demo:
            return
        if set_eco(not self.eco):
            self.eco = eco_active()
        else:
            self.eco_msg = "couldn't switch power plan"
            QTimer.singleShot(4000, self.clear_msg)
        self.update()

    def clear_msg(self):
        self.eco_msg = ""
        self.update()

    def settings(self):
        d = SettingsDialog(self.cfg)
        if d.exec():
            self.cfg = d.values()
            save_json(CFG_FILE, self.cfg)
            self.update()

    def reset(self):
        self.usage.pop(date.today().isoformat(), None)
        self.session_kwh = 0.0
        self.save()
        self.update()

    def set_alpha(self, a):
        self.bg_alpha = a
        self.update()


def main():
    global PIN, PIN_MARGIN
    if sys.platform != "win32":
        sys.exit("This is the Windows port of Powermon.")
    ap = argparse.ArgumentParser(description="Transparent electricity-cost overlay (Windows).")
    ap.add_argument("--demo", action="store_true", help="fake data, no saving (screenshots)")
    ap.add_argument("--setup", action="store_true", help="re-ask tariff settings at start")
    ap.add_argument("--pin", nargs="?", const="bottom-right", choices=CORNERS, metavar="CORNER",
                    help="pin to a screen corner, always on top: " + ", ".join(CORNERS)
                         + " (default bottom-right)")
    ap.add_argument("--margin", type=int, default=PIN_MARGIN, metavar="PX",
                    help=f"with --pin: distance from the screen edges (default {PIN_MARGIN})")
    args, qt_args = ap.parse_known_args()
    PIN, PIN_MARGIN = args.pin, args.margin
    app = QApplication([sys.argv[0]] + qt_args)
    app.setApplicationName("powermon")
    app.setDesktopFileName("powermon")
    app.setWindowIcon(app_icon())
    app.setQuitOnLastWindowClosed(False)  # keep running in the tray when the overlay is hidden
    cfg = {**DEFAULTS, **load_json(CFG_FILE, {})}
    if args.demo:
        cfg = {**DEFAULTS, "rate": 21.82}
    elif args.setup or not os.path.exists(CFG_FILE):
        d = SettingsDialog(cfg, first=True)
        if not d.exec():
            if not os.path.exists(CFG_FILE):
                sys.exit("Tariff not set; cancelled.")
        else:
            cfg = d.values()
            save_json(CFG_FILE, cfg)
    w = Powermon(cfg, demo=args.demo)
    if not args.demo:
        app.aboutToQuit.connect(w.save)
    if PIN:
        w.pin()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
