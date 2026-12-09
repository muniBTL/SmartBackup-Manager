#!/bin/zsh
# Build "Smart Backup Manager.app" for macOS.
# Run from the project root on a Mac:   ./packaging/macos/build_macos.sh
# Output: dist/Smart Backup Manager.app
set -euo pipefail
cd "$(dirname "$0")/../.."

PY=${PYTHON:-python3}
if [[ ! -x .venv/bin/python ]]; then
  "$PY" -m venv .venv
fi
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -e ".[build]"

rm -rf build/macos "dist/Smart Backup Manager.app"
.venv/bin/pyinstaller \
  --noconfirm --clean --windowed \
  --name "Smart Backup Manager" \
  --osx-bundle-identifier "com.smartbackup.manager" \
  --workpath build/macos --distpath dist --specpath build/macos \
  --add-data "$PWD/smartbackup/ui:smartbackup/ui" \
  --paths "$PWD" \
  --collect-submodules uvicorn \
  --collect-submodules smartbackup \
  --collect-all webview \
  --hidden-import webview.platforms.cocoa \
  packaging/launcher.py

# A disk image to copy to other Macs: open it and drag the app onto Applications.
STAGE=build/macos/dmg
rm -rf "$STAGE" dist/SmartBackupManager-mac.dmg
mkdir -p "$STAGE"
cp -R "dist/Smart Backup Manager.app" "$STAGE/"
ln -s /Applications "$STAGE/Applications"
hdiutil create -quiet -volname "Smart Backup Manager" -srcfolder "$STAGE" -format UDZO dist/SmartBackupManager-mac.dmg

echo
echo "Built: dist/Smart Backup Manager.app"
echo "       dist/SmartBackupManager-mac.dmg  (for other Macs: Apple Silicon, macOS 14 or newer)"
echo "First run: System Settings > Privacy & Security > Full Disk Access > add Smart Backup Manager,"
echo "so it can read protected folders such as Desktop, Documents and Downloads."
