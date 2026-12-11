# Launch Powermon for Windows. Creates a private venv on first run (short path avoids
# Windows' 260-character path limit). Usage: .\run.ps1 [--demo] [--setup] [--pin CORNER]
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$venv = Join-Path $env:LOCALAPPDATA "powermon\venv"
$py = Join-Path $venv "Scripts\python.exe"
$pyw = Join-Path $venv "Scripts\pythonw.exe"
if (-not (Test-Path $py)) {
    python -m venv $venv
    & $py -m pip install --quiet -r (Join-Path $here "requirements.txt")
}
# pythonw = no console window; Powermon keeps running in the tray
Start-Process $pyw -ArgumentList (@("`"$here\powermon.py`"") + $args)
