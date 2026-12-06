#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
app="$tmp/LegatoQuitFixture.app/Contents"
mkdir -p "$app/MacOS"
cat > "$app/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>computer.legato.tests.quitfixture</string>
<key>CFBundleName</key><string>LegatoQuitFixture</string>
<key>CFBundleExecutable</key><string>LegatoQuitFixture</string>
<key>CFBundlePackageType</key><string>APPL</string>
</dict></plist>
PLIST
swiftc -parse-as-library Fixture.swift -o "$app/MacOS/LegatoQuitFixture"
swiftc -parse-as-library ../../Sources/Legato/System/AppQuit.swift Runner.swift -o "$tmp/check"
"$tmp/check" "$app/MacOS/LegatoQuitFixture"
