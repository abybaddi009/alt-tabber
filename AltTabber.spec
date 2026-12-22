# -*- mode: python ; coding: utf-8 -*-

import re
from pathlib import Path

ROOT = Path(SPECPATH)
ASSET_DIR = ROOT / "src" / "alttabber" / "assets"
_version_match = re.search(
    r'__version__\s*=\s*"([^"]+)"',
    (ROOT / "src" / "alttabber" / "__init__.py").read_text(encoding="utf-8"),
)
VERSION = _version_match.group(1) if _version_match else "0.0.0"
ASSETS = [
    (str(path), "alttabber/assets")
    for path in sorted(ASSET_DIR.iterdir())
    if path.is_file()
]

a = Analysis(
    [str(ROOT / 'packaging' / 'entry.py')],
    pathex=[str(ROOT / 'src')],
    binaries=[],
    datas=ASSETS,
    hiddenimports=['ScreenCaptureKit'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='AltTabber',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['assets/logo.icns'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='AltTabber',
)
app = BUNDLE(
    coll,
    name='Alt-Tabber.app',
    icon='assets/logo.icns',
    bundle_identifier='dev.baddi.abhishek.AltTabber',
    info_plist={
        'CFBundleDisplayName': 'Alt-Tabber',
        'CFBundleName': 'Alt-Tabber',
        'CFBundleShortVersionString': VERSION,
        'CFBundleVersion': VERSION,
        'LSUIElement': True,
        'NSHighResolutionCapable': True,
    },
)
