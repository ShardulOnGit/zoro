# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the Zoro brain (onedir, console).

Build with:  python -m PyInstaller --noconfirm zoro-brain.spec
Output:      dist/zoro-brain/zoro-brain.exe
"""

block_cipher = None

a = Analysis(
    ["frozen_entry.py"],
    pathex=[],
    binaries=[],
    # The UI pages are located at runtime via Path(__file__).with_name("static"),
    # so they must sit next to the packaged zoro_brain package.
    datas=[("zoro_brain/static", "zoro_brain/static")],
    hiddenimports=[
        # Optional voice extra: imported lazily, so the hook may miss it.
        "sounddevice",
        "numpy",
        # UI Automation perception: imported lazily by zoro_brain.perception.
        "uiautomation",
        "comtypes",
        # Local SAPI text-to-speech: imported lazily by zoro_brain.sapi_tts.
        "win32com.client",
        "pythoncom",
        "pywintypes",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # Not needed by the brain; keeps the bundle smaller.
        "tkinter",
        "matplotlib",
        "scipy",
        "pandas",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="zoro-brain",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_excludes=[],
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=True,
    upx_excludes=[],
    name="zoro-brain",
)