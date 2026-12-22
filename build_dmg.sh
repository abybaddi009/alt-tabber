#!/usr/bin/env bash
# Build Alt-Tabber.app and package it into a .dmg using uv + PyInstaller.
#
# Usage:
#   ./build_dmg.sh            # build + package, clean dist/
#   ./build_dmg.sh --no-clean # skip cleaning dist/
#
# Signing / notarization for distribution outside the App Store:
#   SIGN_IDENTITY="Developer ID Application: Name (TEAMID)" \
#   NOTARY_PROFILE="alttabber-notary" \
#     ./build_dmg.sh
#
# If SIGN_IDENTITY is unset, the app is ad-hoc signed so it runs locally,
# but Gatekeeper will block it on other Macs after download.
#
set -euo pipefail

APP_NAME="Alt-Tabber"
BUNDLE_ID="dev.baddi.abhishek.AltTabber"
SPEC="AltTabber.spec"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SIGN_IDENTITY="${SIGN_IDENTITY:--}"
NOTARY_PROFILE="${NOTARY_PROFILE:-}"

cd "$ROOT_DIR"

CLEAN=1
if [[ "${1:-}" == "--no-clean" ]]; then
  CLEAN=0
fi

echo "==> Building ${APP_NAME}.app with PyInstaller (via uv)"
if [[ "$CLEAN" -eq 1 ]]; then
  rm -rf build dist
  uv run --group build python -m PyInstaller --noconfirm --clean "$SPEC"
else
  uv run --group build python -m PyInstaller --noconfirm "$SPEC"
fi

APP_PATH="dist/${APP_NAME}.app"
if [[ ! -d "$APP_PATH" ]]; then
  echo "error: ${APP_PATH} was not created" >&2
  exit 1
fi

# Stamp the bundle identifier on the Info.plist so the .dmg carries the
# canonical reverse-DNS id even if the spec's value drifted.
echo "==> Setting CFBundleIdentifier to ${BUNDLE_ID}"
plutil -replace CFBundleIdentifier -string "$BUNDLE_ID" \
  "${APP_PATH}/Contents/Info.plist"

echo "==> Signing ${APP_NAME}.app (identity: ${SIGN_IDENTITY})"
if [[ "$SIGN_IDENTITY" == "-" ]]; then
  codesign --force --deep --sign - "$APP_PATH"
else
  codesign --force --deep --options runtime --timestamp \
    --sign "$SIGN_IDENTITY" "$APP_PATH"
fi
codesign --verify --deep --strict --verbose=2 "$APP_PATH"

if [[ -n "$NOTARY_PROFILE" ]]; then
  if [[ "$SIGN_IDENTITY" == "-" ]]; then
    echo "error: NOTARY_PROFILE requires a Developer ID SIGN_IDENTITY" >&2
    exit 1
  fi
  echo "==> Notarizing ${APP_NAME}.app"
  APP_ZIP="$(mktemp -u -t alttabber_app).zip"
  ditto -c -k --keepParent "$APP_PATH" "$APP_ZIP"
  xcrun notarytool submit "$APP_ZIP" \
    --keychain-profile "$NOTARY_PROFILE" --wait
  rm -f "$APP_ZIP"
  echo "==> Stapling app notarization ticket"
  xcrun stapler staple "$APP_PATH"
  xcrun stapler validate "$APP_PATH"
fi

VERSION="${VERSION:-$(plutil -extract CFBundleShortVersionString raw \
  "${APP_PATH}/Contents/Info.plist" 2>/dev/null || echo 0.1.0)}"
DMG_NAME="${APP_NAME}-${VERSION}.dmg"
DMG_PATH="dist/${DMG_NAME}"
rm -f "$DMG_PATH"

echo "==> Creating ${DMG_NAME}"
# Create a read-write DMG, copy the app, then convert to a compressed
# read-only image for distribution.
STAGING_DIR="$(mktemp -d -t alttabber_dmg)"
trap 'rm -rf "$STAGING_DIR"' EXIT

cp -R "$APP_PATH" "$STAGING_DIR/"
ln -s /Applications "$STAGING_DIR/Applications"

RW_DMG="$(mktemp -u -t alttabber_rw).dmg"
hdiutil create -volname "$APP_NAME" -srcfolder "$STAGING_DIR" \
  -fs HFS+ -size 200m "$RW_DMG" -quiet
hdiutil convert "$RW_DMG" -format UDZO -imagekey zlib-level=9 \
  -o "$DMG_PATH" -quiet
rm -f "$RW_DMG"

if [[ "$SIGN_IDENTITY" != "-" ]]; then
  echo "==> Signing ${DMG_NAME}"
  codesign --force --timestamp --sign "$SIGN_IDENTITY" "$DMG_PATH"
fi

if [[ -n "$NOTARY_PROFILE" ]]; then
  echo "==> Submitting ${DMG_NAME} for notarization"
  xcrun notarytool submit "$DMG_PATH" \
    --keychain-profile "$NOTARY_PROFILE" --wait
  echo "==> Stapling notarization ticket"
  xcrun stapler staple "$DMG_PATH"
  xcrun stapler validate "$DMG_PATH"
elif [[ "$SIGN_IDENTITY" != "-" ]]; then
  echo "warning: DMG is signed but not notarized; set NOTARY_PROFILE." >&2
else
  echo "warning: ad-hoc signed build; Gatekeeper blocks this on other Macs." >&2
  echo "         Create a Developer ID Application cert and set SIGN_IDENTITY." >&2
fi

echo "==> Done: ${DMG_PATH}"
