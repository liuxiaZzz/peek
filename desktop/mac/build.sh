#!/bin/bash
set -euo pipefail
src=$(cd "$(dirname "$0")" && pwd)
files=$1
package=$2
arch=$(uname -m)
mkdir -p "$package"
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
app="$stage/Peek.app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
cp "$src/Info.plist" "$app/Contents/"
cp "$src/../../peek.icns" "$app/Contents/Resources/Peek.icns"
ditto "$files/core" "$app/Contents/Resources/core"
ditto "$files/Licenses" "$app/Contents/Resources/Licenses"
swiftc -swift-version 5 -O -target "$arch-apple-macosx13.0" "$src/Peek.swift" -o "$app/Contents/MacOS/Peek"
plutil -lint "$app/Contents/Info.plist"
codesign --force --deep -s - "$app"
codesign --verify --strict --deep "$app"
ln -s /Applications "$stage/Applications"
hdiutil create -quiet -srcfolder "$stage" -volname "Peek" -format UDZO "$package/Peek-macOS-$arch.dmg"
hdiutil verify -quiet "$package/Peek-macOS-$arch.dmg"
ditto "$app" "$files/Peek.app"
