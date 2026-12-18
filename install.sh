#!/usr/bin/env bash
# Install Peek Web and the CLI, without sudo.
#   curl -fsSL https://raw.githubusercontent.com/liuxiaZzz/peek/v2/install.sh | bash
#   or: git clone -b v2 https://github.com/liuxiaZzz/peek && peek/install.sh
set -euo pipefail
# Bash 3.2 can partially escape multibyte paths under UTF-8 locales.
quote_path() { local LC_ALL=C; printf '%q' "$1"; }
BRANCH="${PEEK_BRANCH:-v2}"
BIN="${PEEK_BIN:-$HOME/.local/bin}"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
SHARE="$DATA/peek"
here=""
[[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]] && here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OS=$(uname -s)
ICON=""
if [[ -z ${PEEK_NO_DESKTOP:-} ]]; then
  if [[ $OS == Darwin ]]; then ICON=peek.icns
  elif [[ -z ${SSH_CONNECTION:-} && ( -n ${DISPLAY:-}${WAYLAND_DISPLAY:-} || -d "$DATA/applications" ) ]]; then ICON=peek.png
  fi
fi

# Resolve the branch once, then fetch the entire release before changing the installation.
stage=$(mktemp -d "${TMPDIR:-/tmp}/peek-install.XXXXXXXX")
trap 'rm -rf "$stage"' EXIT
if [[ -n $here && -f "$here/peek" ]]; then
  for f in peek peek_server.py peek_hub.html $ICON; do cp "$here/$f" "$stage/$f"; done
else
  nonce=$(date +%s)
  REF=$(curl -fsSL -H 'Accept: application/vnd.github.sha' --max-time 8 \
    "https://api.github.com/repos/liuxiaZzz/peek/commits/$BRANCH?peek=$nonce" 2>/dev/null || true)
  [[ $REF =~ ^[0-9a-f]{40}$ ]] || REF=$BRANCH
  for f in peek peek_server.py peek_hub.html $ICON; do
    curl -fsSL --retry 2 "https://raw.githubusercontent.com/liuxiaZzz/peek/$REF/$f?peek=$nonce" -o "$stage/$f"
  done
fi
version=$(sed -n 's/^VERSION=//p' "$stage/peek")
if [[ -z $version ]] || ! grep -Fqx "VERSION = \"$version\"" "$stage/peek_server.py" || ! grep -Fq '__PEEK_TOKEN__' "$stage/peek_hub.html"; then
  echo "Incomplete or mismatched Peek release. Retry the install or use a fresh clone of $BRANCH." >&2
  exit 1
fi
mkdir -p "$BIN" "$SHARE"
cp "$stage/peek_server.py" "$stage/peek_hub.html" "$SHARE/"
cp "$stage/peek" "$BIN/peek"
chmod +x "$BIN/peek"

# Upgrade only Peek bundles that point at this installation. An unrelated app
# or a different user's shared installation must not be overwritten.
if [[ $ICON == peek.icns ]]; then
  APP_DIR=""
  mkdir -p "$HOME/Applications"
  for app in "$HOME/Applications/Peek Web.app" "$HOME/Applications/Peek Web Viewer.app"; do
    if [[ ! -e $app && ! -L $app ]] ||
       { [[ -d $app && ! -L $app && -w $app ]] &&
         grep -Fq 'io.github.liuxiazzz.peek.web</string>' "$app/Contents/Info.plist" 2>/dev/null &&
         grep -Fxq "launcher=$(quote_path "$BIN/peek")" "$app/Contents/MacOS/Peek" 2>/dev/null; }; then
      APP_DIR=$app
      break
    fi
  done
  [[ -n $APP_DIR ]] || { echo "Both Peek Web app names are taken in ~/Applications. CLI installed at $BIN/peek." >&2; exit 1; }
  mkdir -p "$APP_DIR/Contents/MacOS" "$APP_DIR/Contents/Resources"
  cp "$stage/$ICON" "$APP_DIR/Contents/Resources/Peek.icns"
  cat >"$APP_DIR/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key><string>Peek</string>
  <key>CFBundleIconFile</key><string>Peek.icns</string>
  <key>CFBundleIdentifier</key><string>io.github.liuxiazzz.peek.web</string>
  <key>CFBundleName</key><string>Peek Web</string>
  <key>CFBundleDisplayName</key><string>Peek Web</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleVersion</key><string>$version</string>
  <key>CFBundleShortVersionString</key><string>$version</string>
  <key>LSUIElement</key><true/>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
PLIST
  {
    echo '#!/bin/bash'
    printf 'export XDG_DATA_HOME=%s\n' "$(quote_path "$DATA")"
    printf 'export PATH=%s:/opt/homebrew/bin:/usr/local/bin:"$PATH"\n' "$(quote_path "$BIN")"
    printf 'launcher=%s\n' "$(quote_path "$BIN/peek")"
    cat <<'LAUNCH'
cd "$HOME" || exit 1
log="$HOME/Library/Logs/Peek.log"
mkdir -p "$HOME/Library/Logs"
if ! "$launcher" --app >"$log" 2>&1; then
  /usr/bin/osascript -e 'display alert "Peek could not start" message "See ~/Library/Logs/Peek.log for details. Check Python 3 or reinstall Peek." as critical'
  exit 1
fi
LAUNCH
  } >"$APP_DIR/Contents/MacOS/Peek"
  chmod +x "$APP_DIR/Contents/MacOS/Peek"
  touch "$APP_DIR"
  echo "Peek Web (browser launcher) installed at $APP_DIR"
  # Keep a native desktop shortcut as the single entry point on subsequent CLI upgrades.
  native_id=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$HOME/Desktop/Peek.app/Contents/Info.plist" 2>/dev/null || true)
  if [[ $native_id != io.github.liuxiazzz.peek.desktop ]]; then
    link="$HOME/Desktop/Peek Web.app"
    if [[ -e $link || -L $link ]] && [[ $(readlink "$link" || true) != "$APP_DIR" ]]; then link="$HOME/Desktop/Peek Web Viewer.app"; fi
    if [[ $(readlink "$link" 2>/dev/null || true) != "$APP_DIR" ]]; then
      if ! mkdir -p "$HOME/Desktop" || [[ -e $link || -L $link ]] || ! ln -s "$APP_DIR" "$link"; then
        echo "Could not create a desktop link. Open $APP_DIR in Finder." >&2
      fi
    fi
  fi
elif [[ $ICON == peek.png ]]; then
  ICON_DIR="$DATA/icons/hicolor/256x256/apps"
  DESK_DIR="$DATA/applications"
  mkdir -p "$ICON_DIR" "$DESK_DIR"
  if [[ ! -e $DESK_DIR/peek.desktop ]] || grep -Fq "$BIN/peek" "$DESK_DIR/peek.desktop"; then
    cp "$stage/$ICON" "$ICON_DIR/peek.png"
    cat >"$DESK_DIR/peek.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=Peek Web
Comment=Whole-Slide Pathology Viewer & Annotator
Exec="$BIN/peek" --app
Icon=$ICON_DIR/peek.png
Terminal=false
Categories=Science;MedicalSoftware;Graphics;
DESK
  else echo "Keeping existing $DESK_DIR/peek.desktop" >&2; fi
fi

echo "Peek $version CLI installed at $BIN/peek"
other_peek=$(command -v peek 2>/dev/null || true)
if [[ -n $other_peek && $other_peek != "$BIN/peek" ]]; then
  echo "  NOTE: 'peek' in your current shell points to $other_peek"
  echo "        Run '$BIN/peek' (or 'hash -r' / put $BIN before ${other_peek%/*} in PATH)."
fi
case ":$PATH:" in
  *":$BIN:"*) ;;
  *) echo "  (Optional CLI) Add to ~/.zshrc or ~/.bashrc: export PATH=\"$BIN:\$PATH\"" ;;
esac

if [[ $ICON == peek.icns && -z ${SSH_CONNECTION:-} && -z ${PEEK_NO_LAUNCH:-} ]]; then
  echo "Opening Peek Web..."
  "$BIN/peek" --app
else
  echo "Run peek to open Peek Web."
fi
