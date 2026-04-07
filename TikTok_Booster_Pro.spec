# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all

datas = [
    ('frontend.html', '.'),
    ('tikcrap-logo.svg', '.'),
]
binaries = []
hiddenimports = [
    'flask',
    'flask.json',
    'jinja2',
    'markupsafe',
    'werkzeug',
    'werkzeug.serving',
    'werkzeug.debug',
    'rapidocr_onnxruntime',
    'onnxruntime',
    'pyclipper',
    'yaml',
    'tqdm',
]

tmp_ret = collect_all('undetected_chromedriver')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]

tmp_ret = collect_all('selenium')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]

tmp_ret = collect_all('flask')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]

tmp_ret = collect_all('cv2')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]

tmp_ret = collect_all('rapidocr_onnxruntime')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]


a = Analysis(
    ['gui.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'webview',
        'clr',
        'clr_loader',
        'pythonnet',
        'bottle',
        'jnius',
        'qtpy',
        'PyQt5',
        'PyQt6',
        'PySide2',
        'PySide6',
        'cefpython3',
        'pytest',
        '_pytest',
        'torch',
        'torchvision',
        'torchaudio',
        'matplotlib',
        'pandas',
        'pyarrow',
        'numba',
        'llvmlite',
        'sqlalchemy',
        'openpyxl',
        'imageio',
        'imageio_ffmpeg',
        'av',
    ],
    noarchive=False,
    optimize=1,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='TikCrap',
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
    icon='tikcrap.ico',
)
