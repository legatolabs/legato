#!/usr/bin/env bash
# Build Legato.app from this checkout: the Swift shell, plus a Python engine (this repo, installed editable).
#
#   app/macos/build.sh            # builds app/macos/build/Legato.app
#   app/macos/build.sh --open     # and opens it
#
# The engine is the repo's .venv (made here if missing, with `pip install -e ".[local]"`): edits to legato/ take
# effect the next time the app starts its engine. LEGATO_ENGINE_PYTHON points it at another Python instead.
#
# Signing: macOS ties the Accessibility and Screen Recording permissions to the app's signature. With the same
# certificate on every build they survive rebuilds; with an ad-hoc signature they have to be granted again each time.
# The first "Apple Development" or "Developer ID Application" identity in your keychain is used, then a self-signed
# "Legato Local Signing" one, or LEGATO_SIGN_ID. With no Apple account, `build.sh --make-signing-id` makes that
# self-signed one in your login keychain, once (the first build asks to let codesign use it: Always Allow).
set -euo pipefail

LOCAL_ID="Legato Local Signing"
if [ "${1:-}" = "--make-signing-id" ]; then
  if security find-identity -p codesigning | grep -q "\"$LOCAL_ID\""; then echo "already in your keychain: $LOCAL_ID"; exit 0; fi
  T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
  printf '[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n[dn]\nCN=%s\n[ext]\nbasicConstraints=critical,CA:false\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=critical,codeSigning\n' "$LOCAL_ID" > "$T/cnf"
  /usr/bin/openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -config "$T/cnf" -keyout "$T/key.pem" -out "$T/cert.pem" 2>/dev/null
  /usr/bin/openssl pkcs12 -export -inkey "$T/key.pem" -in "$T/cert.pem" -out "$T/id.p12" -passout pass:legato
  security import "$T/id.p12" -k "$HOME/Library/Keychains/login.keychain-db" -P legato -T /usr/bin/codesign >/dev/null
  echo "made \"$LOCAL_ID\" in your login keychain: builds from now on keep their permissions"
  exit 0
fi

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
OUT="$HERE/build/Legato.app"
VERSION="$(sed -n 's/^version = "\(.*\)"/\1/p' "$REPO/pyproject.toml")"

# ---- engine
PY="${LEGATO_ENGINE_PYTHON:-$REPO/.venv/bin/python}"
supports_engine() {
  "$1" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null
}
if [[ ! -e "$PY" && -z "${LEGATO_ENGINE_PYTHON:-}" ]]; then
  for interpreter in python3 python3.14 python3.13 python3.12 python3.11 python3.10; do
    if supports_engine "$interpreter"; then
      "$interpreter" -m venv "$REPO/.venv"
      break
    fi
  done
fi
if ! supports_engine "$PY"; then
  echo "Legato needs Python 3.10 or newer. Install it and set LEGATO_ENGINE_PYTHON to its venv's Python." >&2
  exit 1
fi
if ! "$PY" -c "import legato.app_engine, pyautogui, Quartz" 2>/dev/null; then
  echo "==> installing legato[local] into $PY"
  "$PY" -m pip install -q -e "$REPO[local]"
fi

# ---- Swift
echo "==> swift build"
(cd "$HERE" && swift build -c release)
BIN="$(cd "$HERE" && swift build -c release --show-bin-path)/Legato"

# ---- bundle
rm -rf "$OUT"
mkdir -p "$OUT/Contents/MacOS" "$OUT/Contents/Resources"
cp "$BIN" "$OUT/Contents/MacOS/Legato"
sed -e "s|@VERSION@|$VERSION|" -e "s|@BUILD@|$(date +%Y%m%d%H%M)|" \
  -e "s|@FEED_URL@||" -e "s|@ED_KEY@||" "$HERE/Info.plist.in" > "$OUT/Contents/Info.plist"   # no updates on this Mac
plutil -replace LegatoEnginePython -string "$PY" "$OUT/Contents/Info.plist"
plutil -replace CFBundleIdentifier -string computer.legato.mac.dev "$OUT/Contents/Info.plist"
# Sparkle, which the app links (updates are off in this build: no feed)
mkdir -p "$OUT/Contents/Frameworks"
ditto "$HERE/.build/artifacts/sparkle/Sparkle/Sparkle.xcframework/macos-arm64_x86_64/Sparkle.framework" \
  "$OUT/Contents/Frameworks/Sparkle.framework"

ICONSET="$HERE/build/AppIcon.iconset"
rm -rf "$ICONSET" && mkdir -p "$ICONSET"
for s in 16 32 128 256 512; do
  sips -z $s $s "$HERE/Resources/AppIcon-1024.png" --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
  sips -z $((s * 2)) $((s * 2)) "$HERE/Resources/AppIcon-1024.png" --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$OUT/Contents/Resources/AppIcon.icns"

# ---- sign
ID="${LEGATO_SIGN_ID:-$(security find-identity -v -p codesigning 2>/dev/null \
  | sed -nE 's/.*"((Developer ID Application|Apple Development): [^"]*)".*/\1/p' | head -1)}"
# not "valid" (-v): a self-signed certificate isn't trusted, and needn't be to keep the same signature
[ -n "$ID" ] || ! security find-identity -p codesigning 2>/dev/null | grep -q "\"$LOCAL_ID\"" || ID="$LOCAL_ID"
if [ -n "$ID" ]; then
  echo "==> signing with $ID"
  codesign --force --deep --sign "$ID" "$OUT"
else
  echo "==> no signing identity: ad-hoc (permissions will need granting again after each build; --make-signing-id stops that)"
  codesign --force --deep --sign - "$OUT"
fi

echo "==> $OUT"
if [ "${1:-}" = "--open" ]; then
  open "$OUT"
fi
