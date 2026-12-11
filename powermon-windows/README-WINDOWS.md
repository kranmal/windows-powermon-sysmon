# Powermon for Windows

Windows port of Linux Powermon. Run with `.\run.ps1` (add `--demo` for fake data, `--setup` to re-enter the tariff, `--pin bottom-right` for an always-on-top corner overlay).

## What changed from the Linux version

| Part | Linux | Windows |
|------|-------|---------|
| CPU power | zenergy / RAPL in `/sys` | Windows "Energy Meter" counter (`RAPL_Package0_PKG`) via PDH. Falls back to a load-based estimate (`CPU*`) if the counter is missing |
| GPU power | amdgpu hwmon watts | **Estimated** (`GPU*`): busiest GPU engine load scaled between ~5 % of "GPU max power" and that max. Set the max in Settings (default 185 W, RX 580) |
| Energy Saver | `pkexec` helper writes sysfs | Switches the Windows power plan to **Power saver** and restores the previous plan. No admin needed. Does not touch the GPU |
| Config / data | `~/.config`, `~/.local/share` | `%APPDATA%\powermon`, `%LOCALAPPDATA%\powermon` |
| Pinning | X11 bypass hint | always-on-top corner window |

Accuracy: CPU is measured; GPU, "other" and PSU loss are estimates. Compare against a plug-in meter once and tune "Other" watts.
