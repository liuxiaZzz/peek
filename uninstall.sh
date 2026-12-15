#!/usr/bin/env bash
# Remove peek & Peek.app from your user folder. Python packages it may have installed are left alone.
set -euo pipefail
rm -f "${PEEK_BIN:-$HOME/.local/bin}/peek"
rm -rf "${XDG_DATA_HOME:-$HOME/.local/share}/peek"
rm -f "${XDG_DATA_HOME:-$HOME/.local/share}/applications/peek.desktop"
rm -f "${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor/256x256/apps/peek.png"
rm -rf "$HOME/Applications/Peek.app" "$HOME/Desktop/Peek.app"
[[ -w /Applications && -d /Applications/Peek.app ]] && rm -rf /Applications/Peek.app
echo "peek removed."
