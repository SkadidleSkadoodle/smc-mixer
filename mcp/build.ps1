# Sets up the MCP server's venv (first run) and packs SMC-Mixer.mcpb, then opens it so Claude Desktop installs it.
# Editing smc_server.py later only needs the extension toggled off/on in Claude Desktop > Settings > Extensions.
param([switch]$NoInstall)
$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
if (-not (Test-Path "$here\.venv\Scripts\python.exe")) {
    & py -3.12 -m venv "$here\.venv"
}
& "$here\.venv\Scripts\python.exe" -m pip install --quiet --disable-pip-version-check -r "$here\requirements.txt"
$zip = "$here\SMC-Mixer.zip"; $mcpb = "$here\SMC-Mixer.mcpb"
Remove-Item $zip, $mcpb -ErrorAction SilentlyContinue
# manifest.json uses __REPO__ for the repo folder; fill it in for this machine
$build = "$here\build"; New-Item -ItemType Directory -Force $build | Out-Null
$repo = (Split-Path $here -Parent) -replace '\\', '\\'
(Get-Content "$here\manifest.json" -Raw).Replace("__REPO__", $repo) | Set-Content "$build\manifest.json" -Encoding UTF8
Copy-Item "$here\smc_server.py" "$build\smc_server.py"
Compress-Archive -Path "$build\manifest.json", "$build\smc_server.py" -DestinationPath $zip
Rename-Item $zip $mcpb
Write-Host "Built $mcpb"
if (-not $NoInstall) { Start-Process $mcpb }
