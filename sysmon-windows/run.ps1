# Launch Sysmon for Windows. Shares the private venv used by Powermon (created on first run).
# Usage: .\run.ps1 [--demo]
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$venv = Join-Path $env:LOCALAPPDATA "powermon\venv"
$py = Join-Path $venv "Scripts\python.exe"
$pyw = Join-Path $venv "Scripts\pythonw.exe"
if (-not (Test-Path $py)) {
    python -m venv $venv
    & $py -m pip install --quiet -r (Join-Path $here "requirements.txt")
}
Start-Process $pyw -ArgumentList (@("`"$here\sysmon.py`"") + $args)
