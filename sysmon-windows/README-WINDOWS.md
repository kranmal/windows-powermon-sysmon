# Sysmon for Windows

Windows port of Linux Sysmon. Run with `.\run.ps1` (`--demo` for fake data). Drag to move, right-click for opacity / click-through / quit.

| Section | Windows source |
|---------|----------------|
| CPU usage, frequency, per-thread, RAM, swap | psutil |
| CPU / board / NVMe temperature | **not shown**: Windows exposes them only through a kernel driver (e.g. HWiNFO, LibreHardwareMonitor) |
| GPU load, VRAM used | Windows GPU performance counters |
| GPU temperature, clock, fan | AMD driver library (`atiadlxx`, Overdrive 5). Other GPUs show load + VRAM only |
| VRAM size | display-driver registry key (not capped at 4 GB) |
| Storage | PowerShell `Get-Disk` / `Get-Partition` (refreshed every 15 s), usage from psutil |
| Wi-Fi SSID / signal | `netsh wlan show interfaces` (English Windows) |
| Ethernet | psutil (link state, speed, IP). Traffic totals count Wi-Fi + Ethernet only, so VPN tunnels aren't double counted |

Removed from the Linux version: the systemd service start/stop toggle (no Windows equivalent that works without admin rights).
