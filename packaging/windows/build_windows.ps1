# Build SmartBackupManager.exe for Windows 10/11.
# Run from the project root in PowerShell:   .\packaging\windows\build_windows.ps1
# Needs Python 3.9+ from python.org (tick "Add python.exe to PATH").
# The window uses Microsoft Edge WebView2, which Windows 11 includes (Windows 10: install the
# "Evergreen WebView2 Runtime" from Microsoft if the window does not open).
# Output: dist\SmartBackupManager\SmartBackupManager.exe
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..\..")

if (-not (Test-Path ".venv-win\Scripts\python.exe")) {
    py -3 -m venv .venv-win
}
.\.venv-win\Scripts\python.exe -m pip install -q --upgrade pip
.\.venv-win\Scripts\python.exe -m pip install -q -e ".[build]"

if (Test-Path "build\windows") { Remove-Item -Recurse -Force "build\windows" }
if (Test-Path "dist\SmartBackupManager") { Remove-Item -Recurse -Force "dist\SmartBackupManager" }

$ui = Join-Path (Get-Location) "smartbackup\ui"
.\.venv-win\Scripts\pyinstaller.exe `
    --noconfirm --clean --windowed `
    --name "SmartBackupManager" `
    --workpath build\windows --distpath dist --specpath build\windows `
    --add-data "${ui};smartbackup\ui" `
    --paths (Get-Location).Path `
    --collect-submodules uvicorn `
    --collect-submodules smartbackup `
    --collect-all webview `
    --hidden-import webview.platforms.edgechromium `
    --hidden-import clr_loader `
    packaging\launcher.py

Write-Host ""
Write-Host "Built: dist\SmartBackupManager\SmartBackupManager.exe"
Write-Host "Copy the whole dist\SmartBackupManager folder to keep the app together."
