@echo off
rem Opens the SMC Launcher, starting the bridge first if it isn't running (no console window stays open).
curl -s -o nul -m 2 http://127.0.0.1:47910/api/status
if errorlevel 1 (
  start "" pyw -3.12 "%~dp0smc_bridge.py"
  for /l %%i in (1,1,20) do (
    timeout /t 1 /nobreak >nul
    curl -s -o nul -m 1 http://127.0.0.1:47910/api/status && goto open
  )
)
:open
start "" http://127.0.0.1:47910
