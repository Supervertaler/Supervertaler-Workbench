#!/bin/bash
# =============================================================================
# Supervertaler macOS local (ad-hoc signed) build
# =============================================================================
# Builds a runnable macOS .app + .dmg locally without an Apple Developer ID
# certificate and without notarization (ad-hoc signature). The app is NOT
# notarized: on first launch from Finder use right-click -> Open, or run:
#       xattr -cr /Applications/Supervertaler.app
#
# What it does (mirrors build_macos_signed.sh, minus codesign.env / Developer
# ID / notarytool / create-dmg):
#   1. Ensures okapi-sidecar/dist/okapi-sidecar.jar (v0.2.0) and
#      okapi-sidecar/dist/jre (macOS arm64 JRE) exist, downloading them from
#      the upstream GitHub release assets if missing (sha256 verified).
#   2. Creates .venv-build-macos and installs the app, requirements.txt and
#      PyInstaller.
#   3. Runs PyInstaller with the repo's Supervertaler_macOS.spec.
#   4. Copies the bundled JRE into the .app AFTER PyInstaller (must not be in the
#      spec's datas: PyInstaller relocates libjli.dylib and breaks the JVM).
#   5. Ad-hoc signs everything inside-out (JRE, .so/.dylib, frameworks,
#      QtWebEngineProcess helper, main executable, app bundle).
#   6. Packages a .dmg with hdiutil (create-dmg is not required).
#   7. Smoke-tests the frozen app's headless CLI (--batch --self-test).
#
# Requirements: macOS 13+ on Apple Silicon (arm64), Xcode Command Line Tools,
# Python 3.11+ (set PYTHON=/path/to/python3.11 to override the default).
# This script downloads the macOS arm64 Okapi JRE and refuses to run on Intel
# Macs; see BUILD_MACOS.md for manual JRE options on other architectures.
#
# Usage:
#   ./build_macos_adhoc.sh              # full build + dmg + smoke test
#   ./build_macos_adhoc.sh --rebuild    # force recreate the build venv
# =============================================================================

set -euo pipefail

cd "$(dirname "$0")"

ARCH="$(uname -m)"
if [ "$ARCH" != "arm64" ]; then
    echo "ERROR: build_macos_adhoc.sh supports Apple Silicon (arm64) only."
    echo "  Detected architecture: $ARCH"
    echo "  This script downloads the macOS arm64 Okapi JRE bundle; it cannot run on Intel."
    echo "  On Intel, build the Okapi JRE for x86_64 yourself and use the manual steps"
    echo "  or build_macos_signed.sh (see BUILD_MACOS.md -> 'Okapi sidecar (JAR + JRE)')."
    exit 1
fi

# Pick a Python 3.11+ interpreter when available; PYTHON overrides the choice.
if [ -z "${PYTHON:-}" ]; then
    if [ -x /opt/homebrew/bin/python3.11 ]; then
        PYTHON=/opt/homebrew/bin/python3.11
    elif [ -x /usr/local/bin/python3.11 ]; then
        PYTHON=/usr/local/bin/python3.11
    else
        PYTHON=python3
    fi
fi
VENV_DIR=".venv-build-macos"
APP_PATH="dist/Supervertaler.app"
SIDECAR_DIR="okapi-sidecar/dist"
SIDECAR_JAR="$SIDECAR_DIR/okapi-sidecar.jar"
SIDECAR_JRE="$SIDECAR_DIR/jre"
TOOLCHAIN_DIR=".toolchain"

REBUILD=false
if [ "${1:-}" = "--rebuild" ]; then
    REBUILD=true
fi

# ── Upstream sidecar artifacts (pinned, sha256 from the app source) ──────────
# JAR: same asset modules/okapi_sidecar.py lazy-downloads (INSTALLER_URL_JAR_ONLY).
JAR_URL="https://github.com/Supervertaler/Supervertaler-Workbench/releases/download/v1.10.377/okapi-sidecar-v0.2.0.jar"
JAR_SHA256="e760ae51f2a397aeea4c215ef9dc13251ae020d7161d7b5f01a57f5094d4aae3"
# JRE: macOS arm64 bundle from an older release (v1.9.416). The JAR above is the
# current 0.2.0; the JRE is a self-contained OpenJDK 17 runtime and runs it.
JRE_ZIP_URL="https://github.com/Supervertaler/Supervertaler-Workbench/releases/download/v1.9.416/okapi-sidecar-macos-v0.1.6.zip"
JRE_ZIP_SHA256="66d256b26d544ead89d63d557f94c07d399f5157a4258675a5cecc586f645ab4"

sha256_check() {
    local expected="$1" file="$2"
    local actual
    actual=$(shasum -a 256 "$file" | awk '{print $1}')
    if [ "$actual" != "$expected" ]; then
        echo "ERROR: sha256 mismatch for $file"
        echo "  expected: $expected"
        echo "  actual:   $actual"
        exit 1
    fi
}

# ── Version from pyproject.toml ──────────────────────────────────────────────
VERSION=$(awk '
    /^\[/  { in_project = ($0 == "[project]") }
    in_project && /^[[:space:]]*version[[:space:]]*=/ {
        gsub(/.*=[[:space:]]*"|".*/, "")
        print
        exit
    }
' pyproject.toml)
if [ -z "$VERSION" ]; then
    echo "ERROR: Could not parse version from [project] in pyproject.toml"
    exit 1
fi
echo ""
echo "=== Supervertaler macOS ad-hoc build (v${VERSION}) ==="
echo ""

# ── 1. Okapi sidecar JAR + JRE ──────────────────────────────────────────────
mkdir -p "$TOOLCHAIN_DIR" "$SIDECAR_DIR"

if [ ! -f "$SIDECAR_JAR" ]; then
    echo "Downloading okapi-sidecar.jar (v0.2.0)..."
    curl -fL --retry 3 -o "$TOOLCHAIN_DIR/okapi-sidecar-v0.2.0.jar" "$JAR_URL"
    sha256_check "$JAR_SHA256" "$TOOLCHAIN_DIR/okapi-sidecar-v0.2.0.jar"
    cp "$TOOLCHAIN_DIR/okapi-sidecar-v0.2.0.jar" "$SIDECAR_JAR"
fi
echo "  ✓ JAR:  $SIDECAR_JAR"

if [ ! -d "$SIDECAR_JRE" ]; then
    echo "Downloading macOS arm64 JRE bundle..."
    curl -fL --retry 3 -o "$TOOLCHAIN_DIR/okapi-sidecar-macos-v0.1.6.zip" "$JRE_ZIP_URL"
    sha256_check "$JRE_ZIP_SHA256" "$TOOLCHAIN_DIR/okapi-sidecar-macos-v0.1.6.zip"
    mkdir -p "$TOOLCHAIN_DIR/macos-bundle"
    unzip -q -o "$TOOLCHAIN_DIR/okapi-sidecar-macos-v0.1.6.zip" -d "$TOOLCHAIN_DIR/macos-bundle"
    cp -R "$TOOLCHAIN_DIR/macos-bundle/okapi-sidecar/jre" "$SIDECAR_JRE"
fi
if [ ! -x "$SIDECAR_JRE/bin/java" ]; then
    echo "ERROR: bundled JRE missing at $SIDECAR_JRE/bin/java"
    exit 1
fi
echo "  ✓ JRE:  $SIDECAR_JRE ($("$SIDECAR_JRE/bin/java" -version 2>&1 | head -1))"

# ── 2. Build virtualenv ─────────────────────────────────────────────────────
if [ "$REBUILD" = true ] && [ -d "$VENV_DIR" ]; then
    echo "Removing old build venv..."
    rm -rf "$VENV_DIR"
fi
if [ ! -d "$VENV_DIR" ]; then
    echo "Creating build venv ($PYTHON)..."
    "$PYTHON" -m venv "$VENV_DIR"
fi

# If PYTHONPATH is exported for another Python installation, `pip install -e .`
# silently becomes a no-op and the frozen build is missing packages.
unset PYTHONPATH
# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"

echo "Installing dependencies..."
python -m pip install -q --upgrade pip setuptools wheel pyinstaller
python -m pip install -q -e .
python -m pip install -q -r requirements.txt

# ── 3. Build the .app bundle ────────────────────────────────────────────────
if [ ! -f "assets/icon.icns" ]; then
    echo "ERROR: assets/icon.icns missing (it is tracked in the repo)"
    exit 1
fi

echo ""
echo "=== Building .app bundle ==="
pyinstaller Supervertaler_macOS.spec --noconfirm --clean

if [ ! -d "$APP_PATH" ]; then
    echo "ERROR: Build failed — $APP_PATH not found."
    exit 1
fi

# ── 4. Fix framework layout + copy bundled JRE after PyInstaller ────────────
# PyInstaller 6.x puts datas under Contents/Resources and symlinks
# Contents/Frameworks/<name> -> ../Resources/<name>.
find "$APP_PATH/Contents/Frameworks" -path "*/Versions/Resources" -type d \
    -exec rm -rf {} + 2>/dev/null || true

SIDECAR_IN_APP="$APP_PATH/Contents/Resources/okapi-sidecar"
echo "Copying bundled JRE into the app..."
if [ -d "$SIDECAR_IN_APP/jre" ]; then
    rm -rf "$SIDECAR_IN_APP/jre"
fi
cp -R "$SIDECAR_JRE" "$SIDECAR_IN_APP/jre"

# ── 5. Ad-hoc code signing (inside-out, no --timestamp, no hardened runtime) ─
# Hardened runtime (--options runtime) is meant for Developer ID signatures;
# ad-hoc signing without it runs locally without Gatekeeper/notarization.
echo ""
echo "=== Ad-hoc code signing ==="

find "$APP_PATH" -type f -name "*.dylib" -print0 | while IFS= read -r -d '' f; do
    codesign --force --sign - "$f"
done

echo "Signing .so libraries..."
find "$APP_PATH" -type f -name "*.so" -print0 | while IFS= read -r -d '' f; do
    codesign --force --sign - "$f"
done

JRE_DIR="$SIDECAR_IN_APP/jre"
echo "Signing bundled JRE executables..."
find "$JRE_DIR" -type f -perm +111 -exec file {} \; 2>/dev/null \
    | grep "Mach-O" | cut -d: -f1 \
    | while IFS= read -r f; do
        [ -n "$f" ] && codesign --force --sign - "$f"
    done

WEBENGINE_HELPER="$APP_PATH/Contents/Frameworks/PyQt6/Qt6/lib/QtWebEngineCore.framework/Versions/A/Helpers/QtWebEngineProcess.app"
if [ -d "$WEBENGINE_HELPER" ]; then
    echo "Signing QtWebEngineProcess helper..."
    codesign --force --sign - "$WEBENGINE_HELPER/Contents/MacOS/QtWebEngineProcess"
    codesign --force --sign - "$WEBENGINE_HELPER"
fi

echo "Signing frameworks..."
find "$APP_PATH/Contents/Frameworks" -name "*.framework" -type d -depth -print0 \
    | while IFS= read -r -d '' f; do
        codesign --force --sign - "$f"
    done

codesign --force --sign - "$APP_PATH/Contents/MacOS/Supervertaler"
codesign --force --sign - "$APP_PATH"

echo "Verifying signature..."
codesign --verify --deep --strict --verbose=2 "$APP_PATH"
# Some bundled JRE files are read-only, so xattr -cr may report permission
# errors on them; that is harmless for a locally built (non-quarantined) app.
xattr -cr "$APP_PATH" 2>/dev/null || true
echo "  ✓ Ad-hoc signature valid"

# ── 6. Create DMG with hdiutil ──────────────────────────────────────────────
DMG_PATH="dist/Supervertaler-v${VERSION}-macOS.dmg"
STAGE=$(mktemp -d)
cp -R "$APP_PATH" "$STAGE/"
ln -s /Applications "$STAGE/Applications"

echo ""
echo "=== Creating DMG ==="
rm -f "$DMG_PATH"
hdiutil create \
    -volname "Supervertaler" \
    -srcfolder "$STAGE" \
    -ov -format UDZO \
    "$DMG_PATH"
rm -rf "$STAGE"
hdiutil verify "$DMG_PATH" >/dev/null
echo "  ✓ DMG verified: $DMG_PATH ($(du -h "$DMG_PATH" | cut -f1))"

# ── 7. Smoke test (headless CLI, no GUI window) ────────────────────────────
echo ""
echo "=== Smoke test (headless --batch --self-test) ==="
SMOKE_DIR=$(mktemp -d)
cat > "$SMOKE_DIR/job.json" <<'JSON'
{"segments": [{"id": 1, "source": "Hello world."}, {"id": 2, "source": "Second segment."}], "sourceLang": "en", "targetLang": "nl"}
JSON
"$APP_PATH/Contents/MacOS/Supervertaler" \
    --batch "$SMOKE_DIR/job.json" \
    --out "$SMOKE_DIR/out.tmx" \
    --self-test
echo "  ✓ Headless smoke test passed"

echo ""
echo "========================================"
echo "  Build complete"
echo "========================================"
echo "  App:  $(pwd)/$APP_PATH"
echo "  DMG:  $(pwd)/$DMG_PATH"
echo "  Sign: ad-hoc (NOT notarized)"
echo ""
echo "To run:   open \"$APP_PATH\""
echo "First launch from Finder: right-click -> Open, or: xattr -cr \"$APP_PATH\""
