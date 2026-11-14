# Opens a Chromium browser's extensions page so you can load the SMC Tab Volume extension (browsers only allow this
# by hand). The same extension folder works in Chrome, Brave and Edge, and the bridge can link several at once.
#   .\install_extension.ps1              Chrome
#   .\install_extension.ps1 -Browser brave
#   .\install_extension.ps1 -Browser edge
param([ValidateSet("chrome", "brave", "edge")][string]$Browser = "chrome")
$ext = Join-Path $PSScriptRoot "chrome-extension"
$apps = @{
    chrome = @{ exe = "chrome.exe"; page = "chrome://extensions"; name = "Chrome" }
    brave  = @{ exe = "brave.exe";  page = "brave://extensions";  name = "Brave" }
    edge   = @{ exe = "msedge.exe"; page = "edge://extensions";   name = "Edge" }
}
$b = $apps[$Browser]
Set-Clipboard -Value $ext
Start-Process $b.exe $b.page
Write-Host ""
Write-Host "In the $($b.name) tab that just opened:"
Write-Host "  1. Turn on 'Developer mode' (top right)."
Write-Host "  2. Click 'Load unpacked' and paste this folder path (already on your clipboard):"
Write-Host "     $ext"
Write-Host "  3. Optional: pin 'SMC Tab Volume' to the toolbar to see per-tab levels on its badge."
Write-Host ""
Write-Host "Tabs that were already open start reacting the first time the mixer touches them."
