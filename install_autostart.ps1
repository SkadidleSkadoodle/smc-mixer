# Adds (or removes with -Remove) a Startup shortcut that runs the SMC-Mixer bridge hidden at login.
param([switch]$Remove)
$dir = $PSScriptRoot
$py = (& py -3.12 -c "import sys; print(sys.executable)").Trim()   # the Python 3.12 that has requirements.txt
$pyw = Join-Path (Split-Path $py) "pythonw.exe"
$lnk = "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Startup\SMC-Mixer Bridge.lnk"
if ($Remove) { Remove-Item $lnk -ErrorAction SilentlyContinue; "Autostart removed"; return }
$s = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk)
$s.TargetPath = $pyw
$s.Arguments = "`"$dir\smc_bridge.py`""
$s.WorkingDirectory = $dir
$s.Save()
"Autostart added: $lnk"
