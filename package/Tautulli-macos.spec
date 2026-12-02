# -*- mode: python ; coding: utf-8 -*-

import sys
from pathlib import Path
sys.modules['FixTk'] = None

import os
VERSION = os.getenv('VERSION', '0.0.0')
ARCH = os.getenv('ARCH', 'arm64')

block_cipher = None
vendor_root = Path(SPEC).parent.parent / 'lib'
vendor_licenses = [(str(path), 'licenses/' + path.parent.name)
                   for path in vendor_root.glob('*/LICENSE*') if path.is_file()]

analysis = Analysis(
    ['../Tautulli.py'],
    pathex=['lib'],
    datas=[
        ('../data', 'data'),
        ('../CHANGELOG.md', '.'),
        ('../LICENSE', '.'),
        ('../branch.txt', '.'),
        ('../version.txt', '.'),
        ('../lib/ipwhois/data', 'ipwhois/data')
    ] + vendor_licenses,
    excludes=['FixTk', 'tcl', 'tk', '_tkinter', 'tkinter', 'Tkinter'],
    hiddenimports=[
        'pkg_resources.py2_warn', 'Foundation', 'AppKit',
        'anyio._backends._asyncio',
        'uvicorn.lifespan.on',
        'uvicorn.loops.asyncio',
        'uvicorn.protocols.http.h11_impl',
    ],
    cipher=block_cipher
)
pyz = PYZ(
    analysis.pure,
    analysis.zipped_data,
    cipher=block_cipher
)
exe = EXE(
    pyz,
    analysis.scripts,
    exclude_binaries=True,
    name='Tautulli',
    console=False,
    icon='../data/interfaces/default/images/logo-circle.icns',
    contents_directory='.',
    target_arch=ARCH
)
coll = COLLECT(
    exe,
    analysis.binaries,
    analysis.zipfiles,
    analysis.datas,
    name='Tautulli'
)
app = BUNDLE(
    coll,
    name='Tautulli.app',
    icon='../data/interfaces/default/images/logo-circle.icns',
    bundle_identifier='com.Tautulli.Tautulli',
    version=VERSION,
    info_plist={
        'LSUIElement': True,
        'NSHighResolutionCapable': True
    }
)
