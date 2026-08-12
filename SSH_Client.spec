# -*- mode: python ; coding: utf-8 -*-
import os

from PyInstaller.utils.hooks import collect_data_files, get_package_paths

datas = []
datas += collect_data_files('customtkinter')
datas += collect_data_files('darkdetect')

# pywinpty's native extension loads these helper executables at runtime.  They
# are not Python imports (and .exe files are not collected as DLLs), so a
# one-file PyInstaller build must include them explicitly beside the winpty
# package.  Running ssh_client.py works because both files are present in
# site-packages; without them the frozen build cannot create a ConPTY session.
_, winpty_dir = get_package_paths('winpty')
binaries = [
    (os.path.join(winpty_dir, helper), 'winpty')
    for helper in ('OpenConsole.exe', 'winpty-agent.exe')
]


a = Analysis(
    ['ssh_client.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=['winpty'],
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
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
