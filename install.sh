#!/usr/bin/env bash
# Install peek + Peek Desktop App into your user folder (no sudo):
#   curl -fsSL https://raw.githubusercontent.com/liuxiaZzz/peek/v2/install.sh | bash
#   or: git clone -b v2 https://github.com/liuxiaZzz/peek && peek/install.sh
set -euo pipefail
BRANCH="${PEEK_BRANCH:-v2}"
REF=$(curl -fsSL -H "User-Agent: peek-installer" -H "Accept: application/vnd.github.sha" --max-time 5 "https://api.github.com/repos/liuxiaZzz/peek/commits/$BRANCH" 2>/dev/null || true)
[[ $REF =~ ^[0-9a-f]{40}$ ]] || REF=$BRANCH
RAW="https://raw.githubusercontent.com/liuxiaZzz/peek/$REF"
BIN="${PEEK_BIN:-$HOME/.local/bin}"
SHARE="${XDG_DATA_HOME:-$HOME/.local/share}/peek"
here=""
[[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]] && here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

mkdir -p "$BIN" "$SHARE"
if [[ -n $here && -f "$here/peek" && -f "$here/peek_server.py" && -f "$here/peek_hub.html" ]]; then
  cp "$here/peek" "$BIN/peek"
  cp "$here/peek_server.py" "$SHARE/peek_server.py"
  cp "$here/peek_hub.html" "$SHARE/peek_hub.html"
else
  curl -fsSL "$RAW/peek" -o "$BIN/peek"
  curl -fsSL "$RAW/peek_server.py" -o "$SHARE/peek_server.py"
  curl -fsSL "$RAW/peek_hub.html" -o "$SHARE/peek_hub.html"
fi
chmod +x "$BIN/peek"

find_py3() {
  local p
  for p in \
    "$HOME"/miniconda3/bin/python3 "$HOME"/anaconda3/bin/python3 \
    "$HOME"/miniforge3/bin/python3 "$HOME"/mambaforge/bin/python3 \
    /opt/homebrew/Caskroom/miniforge/base/bin/python3 \
    /opt/anaconda3/bin/python3 /opt/miniconda3/bin/python3 \
    /opt/homebrew/bin/python3 /usr/local/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/Current/bin/python3; do
    [[ -x "$p" ]] && { printf '%s\n' "$p"; return 0; }
  done
  local sys_py; sys_py=$(command -v python3 2>/dev/null || true)
  if [[ -n $sys_py && $sys_py != "/usr/bin/python3" && -x $sys_py ]]; then
    printf '%s\n' "$sys_py"; return 0
  fi
  if [[ -x /usr/bin/python3 ]]; then
    if [[ $(uname -s) != Darwin ]] || xcode-select -p >/dev/null 2>&1; then
      printf '%s\n' /usr/bin/python3; return 0
    fi
  fi
  return 1
}

PY3=$(find_py3 || true)

# Build native macOS Peek.app bundle (or Linux .desktop entry)
if [[ $(uname -s) == Darwin && -z ${PEEK_NO_DESKTOP:-} ]]; then
  if [[ -w /Applications ]]; then APP_BASE="/Applications"
  else APP_BASE="$HOME/Applications"; mkdir -p "$APP_BASE"; fi
  APP_DIR="$APP_BASE/Peek.app"
  mkdir -p "$APP_DIR/Contents/MacOS" "$APP_DIR/Contents/Resources"
  [[ -n $PY3 ]] && "$PY3" "$SHARE/peek_server.py" --make-icons "$APP_DIR/Contents/Resources" 2>/dev/null || true
  cat >"$APP_DIR/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key><string>Peek</string>
  <key>CFBundleIconFile</key><string>Peek</string>
  <key>CFBundleIdentifier</key><string>io.github.liuxiazzz.peek</string>
  <key>CFBundleName</key><string>Peek</string>
  <key>CFBundleDisplayName</key><string>Peek</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>2.0.0</string>
  <key>LSUIElement</key><true/>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
PLIST
  cat >"$APP_DIR/Contents/MacOS/Peek" <<LAUNCH
#!/usr/bin/env bash
export PATH="$BIN:\$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:\$PATH"
exec "$BIN/peek" --app
LAUNCH
  chmod +x "$APP_DIR/Contents/MacOS/Peek"
  touch "$APP_DIR" 2>/dev/null || true
  if [[ -d "$HOME/Desktop" ]]; then
    ln -sfn "$APP_DIR" "$HOME/Desktop/Peek.app" 2>/dev/null || true
  fi
  printf '\033[38;2;228;139;180m✓\033[0m Peek Desktop App installed: %s\n' "$APP_DIR"
elif [[ -z ${SSH_CONNECTION:-} && -z ${PEEK_NO_DESKTOP:-} && ( -n ${DISPLAY:-}${WAYLAND_DISPLAY:-} || -d "${XDG_DATA_HOME:-$HOME/.local/share}/applications" ) ]]; then
  ICON_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor/256x256/apps"
  DESK_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
  mkdir -p "$ICON_DIR" "$DESK_DIR"
  [[ -n $PY3 ]] && "$PY3" "$SHARE/peek_server.py" --make-icons "$SHARE" 2>/dev/null || true
  [[ -f "$SHARE/peek.png" ]] && cp "$SHARE/peek.png" "$ICON_DIR/peek.png"
  cat >"$DESK_DIR/peek.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=Peek
Comment=Whole-Slide Pathology Viewer & Annotator
Exec=$BIN/peek --app
Icon=$ICON_DIR/peek.png
Terminal=false
Categories=Science;MedicalSoftware;Graphics;
DESK
fi

printf '\033[38;2;228;139;180m✓\033[0m peek CLI installed: %s\n' "$BIN/peek"
case ":$PATH:" in
  *":$BIN:"*) ;;
  *) echo "  (Optional CLI) Add to ~/.zshrc or ~/.bashrc: export PATH=\"$BIN:\$PATH\"" ;;
esac

if [[ $(uname -s) == Darwin && -z ${SSH_CONNECTION:-} && -z ${PEEK_NO_LAUNCH:-} ]]; then
  echo "  Opening Peek App window (double-click Peek on your Desktop or Applications next time)..."
  "$BIN/peek" --app >/dev/null 2>&1 || true
else
  echo "  Double-click the Peek App icon, or run: peek"
fi
