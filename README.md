# Windows Powermon & Sysmon

Windows ports of two Linux desktop overlays:

| Folder | Port of | What it does |
|--------|---------|--------------|
| [`powermon-windows`](powermon-windows) | [linux-powermon](https://github.com/kranmal/linux-powermon) | Transparent overlay showing electricity use and cost, with an Energy Saver (Windows power plan) button |
| [`sysmon-windows`](sysmon-windows) | [linux-sysmon](https://github.com/kranmal/linux-sysmon) | Transparent system monitor: CPU, RAM, GPU, storage, network |

Both are a single Python + Qt (PySide6) file. See the `README-WINDOWS.md` in each folder for what changed from the Linux version and where each sensor comes from.

## Run

Requires Windows 10/11 and Python 3.10+.

```powershell
cd powermon-windows   # or sysmon-windows
.\run.ps1             # first run creates a venv in %LOCALAPPDATA%\powermon\venv
.\run.ps1 --demo      # fake data
```

Both share the same virtual environment (`PySide6`, `psutil`).

## Notes

- Powermon's CPU power comes from the Windows "Energy Meter" counter when the CPU exposes it; GPU power is an estimate from GPU load. Other parts and PSU loss are estimates you tune in Settings.
- Sysmon's GPU temperature, fan and clock use the AMD driver library; other GPUs show load and VRAM only. CPU and board temperatures aren't available on Windows without a kernel driver.
