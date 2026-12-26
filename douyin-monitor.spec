# -*- mode: python ; coding: utf-8 -*-


import sys
from pathlib import Path
from xml.etree import ElementTree

# Use the DPI manifest's assembly version for Explorer's Details tab as well.
windows_version = None
if sys.platform == 'win32':
    from PyInstaller.utils.win32 import versioninfo as vi

    identity = ElementTree.parse(Path(SPECPATH) / 'windows-dpi.manifest').find(
        '{urn:schemas-microsoft-com:asm.v1}assemblyIdentity'
    )
    file_version = identity.attrib['version']
    parts = tuple(map(int, file_version.split('.')))
    product_version = file_version.rsplit('.', 1)[0]
    windows_version = vi.VSVersionInfo(
        ffi=vi.FixedFileInfo(filevers=parts, prodvers=parts),
        kids=[
            vi.StringFileInfo([vi.StringTable('080404B0', [
                vi.StringStruct('FileDescription', '直播监听器'),
                vi.StringStruct('FileVersion', file_version),
                vi.StringStruct('ProductName', '直播监听器'),
                vi.StringStruct('ProductVersion', product_version),
                vi.StringStruct('OriginalFilename', f'douyin-monitor-v{product_version}.exe'),
            ])]),
            vi.VarFileInfo([vi.VarStruct('Translation', [0x0804, 1200])]),
        ],
    )

a = Analysis(
    ['gui_entry.py'],
    pathex=[],
    binaries=[],
    datas=[
        ('LICENSE', '.'),
        ('NOTICE', '.'),
        ('THIRD_PARTY_NOTICES.md', '.'),
        ('assets/app_icon.png', 'assets'),
    ],
    hiddenimports=['pystray._win32'],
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
    name='douyin-monitor-v1.10.0',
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
    manifest='windows-dpi.manifest',
    version=windows_version,
    icon='assets/app_icon.ico',
)
