#!/usr/bin/env bash
# Leave Python packages, working data and unrelated apps/shortcuts alone.
set -euo pipefail
# Bash 3.2 can partially escape multibyte paths under UTF-8 locales.
quote_path() { local LC_ALL=C; printf '%q' "$1"; }
BIN="${PEEK_BIN:-$HOME/.local/bin}"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
if [[ -z ${PEEK_NO_DESKTOP:-} ]]; then
  for app in "$HOME/Applications/Peek Web.app" "$HOME/Applications/Peek Web Viewer.app" "$HOME/Applications/Peek.app" /Applications/Peek.app "$HOME/Applications/Peek Viewer.app"; do
    if [[ -d $app && ! -L $app && -w $app ]] && grep -Fq -e 'io.github.liuxiazzz.peek</string>' -e 'io.github.liuxiazzz.peek.web</string>' "$app/Contents/Info.plist" 2>/dev/null &&
       grep -Fq -e "launcher=$(quote_path "$BIN/peek")" -e "exec \"$BIN/peek\" --app" "$app/Contents/MacOS/Peek" 2>/dev/null; then
      for link in "$HOME/Desktop/Peek Web.app" "$HOME/Desktop/Peek Web Viewer.app" "$HOME/Desktop/Peek.app" "$HOME/Desktop/Peek Viewer.app"; do
        if [[ -L $link && $(readlink "$link") == "$app" ]]; then rm -f "$link"; fi
      done
      rm -rf "$app"
    fi
  done
  if grep -Fq "$BIN/peek" "$DATA/applications/peek.desktop" 2>/dev/null; then
    rm -f "$DATA/applications/peek.desktop" "$DATA/icons/hicolor/256x256/apps/peek.png"
  fi
fi
if grep -Fq 'github.com/liuxiaZzz/peek' "$BIN/peek" 2>/dev/null; then rm -f "$BIN/peek"; fi
if [[ ! -L $DATA/peek ]]; then
  rm -f "$DATA/peek/peek_server.py" "$DATA/peek/peek_hub.html" "$DATA/peek/peek.png"
  rmdir "$DATA/peek" 2>/dev/null || true
fi
echo "peek removed."
