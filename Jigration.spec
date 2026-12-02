# -*- mode: python ; coding: utf-8 -*-
from argparse import ArgumentParser
import os
from pathlib import Path
import sys

parser = ArgumentParser()
parser.add_argument('--name', default='Jigration')
app_name = parser.parse_args().name

# Keep unrelated DLLs on the caller's PATH out of the Windows bundle.
windows_dir = Path(os.environ['SystemRoot'])
python_dir = Path(sys.base_prefix)
os.environ['PATH'] = os.pathsep.join(map(str, (python_dir, python_dir / 'DLLs', windows_dir / 'System32', windows_dir)))

source_dir = Path(SPECPATH) / 'src'
gui_dir = source_dir / 'db_migrator' / 'gui'
datas = [(str(gui_dir / 'assets'), 'db_migrator/gui/assets')]
datas += [(str(path), 'db_migrator/gui') for path in sorted(gui_dir.glob('*.png'))]


a = Analysis(
    [str(gui_dir / 'main.py')],
    pathex=[str(source_dir)],
    binaries=[],
    datas=datas,
    # The GUI doctor checks for Typer by name at runtime.
    hiddenimports=['typer'],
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
    name=app_name,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[str(gui_dir / 'assets' / 'app-icon.ico')],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name=app_name,
)
