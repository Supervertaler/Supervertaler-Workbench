# Building Supervertaler Workbench as AppImage

This guide builds Supervertaler Workbench as a Linux `.AppImage` from the current repository.

## Prerequisites

- **Python 3.10+** (the project requires 3.10+)
- **Git**
- **appimagetool** (for creating the AppImage)
- **Optional:linuxdeploy** / **linuxdeploy-plugin-qt** (for better desktop integration)

## Step 1: Build the PyInstaller binary

```bash
# Clone the repository
git clone https://github.com/Supervertaler/Supervertaler-Workbench.git
cd Supervertaler-Workbench

# Create a build virtual environment (recommended)
/opt/homebrew/bin/python3.11 -m venv .venv-build-macos
source .venv-build-macos/bin/activate

# Install dependencies
pip install --upgrade pip setuptools wheel pyinstaller
pip install -e .
pip install -r requirements.txt
```

Build the executable:

```bash
pyinstaller --noconfirm --clean --name Supervertaler Supervertaler.py \
  --distpath dist \
  --add-data "pyproject.toml:." \
  --add-data "docs:docs" \
  --add-data "modules:modules" \
  --add-data "assets:assets" \
  --add-data "README.md:." \
  --add-data "CHANGELOG.md:." \
  --add-data "FAQ.md:." \
  --add-data "translations:translations" \
  --hiddenimports PyQt6.QtCore \
  --hiddenimports PyQt6.QtGui \
  --hiddenimports PyQt6.QtWidgets \
  --hiddenimports PyQt6.QtWebEngineWidgets \
  --hiddenimports PIL \
  --hiddenimports google.generativeai \
  --hiddenimports openai \
  --hiddenimports anthropic \
  --hiddenimports httpx \
  --hiddenimports httpcore \
  --hiddenimports h11 \
  --hiddenimports sniffio \
  --hiddenimports anyio \
  --hiddenimports distro \
  --hiddenimports pydantic \
  --hiddenimports jiter \
  --hiddenimports vosk \
  --hiddenimports keyring.backends.macOS \
  --hiddenimports keyring.backends.macOS.api
```

## Step 2: Prepare AppImage directory structure

```bash
# Create the AppImage directory
mkdir -p /path/to/Supervertaler/AppImage

# Copy the built binary and _internal folder
cp -r dist/Supervertaler/* /path/to/Supervertaler/AppImage/

# Create AppRun script
cat > /path/to/Supervertaler/AppImage/AppRun << 'EOF'
#!/bin/bash
dir="$(dirname "$(readlink -f "${0}")")"
exec "${dir}/Supervertaler" "$@"
EOF
chmod +x /path/to/Supervertaler/AppImage/AppRun

# Create desktop entry
cat > /path/to/Supervertaler/AppImage/Supervertaler.desktop << 'EOF'
[Desktop Entry]
Name=Supervertaler
Comment=Supervertaler Workbench - CAT Tool
Exec=/Supervertaler
Icon=Supervertaler
Type=Application
Categories=Office;
EOF

# Copy the icon
cp assets/icon_256x256.png /path/to/Supervertaler/AppImage/Supervertaler.png
EOF
```

## Step 3: Build the AppImage

```bash
# Download appimagetool if not already present
wget -q "https://github.com/AppImage/AppImageKit/releases/download/continuous/appimagetool-x86_64.AppImage" -O /tmp/appimagetool
chmod +x /tmp/appimagetool

# Build the AppImage
/tmp/appimagetool /path/to/Supervertaler/AppImage
```

The resulting AppImage will be at:
```
/path/to/Supervertaler/AppImage/Supervertaler-x86_64.AppImage
```

## Step 4: Test the AppImage

```bash
# Make it executable and run
chmod +x Supervertaler-x86_64.AppImage
./Supervertaler-x86_64.AppImage --help
# or
./Supervertaler-x86_64.AppImage
```

## Notes

- The AppImage is a self-contained executable that bundles all dependencies
- **Okapi sidecar**: The application requires the Okapi sidecar (Java JAR + JRE) for full file format support (DOCX, XLSX, PPTX, HTML, IDML, XLIFF, TMX, PO, and more). Without it, the app launches but has limited import/export capabilities.
- To include the okapi-sidecar, download the JAR and JRE bundles and place them alongside the AppImage, or provide them via a separate directory
- The icon `assets/icon_256x256.png` is used for the AppImage; you can replace it with your own
- For ARM64 systems, you may need to build separately or use QEMU user-mode emulation