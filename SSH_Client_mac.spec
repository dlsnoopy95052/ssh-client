# -*- mode: python ; coding: utf-8 -*-
# macOS spec — produces dist/SSH_Client.app (x86_64 when built on an Intel runner/Mac).
# The Windows build keeps using SSH_Client.spec.
from PyInstaller.utils.hooks import collect_data_files

datas = []
datas += collect_data_files('customtkinter')
datas += collect_data_files('darkdetect')


a = Analysis(
    ['ssh_client.py'],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=[],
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
    a.binaries,
    a.datas,
    [],
    name='SSH_Client',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,  # builds for the host arch; run on Intel to get x86_64
    codesign_identity=None,
    entitlements_file=None,
)

app = BUNDLE(
    exe,
    name='SSH_Client.app',
    icon=None,
    bundle_identifier='com.dlsnoopy95052.sshclient',
    info_plist={
        'NSHighResolutionCapable': True,
        'LSMinimumSystemVersion': '11.0',
    },
)
