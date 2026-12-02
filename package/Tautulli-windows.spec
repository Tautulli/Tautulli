# -*- mode: python ; coding: utf-8 -*-

import sys
from pathlib import Path
sys.modules['FixTk'] = None

block_cipher = None
vendor_root = Path(SPEC).parent.parent / 'lib'
vendor_licenses = [(str(path), 'licenses/' + path.parent.name)
                   for path in vendor_root.glob('*/LICENSE*') if path.is_file()]

analysis = Analysis(
    ['..\\Tautulli.py'],
    pathex=['lib'],
    datas=[
        ('..\\data', 'data'),
        ('..\\CHANGELOG.md', '.'),
        ('..\\LICENSE', '.'),
        ('..\\branch.txt', '.'),
        ('..\\version.txt', '.'),
        ('..\\lib\\ipwhois\\data', 'data')
    ] + vendor_licenses,
    excludes=['FixTk', 'tcl', 'tk', '_tkinter', 'tkinter', 'Tkinter'],
    hiddenimports=[
        'pkg_resources.py2_warn',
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
    icon='..\\data\\interfaces\\default\\images\\logo-circle.ico',
    contents_directory='.'
)
coll = COLLECT(
    exe,
    analysis.binaries,
    analysis.zipfiles,
    analysis.datas,
    name='Tautulli'
)
