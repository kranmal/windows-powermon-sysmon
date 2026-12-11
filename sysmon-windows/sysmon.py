#!/usr/bin/env python3
"""Sysmon for Windows: transparent desktop system monitor overlay.

Windows port of Linux Sysmon. Shows CPU, RAM, GPU, storage and Wi-Fi/Ethernet.
  CPU/RAM/network  - psutil
  GPU (AMD)        - AMD driver library (temp, fan, clock, load) + Windows GPU counters
                     (load, VRAM used) + registry (VRAM size). Other GPUs: load + VRAM only.
  Storage          - PowerShell Get-Disk/Get-Partition, usage from psutil
  Wi-Fi            - netsh wlan
CPU and board temperatures are not exposed by Windows without a kernel driver, so they are
simply not shown.

Drag with left mouse. Right-click for menu (opacity, click-through, quit).
Run `sysmon.py --help` for options.
"""
import argparse
import ctypes
import json
import re
import subprocess
import sys
import threading
import time
import winreg
from collections import deque
from ctypes import wintypes

import psutil
from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QAction, QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QApplication, QMenu, QWidget

HIST = 60  # samples (1/s)
W, H = 300, 560
DEMO = False     # --demo: fake data (for screenshots and tests)
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW: no console flash when run via pythonw


def human(bps):
    for unit in ("B/s", "KB/s", "MB/s", "GB/s"):
        if bps < 1024:
            return f"{bps:5.1f} {unit}"
        bps /= 1024
    return f"{bps:5.1f} TB/s"


def fmt_size(b):
    g = b / 2**30
    if g >= 1000:
        return f"{g / 1024:.2f}T"
    if g >= 10:
        return f"{g:.0f}G"
    if g >= 1:
        return f"{g:.1f}G"
    return f"{b / 2**20:.0f}M"


def run_hidden(cmd, timeout):
    return subprocess.run(cmd, capture_output=True, timeout=timeout,
                          creationflags=NO_WINDOW).stdout.decode("utf-8-sig", "replace")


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


# ---- AMD driver library (ADL), optional ----
class _Temp(ctypes.Structure):
    _fields_ = [("size", ctypes.c_int), ("temp", ctypes.c_int)]       # milli-degC


class _Fan(ctypes.Structure):
    _fields_ = [("size", ctypes.c_int), ("kind", ctypes.c_int),       # kind 1=%, 2=RPM
                ("speed", ctypes.c_int), ("flags", ctypes.c_int)]


class _Act(ctypes.Structure):
    _fields_ = [("size", ctypes.c_int), ("core", ctypes.c_int), ("mem", ctypes.c_int),
                ("vddc", ctypes.c_int), ("activity", ctypes.c_int), ("perf", ctypes.c_int),
                ("bus", ctypes.c_int), ("lanes", ctypes.c_int), ("maxlanes", ctypes.c_int)]


_ALLOC = ctypes.WINFUNCTYPE(ctypes.c_void_p, ctypes.c_int)
_malloc = ctypes.cdll.msvcrt.malloc
_malloc.restype = ctypes.c_void_p
_malloc.argtypes = [ctypes.c_size_t]
_alloc_cb = _ALLOC(lambda n: _malloc(n))   # kept alive at module level


class AdlGpu:
    """Temperature, fan, clock and load of the first active AMD adapter (Overdrive 5 API)."""

    def __init__(self):
        self.ok = False
        try:
            self.dll = ctypes.WinDLL("atiadlxx")
            if self.dll.ADL_Main_Control_Create(_alloc_cb, 1) != 0:
                return
            n = ctypes.c_int()
            if self.dll.ADL_Adapter_NumberOfAdapters_Get(ctypes.byref(n)) != 0:
                return
            for i in range(n.value):
                act = ctypes.c_int()
                self.dll.ADL_Adapter_Active_Get(i, ctypes.byref(act))
                if act.value:
                    self.idx, self.ok = i, True
                    return
        except (OSError, AttributeError):
            pass

    def read(self):
        if not self.ok:
            return None
        d = {}
        t = _Temp(size=ctypes.sizeof(_Temp))
        if self.dll.ADL_Overdrive5_Temperature_Get(self.idx, 0, ctypes.byref(t)) == 0:
            d["gpu_t"] = t.temp / 1000.0
        for kind, key in ((2, "gpu_fan"), (1, "gpu_fan_pct")):
            f = _Fan(size=ctypes.sizeof(_Fan), kind=kind)
            if self.dll.ADL_Overdrive5_FanSpeed_Get(self.idx, 0, ctypes.byref(f)) == 0:
                d[key] = f.speed
        a = _Act(size=ctypes.sizeof(_Act))
        if self.dll.ADL_Overdrive5_CurrentActivity_Get(self.idx, ctypes.byref(a)) == 0:
            d["gpu_mhz"] = a.core / 100.0   # reported in 10 kHz units
            d["activity"] = float(a.activity)
        return d


def vram_total():
    """Largest dedicated video memory (bytes) in the display driver registry keys."""
    best = 0
    base = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    try:
        k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base)
    except OSError:
        return 0
    for i in range(64):
        try:
            sub = winreg.EnumKey(k, i)
            v = winreg.QueryValueEx(winreg.OpenKey(k, sub), "HardwareInformation.qwMemorySize")[0]
        except OSError:
            continue
        best = max(best, int.from_bytes(v, "little") if isinstance(v, bytes) else int(v))
    return best


class Gpu:
    def __init__(self):
        self.util = Counter(r"\GPU Engine(*)\Utilization Percentage")
        self.mem = Counter(r"\GPU Adapter Memory(*)\Dedicated Usage")
        self.total = vram_total()
        self.adl = AdlGpu()
        self.ok = self.util.ok and bool(self.util.values() is not None)

    def read(self):
        engines = {}
        for name, val in self.util.values():
            key = name.split("_luid_", 1)[-1]  # one entry per physical engine, all pids summed
            engines[key] = engines.get(key, 0.0) + val
        util = min(max(engines.values(), default=0.0), 100.0)
        used = max((v for _, v in self.mem.values()), default=0.0)
        total = self.total or used or 1
        d = {"gpu": util, "vram_used": used / 2**30, "vram_total": total / 2**30,
             "vram": min(100 * used / total, 100.0)}
        a = self.adl.read()
        if a:
            d["gpu"] = max(util, a.pop("activity", 0.0))
            if not a.get("gpu_fan") and a.get("gpu_fan_pct"):
                a["gpu_fan"] = None
            a.pop("gpu_fan_pct", None)
            d.update(a)
        return d


# ---- storage (PowerShell in a background thread) ----
DISK_PS = (
    "$o = foreach ($d in Get-Disk) { $p = @(Get-Partition -DiskNumber $d.Number "
    "-ErrorAction SilentlyContinue | Where-Object { $_.DriveLetter } | ForEach-Object { "
    "@{ label = \"$($_.DriveLetter):\"; mount = \"$($_.DriveLetter):\\\"; size = [int64]$_.Size } }); "
    "@{ name = \"Disk $($d.Number)\"; model = \"$($d.FriendlyName)\"; size = [int64]$d.Size; "
    "parts = $p } }; ConvertTo-Json -InputObject @($o) -Depth 5 -Compress"
)


def scan_disks():
    """Return [{name, model, size, parts:[{label, mount, size}]}]."""
    try:
        data = json.loads(run_hidden(["powershell", "-NoProfile", "-NonInteractive",
                                      "-Command", DISK_PS], 20))
    except Exception:
        data = []
    disks = []
    for d in data if isinstance(data, list) else [data]:
        parts = d.get("parts") or []
        if isinstance(parts, dict):
            parts = [parts]
        disks.append({"name": d["name"], "model": (d.get("model") or "").strip(),
                      "size": int(d.get("size") or 0), "parts": parts})
    disks.sort(key=lambda d: d["name"])
    if not disks:  # fallback: one group per mounted volume
        for pt in psutil.disk_partitions():
            if "cdrom" in pt.opts or not pt.fstype:
                continue
            try:
                size = psutil.disk_usage(pt.mountpoint).total
            except OSError:
                continue
            disks.append({"name": pt.device.rstrip("\\"), "model": "", "size": size,
                          "parts": [{"label": pt.device.rstrip("\\"), "mount": pt.mountpoint,
                                     "size": size}]})
    return disks


def demo_disks():
    gb = 2**30
    return [
        {"name": "Disk 0", "model": "Demo NVMe 1TB", "size": 1000 * gb, "parts": [
            {"label": "C:", "mount": "C:\\", "size": 999 * gb,
             "total": 930 * gb, "used": 310 * gb, "free": 620 * gb, "pct": 33.3}]},
        {"name": "Disk 1", "model": "Demo SSD 500GB", "size": 500 * gb, "parts": [
            {"label": "D:", "mount": "D:\\", "size": 500 * gb,
             "total": 465 * gb, "used": 400 * gb, "free": 65 * gb, "pct": 86.0}]},
    ]


def wifi_info():
    """(ssid, signal %) from netsh, or ('-', None) when not connected."""
    ssid, sig = "-", None
    try:
        for line in run_hidden(["netsh", "wlan", "show", "interfaces"], 3).splitlines():
            key, _, val = line.partition(" : ")
            key, val = key.strip(), val.strip()
            if key == "SSID":
                ssid = val
            elif key == "Signal" and val.endswith("%"):
                sig = float(val[:-1])
    except Exception:
        pass
    return (ssid, sig) if sig is not None else ("-", None)


class Monitor(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnBottomHint | Qt.Tool
        )
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setWindowTitle("sysmon")
        self.resize(W, H)

        self.demo = DEMO
        self.gpu = Gpu()
        names = list(psutil.net_if_stats())
        self.wifi_if = next((n for n in names if re.search(r"wi-?fi|wlan|wireless", n, re.I)), None)
        self.eth_if = next((n for n in names if n.startswith("Ethernet")), None)
        self.rates = {}

        self.bg_alpha = 90
        self.click_through = False
        self.hist = {k: deque([0.0] * HIST, maxlen=HIST)
                     for k in ("cpu", "ram", "gpu", "vram", "down", "up")}
        self.cores = [0.0] * psutil.cpu_count()
        self.s = {}
        self.ssid = "-"
        self._ssid_t = 0
        self._net = psutil.net_io_counters(pernic=True)
        self._net_t = time.time()
        psutil.cpu_percent(percpu=True)
        self.disks = []
        if self.demo:
            self.disks = demo_disks()
        else:
            threading.Thread(target=self.disk_poll, daemon=True).start()

        t = QTimer(self)
        t.timeout.connect(self.sample)
        t.start(1000)
        self.sample()

    def disk_poll(self):
        while True:
            try:
                self.disks = scan_disks()
            except Exception:
                pass
            time.sleep(15)

    def apply_demo(self):
        import math
        s, t = self.s, time.time()
        self.cores = [max(2, 45 + 40 * math.sin(t * 0.7 + i)) for i in range(len(self.cores))]
        s.update(cpu=sum(self.cores) / len(self.cores), cpu_mhz=3850, cpu_t=58,
                 ram=42.0, ram_used=13.4, ram_total=32, swap_used=0.0,
                 gpu=55 + 30 * math.sin(t * 0.5), vram=38.0, vram_used=3.0, vram_total=8,
                 gpu_t=61, gpu_w=92, gpu_mhz=1340, gpu_fan=1450, wifi=72,
                 eth={"up": True, "speed": 1000.0, "ip": "192.168.1.20"},
                 down=2.4e6 * (1 + math.sin(t)), up=3e5 * (1 + math.cos(t)))
        self.ssid = "HomeWiFi"
        self.eth_if = "Ethernet"
        self.rates = {"Ethernet": (s["down"], s["up"])}

    # ---- data ----
    def sample(self):
        s = self.s
        self.cores = psutil.cpu_percent(percpu=True)
        s["cpu"] = sum(self.cores) / len(self.cores)
        freq = psutil.cpu_freq()
        s["cpu_mhz"] = freq.current if freq else 0
        s["cpu_t"] = None   # not exposed by Windows without a kernel driver

        vm = psutil.virtual_memory()
        s["ram"] = vm.percent
        s["ram_used"] = vm.used / 2**30
        s["ram_total"] = vm.total / 2**30
        sw = psutil.swap_memory()
        s["swap_used"] = sw.used / 2**30

        if self.gpu.ok:
            s.update(self.gpu.read())

        rows = 0
        for d in self.disks:
            rows += 1
            for pt in d["parts"]:
                rows += 1
                if pt.get("mount") and not self.demo:
                    try:
                        u = psutil.disk_usage(pt["mount"])
                        pt.update(total=u.total, used=u.used, free=u.free,
                                  pct=u.percent)
                    except OSError:
                        pt["pct"] = None
        s["eth"] = None
        if self.eth_if:
            st = psutil.net_if_stats().get(self.eth_if)
            carrier = bool(st and st.isup)
            speed = float(st.speed) if carrier and st and st.speed else None
            ip = ""
            if carrier:
                for a in psutil.net_if_addrs().get(self.eth_if, []):
                    if a.family.name == "AF_INET":
                        ip = a.address
            s["eth"] = {"up": carrier, "speed": speed, "ip": ip}
        eth_extra = 22 + (22 if s["eth"] and s["eth"]["up"] else 0) if self.eth_if else 0
        need = 446 + eth_extra + 22 * len(self.disks) + 30 * (rows - len(self.disks))
        if need != self.height():
            self.resize(W, need)

        now = time.time()
        cur = psutil.net_io_counters(pernic=True)
        dt = max(now - self._net_t, 1e-3)
        down = up = 0.0
        self.rates = {}
        for nic in (self.wifi_if, self.eth_if):   # physical links only (no VPN double count)
            c, p = cur.get(nic), self._net.get(nic)
            if c and p:
                down += (c.bytes_recv - p.bytes_recv) / dt
                up += (c.bytes_sent - p.bytes_sent) / dt
                self.rates[nic] = ((c.bytes_recv - p.bytes_recv) / dt,
                                   (c.bytes_sent - p.bytes_sent) / dt)
        self._net, self._net_t = cur, now
        s["down"], s["up"] = down, up

        if self.wifi_if and now - self._ssid_t > 3:
            self._ssid_t = now
            self.ssid, self._sig = wifi_info()
        s["wifi"] = getattr(self, "_sig", None) if self.wifi_if else None

        if self.demo:
            self.apply_demo()
        for k in ("cpu", "ram", "gpu", "vram"):
            self.hist[k].append(s.get(k, 0))
        self.hist["down"].append(down)
        self.hist["up"].append(up)
        self.update()

    # ---- drawing ----
    @staticmethod
    def color(pct):
        if pct < 60:
            return QColor("#5fe3a1")
        if pct < 85:
            return QColor("#ffcf5c")
        return QColor("#ff6b6b")

    @staticmethod
    def temp_color(t):
        if t is None:
            return QColor("#aaaaaa")
        if t < 60:
            return QColor("#5fe3a1")
        if t < 80:
            return QColor("#ffcf5c")
        return QColor("#ff6b6b")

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

    def spark(self, p, x, y, w, h, data, color, maxv=100.0):
        data = list(data)
        maxv = max(maxv, 1e-9)
        path = QPainterPath()
        n = len(data)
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

    def section(self, p, y, title):
        self.text(p, 14, y, title, QColor("#9ad1ff"), bold=True, size=9)
        p.setPen(QPen(QColor(255, 255, 255, 50), 1))
        p.drawLine(80, int(y - 5), W - 14, int(y - 5))

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        s = self.s
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(10, 12, 18, self.bg_alpha))
        p.drawRoundedRect(QRectF(0, 0, W, self.height()), 14, 14)

        iw = W - 28
        y = 26
        self.text(p, 14, y, time.strftime("%H:%M:%S"), size=16, bold=True)
        self.text(p, 0, y, time.strftime("%a %d %b"), QColor("#cccccc"),
                  align=Qt.AlignRight, width=W - 14)

        # CPU
        y += 30
        self.section(p, y, "CPU")
        y += 20
        c = self.color(s["cpu"])
        self.text(p, 14, y, f"{s['cpu']:5.1f}%", c, bold=True, size=13)
        t = s.get("cpu_t")
        self.text(p, 0, y, (f"{t:.0f}°C  " if t else "") + f"{s['cpu_mhz']/1000:.2f}GHz",
                  self.temp_color(t) if t else QColor("#cccccc"),
                  align=Qt.AlignRight, width=W - 14)
        y += 8
        self.spark(p, 14, y, iw, 30, self.hist["cpu"], c)
        y += 38
        n = max(len(self.cores), 1)
        gap = 3 if n <= 16 else 1
        bw = (iw - (n - 1) * gap) / n
        for i, v in enumerate(self.cores):
            bx = 14 + i * (bw + gap)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, 40))
            p.drawRoundedRect(QRectF(bx, y, bw, 22), 2, 2)
            p.setBrush(self.color(v))
            hh = 22 * v / 100
            p.drawRoundedRect(QRectF(bx, y + 22 - hh, bw, hh), 2, 2)
        y += 38

        # RAM
        self.section(p, y, "RAM")
        y += 20
        c = self.color(s["ram"])
        self.text(p, 14, y, f"{s['ram_used']:4.1f}/{s['ram_total']:.0f} GB", c, bold=True)
        self.text(p, 0, y, f"swap {s['swap_used']:.1f}G", QColor("#cccccc"),
                  align=Qt.AlignRight, width=W - 14)
        y += 8
        self.bar(p, 14, y, iw, s["ram"], c)
        y += 26

        # GPU
        self.section(p, y, "GPU")
        y += 20
        if "gpu" in s:
            c = self.color(s["gpu"])
            self.text(p, 14, y, f"{s['gpu']:5.1f}%", c, bold=True, size=13)
            parts = []
            if s.get("gpu_t") is not None:
                parts.append(f"{s['gpu_t']:.0f}°C")
            if s.get("gpu_mhz"):
                parts.append(f"{s['gpu_mhz']:.0f}MHz")
            self.text(p, 0, y, "  ".join(parts), self.temp_color(s.get("gpu_t")),
                      align=Qt.AlignRight, width=W - 14)
            y += 8
            self.spark(p, 14, y, iw, 30, self.hist["gpu"], c)
            y += 44
            self.text(p, 14, y, f"VRAM {s['vram_used']:.1f}/{s['vram_total']:.0f} GB",
                      self.color(s["vram"]))
            extra = []
            if s.get("gpu_w") is not None:
                extra.append(f"{s['gpu_w']:.0f}W")
            if s.get("gpu_fan") is not None:
                extra.append(f"{s['gpu_fan']:.0f}rpm")
            self.text(p, 0, y, "  ".join(extra), QColor("#cccccc"),
                      align=Qt.AlignRight, width=W - 14)
            y += 8
            self.bar(p, 14, y, iw, s["vram"], self.color(s["vram"]))
            y += 26
        else:
            self.text(p, 14, y, "no GPU sensor found", QColor("#aaaaaa"))
            y += 30

        # TEMPS / DISK
        self.section(p, y, "STORAGE")
        y += 6
        for d in self.disks:
            y += 20
            model = f" {d['model'][:14]}" if d["model"] else ""
            self.text(p, 14, y, f"{d['name']}{model}", QColor("#cfd6e0"), bold=True,
                      size=9)
            self.text(p, 0, y, fmt_size(d["size"]), QColor("#cfd6e0"), size=9,
                      align=Qt.AlignRight, width=W - 14)
            for pt in d["parts"]:
                y += 22
                if pt.get("locked"):
                    self.text(p, 14, y, f"{pt['label']}", QColor("#8a8f98"), size=9)
                    self.text(p, 0, y, f"locked · {fmt_size(pt['size'])}",
                              QColor("#8a8f98"), size=9, align=Qt.AlignRight,
                              width=W - 14)
                    y += 6
                    continue
                pct = pt.get("pct")
                if pct is None:
                    self.text(p, 14, y, pt["label"], QColor("#8a8f98"), size=9)
                    y += 6
                    continue
                c = self.color(pct)
                self.text(p, 14, y, f"{pt['label'][:14]} {pct:.0f}%", c, size=9)
                self.text(p, 0, y,
                          f"{fmt_size(pt['free'])} free / {fmt_size(pt['total'])}",
                          QColor("#cccccc"), size=9, align=Qt.AlignRight, width=W - 14)
                y += 6
                self.bar(p, 14, y, iw, pct, c)
        y += 26

        # NETWORK
        self.section(p, y, "NETWORK")
        y += 20
        sig = s.get("wifi")
        if sig is not None:
            wc = self.color(100 - sig)
            self.text(p, 14, y, f"WiFi {self.ssid[:16]}", wc, bold=True)
            self.text(p, 0, y, f"{sig:.0f}%", wc, align=Qt.AlignRight, width=W - 14)
        else:
            self.text(p, 14, y, "WiFi: down", QColor("#aaaaaa"))
        y += 22
        if self.eth_if and s.get("eth") is not None:
            e = s["eth"]
            if e["up"]:
                ec = QColor("#5fe3a1")
                sp = e["speed"]
                spt = (f"{sp/1000:g} Gb/s" if sp and sp >= 1000
                       else f"{sp:.0f} Mb/s" if sp else "up")
                self.text(p, 14, y, f"Eth {self.eth_if}", ec, bold=True)
                self.text(p, 0, y, spt, ec, align=Qt.AlignRight, width=W - 14)
                y += 20
                d, u = self.rates.get(self.eth_if, (0, 0))
                self.text(p, 14, y, f"{e['ip']}", QColor("#cccccc"), size=9)
                self.text(p, 130, y, f"↓{human(d).strip()}", QColor("#7fd0ff"), size=9)
                self.text(p, 0, y, f"↑{human(u).strip()}", QColor("#ffb86b"), size=9,
                          align=Qt.AlignRight, width=W - 14)
            else:
                self.text(p, 14, y, f"Eth {self.eth_if}", QColor("#8a8f98"))
                self.text(p, 0, y, "no cable", QColor("#8a8f98"),
                          align=Qt.AlignRight, width=W - 14)
            y += 22
        peak = max(max(self.hist["down"]), max(self.hist["up"]), 100e3)
        self.text(p, 14, y, f"Σ ↓ {human(s['down'])}", QColor("#7fd0ff"))
        self.text(p, 0, y, f"Σ ↑ {human(s['up'])}", QColor("#ffb86b"),
                  align=Qt.AlignRight, width=W - 14)
        y += 8
        self.spark(p, 14, y, iw, 28, self.hist["down"], QColor("#7fd0ff"), peak)
        self.spark(p, 14, y, iw, 28, self.hist["up"], QColor("#ffb86b"), peak)
        p.end()

    # ---- interaction ----
    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and self.windowHandle():
            self.windowHandle().startSystemMove()

    def contextMenuEvent(self, e):
        m = QMenu(self)
        for label, a in (("Opacity: clear", 0), ("Opacity: light", 60),
                         ("Opacity: medium", 130), ("Opacity: dark", 200)):
            act = QAction(label, m)
            act.triggered.connect(lambda _=False, a=a: self.set_alpha(a))
            m.addAction(act)
        m.addSeparator()
        ct = QAction("Click-through (restart to undo)", m)
        ct.triggered.connect(self.enable_click_through)
        m.addAction(ct)
        q = QAction("Quit", m)
        q.triggered.connect(QApplication.quit)
        m.addAction(q)
        m.exec(e.globalPos())

    def set_alpha(self, a):
        self.bg_alpha = a
        self.update()

    def enable_click_through(self):
        self.setWindowFlag(Qt.WindowTransparentForInput, True)
        self.show()


def main():
    global DEMO
    if sys.platform != "win32":
        sys.exit("This is the Windows port of Sysmon.")
    ap = argparse.ArgumentParser(description="Transparent desktop system monitor (Windows).")
    ap.add_argument("--demo", action="store_true", help="show fake data (screenshots, testing)")
    args, qt_args = ap.parse_known_args()
    DEMO = args.demo
    app = QApplication([sys.argv[0]] + qt_args)
    app.setApplicationName("sysmon")
    w = Monitor()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
