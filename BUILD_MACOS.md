# Building Supervertaler on macOS

This guide builds Supervertaler Workbench as a native macOS `.app` bundle and a `.dmg` disk image from the current repository.

There are two build paths:

| Path | Script | Signing | Use for |
| --- | --- | --- | --- |
| Ad-hoc (no Apple Developer account) | `build_macos_adhoc.sh` | Ad-hoc (`codesign --sign -`) | Local use, testing |
| Signed and notarized | `build_macos_signed.sh` | Developer ID + Apple notarization | Distribution |

Both scripts use `Supervertaler_macOS.spec` from the repository root and read the version from `[project] version` in `pyproject.toml`.

## Prerequisites

- **macOS 13 (Ventura)** or later on **Apple Silicon (arm64)**. `build_macos_adhoc.sh` downloads an arm64 Okapi JRE and stops with an error on Intel Macs. Builds are architecture-specific; there is no universal binary. For Intel builds, build the sidecar JRE for x86_64 yourself (see section 2) or omit the bundled JRE and use system Java.
- **Python 3.11** (recommended; `pyproject.toml` requires 3.10+)
- **Git**
- **Xcode Command Line Tools**: `xcode-select --install`
- `create-dmg` only for the signed script (`brew install create-dmg`). The ad-hoc script uses the built-in `hdiutil`.

Install Python 3.11 if needed:

```bash
brew install python@3.11
python3 --version   # the build scripts default to python3; set PYTHON=/opt/homebrew/bin/python3.11 to pick one explicitly
```

## 1. Clone the repository

```bash
git clone https://github.com/Supervertaler/Supervertaler-Workbench.git
cd Supervertaler-Workbench
```

`Supervertaler_macOS.spec` is tracked in the repository. You do not need to create it.

## 2. Okapi sidecar (JAR + JRE)

`Supervertaler_macOS.spec` bundles `okapi-sidecar/dist/okapi-sidecar.jar`, and the build copies `okapi-sidecar/dist/jre` into the app after PyInstaller has finished (see step 5.3). Both are large binaries and are not committed to git.

`build_macos_adhoc.sh` downloads them from GitHub release assets into `.toolchain/` and copies them to `okapi-sidecar/dist/`, verifying the SHA-256 of each download:

- `okapi-sidecar-v0.2.0.jar` from release `v1.10.377`
- `okapi-sidecar-macos-v0.1.6.zip` from release `v1.9.416` (contains the macOS arm64 JRE)

The downloaded JRE bundle is **arm64 only**, so `build_macos_adhoc.sh` is limited to Apple Silicon Macs. On Intel, build the JRE locally with the command below instead.

To build the sidecar yourself instead (needs JDK 17+ and Maven 3.8+):

```bash
cd okapi-sidecar
JAVA_HOME=$(/usr/libexec/java_home -v 17) bash build.sh --jlink
cd ..
```

This creates `okapi-sidecar/dist/okapi-sidecar.jar` and `okapi-sidecar/dist/jre`.

If no JRE is bundled, the app still starts, but the Okapi sidecar (DOCX, XLSX, PPTX, HTML, IDML, XLIFF, TMX and PO import/export) needs a system Java (`JAVA_HOME` or `java` on `PATH`).

## 3. Ad-hoc build (no Apple Developer account)

```bash
./build_macos_adhoc.sh
```

Options:

- `--rebuild` recreates the `.venv-build-macos` virtual environment first.
- `PYTHON=/opt/homebrew/bin/python3.11 ./build_macos_adhoc.sh` picks the Python used for the build venv.

The script:

1. Ensures the Okapi sidecar JAR and JRE are present (downloads and SHA-256-verifies them if missing).
2. Creates `.venv-build-macos` and installs `-e .`, `requirements.txt` and PyInstaller.
3. Runs `pyinstaller Supervertaler_macOS.spec --noconfirm --clean`.
4. Copies the JRE into `dist/Supervertaler.app/Contents/Resources/okapi-sidecar/jre` (PyInstaller 6.x puts spec `datas` under `Contents/Resources` and creates `Contents/Frameworks/okapi-sidecar` as a symlink to it).
5. Ad-hoc signs the JRE, `.so`/`.dylib` files, frameworks, `QtWebEngineProcess`, the main executable and the bundle, then verifies the signature.
6. Creates `dist/Supervertaler-v<version>-macOS.dmg` with `hdiutil` and verifies it.
7. Runs a headless smoke test (`--batch ... --self-test`).

Outputs:

- `dist/Supervertaler.app`
- `dist/Supervertaler-v<version>-macOS.dmg`

An ad-hoc signature is not notarized, so Gatekeeper rejects the app on the first launch from Finder. Either right-click the app and choose **Open**, or clear the quarantine flag:

```bash
xattr -cr /Applications/Supervertaler.app
```

To run the freshly built app:

```bash
open dist/Supervertaler.app
```

## 4. Signed and notarized build (distribution)

Requirements:

- Apple Developer Program membership
- A **Developer ID Application** certificate in the Keychain (`security find-identity -v -p codesigning`)
- A `notarytool` keychain profile:

  ```bash
  xcrun notarytool store-credentials "supervertaler-notarize" \
      --apple-id "you@example.com" \
      --team-id "YOURTEAMID" \
      --password "xxxx-xxxx-xxxx-xxxx"
  ```

- `codesign.env` created from the example and filled in (`CODESIGN_IDENTITY`, `NOTARIZE_PROFILE`, `TEAM_ID`):

  ```bash
  cp codesign.env.example codesign.env
  ```

- `create-dmg` (`brew install create-dmg`)

Build:

```bash
./build_macos_signed.sh                  # build, sign, DMG, notarize, staple
./build_macos_signed.sh --skip-notarize  # build and sign only
./build_macos_signed.sh --upload         # also upload the DMG to the latest release
./build_macos_signed.sh --upload v1.10.383
./build_macos_signed.sh --clean          # recreate the build venv
```

The script builds `dist/Supervertaler.app`, signs every nested component with the Developer ID identity and hardened runtime using `Supervertaler.entitlements` and `Supervertaler_webengine_helper.entitlements`, creates `dist/Supervertaler-v<version>-macOS.dmg`, notarizes it with Apple and staples the ticket.

## 5. Manual build steps

These are the steps both scripts perform, if you prefer to run them by hand.

### 5.1 Build virtual environment

```bash
/opt/homebrew/bin/python3.11 -m venv .venv-build-macos
source .venv-build-macos/bin/activate

# If your shell exports PYTHONPATH for another Python installation, clear it:
# pip then skips installing packages that it thinks are already available.
unset PYTHONPATH

pip install --upgrade pip setuptools wheel pyinstaller
pip install -e .
pip install -r requirements.txt   # adds macOS-only deps such as pyobjc-framework-Cocoa
```

`build-constraints.txt` contains exact versions for the Windows build (it includes Windows-only packages), so do not use it on macOS.

### 5.2 Build the app

```bash
pyinstaller Supervertaler_macOS.spec --noconfirm --clean
```

### 5.3 Copy the bundled JRE

The JRE must be copied after PyInstaller, not listed in the spec's `datas`: PyInstaller's macOS binary relocation extracts `libjli.dylib` from the JRE tree and rewrites its load commands, which makes the JVM crash at startup.

```bash
cp -R okapi-sidecar/dist/jre dist/Supervertaler.app/Contents/Resources/okapi-sidecar/jre
```

### 5.4 Ad-hoc sign

```bash
codesign --force --sign - --deep dist/Supervertaler.app
codesign --verify --deep --strict --verbose=2 dist/Supervertaler.app
xattr -cr dist/Supervertaler.app 2>/dev/null || true
```

`xattr -cr` may print "Permission denied" for read-only files inside the JRE; that is harmless.

### 5.5 Create the DMG

```bash
VERSION=$(awk '
    /^\[/  { in_project = ($0 == "[project]") }
    in_project && /^[[:space:]]*version[[:space:]]*=/ {
        gsub(/.*=[[:space:]]*"|".*/, "")
        print
        exit
    }
' pyproject.toml)

STAGE=$(mktemp -d)
cp -R dist/Supervertaler.app "$STAGE/"
ln -s /Applications "$STAGE/Applications"
hdiutil create -volname "Supervertaler" -srcfolder "$STAGE" -ov -format UDZO \
    "dist/Supervertaler-v${VERSION}-macOS.dmg"
rm -rf "$STAGE"
hdiutil verify "dist/Supervertaler-v${VERSION}-macOS.dmg"
```

If you have `create-dmg`, you can use it instead:

```bash
create-dmg \
    --volname "Supervertaler" \
    --volicon "assets/icon.icns" \
    --window-pos 200 120 \
    --window-size 600 400 \
    --icon-size 100 \
    --icon "Supervertaler.app" 150 190 \
    --hide-extension "Supervertaler.app" \
    --app-drop-link 450 190 \
    "dist/Supervertaler-v${VERSION}-macOS.dmg" \
    "dist/Supervertaler.app"
```

## 6. Test the app

Run from terminal to see console output:

```bash
dist/Supervertaler.app/Contents/MacOS/Supervertaler
```

Headless check (no GUI window). Create a job file and run the batch mode:

```bash
cat > /tmp/job.json <<'JSON'
{"segments": [{"id": 1, "source": "Hello world."}, {"id": 2, "source": "Second segment."}], "sourceLang": "en", "targetLang": "nl"}
JSON

dist/Supervertaler.app/Contents/MacOS/Supervertaler \
    --batch /tmp/job.json --out /tmp/out.tmx --self-test
```

Segment ids must be numbers (`"id": 1`); the response parser keys results by integer id.

The first launch writes `~/Desktop/supervertaler_crash.log`. Application data goes to `~/Supervertaler/`, with the data path pointer in `~/Library/Application Support/Supervertaler/config.json`.

## 7. Permissions

On first launch macOS asks for:

1. **Accessibility** (System Settings -> Privacy & Security -> Accessibility): global hotkeys (Ctrl+Alt+L Superlookup, Ctrl+Alt+Q QuickTrans, Ctrl+Alt+O).
2. **Microphone**: voice commands.
3. **Gatekeeper** for an ad-hoc/unsigned app: right-click -> Open, or `xattr -cr Supervertaler.app`.

## 8. Running from source (development)

```bash
git clone https://github.com/Supervertaler/Supervertaler-Workbench.git
cd Supervertaler-Workbench
/opt/homebrew/bin/python3.11 -m venv .venv
source .venv/bin/activate
pip install -e .
pip install -r requirements.txt
python Supervertaler.py
```

## 9. Troubleshooting

- **PyQt6 fails to install on Apple Silicon**:

  ```bash
  pip install PyQt6 PyQt6-WebEngine --only-binary :all:
  ```

- **`vosk` version**: `vosk` 0.3.45 has no macOS wheel. `vosk>=0.3.44` resolves to 0.3.44 on macOS, which is the expected version.
- **`sounddevice` fails**: recent wheels include PortAudio. If not, run `brew install portaudio` and retry.
- **`pip install -e .` skips packages / `requests` missing**: an external `PYTHONPATH` is shadowing the venv. Run `unset PYTHONPATH` and reinstall.
- **App crashes when launched from Finder**: check `~/Desktop/supervertaler_crash.log` and run the binary from Terminal to see the traceback.
- **Okapi sidecar unavailable**: check `okapi-sidecar/dist/okapi-sidecar.jar` and `okapi-sidecar/dist/jre/bin/java`; see section 2.
- **`codesign` fails with "code object is not signed at all"**: sign nested components inside out (the signed script does this; for a quick ad-hoc fix run `codesign --force --sign - --deep dist/Supervertaler.app`).

## 10. Notes

- **Apple Silicon / Intel**: `build_macos_adhoc.sh` and its downloaded JRE bundle are Apple Silicon (arm64) only. PyQt6 wheels exist for both arm64 and x86_64, but Intel builds must supply their own x86_64 Okapi JRE (or use system Java without a bundled JRE). Build on the target architecture; universal binaries are not supported.
- **Code signing**: ad-hoc signing needs no certificate; Developer ID signing and notarization are required for clean distribution outside the Mac App Store.
- **Build venv**: `.venv-build-macos/`, `dist/` and `.toolchain/` are gitignored.
