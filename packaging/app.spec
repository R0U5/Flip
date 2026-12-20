# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for Flip (onedir). Run from packaging/ via build.ps1.
# Paths are derived from SPECPATH (the directory holding this spec), never CWD.

import os

PACKAGING_DIR = os.path.abspath(SPECPATH)
REPO_ROOT = os.path.dirname(PACKAGING_DIR)
ENTRY = os.path.join(REPO_ROOT, "farm_bot.py")
ICON = os.path.join(PACKAGING_DIR, "assets", "Flip.ico")

datas = [
    (os.path.join(REPO_ROOT, "config.example.json"), "."),
]
_helper = os.path.join(REPO_ROOT, "get_citrus_auth.py")
if os.path.exists(_helper):
    datas.append((_helper, "."))

hiddenimports = []

a = Analysis(
    [ENTRY],
    pathex=[REPO_ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="FlipApp",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    icon=ICON if os.path.exists(ICON) else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    name="app",
)
