# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec: собирает Betting Advisor в один автономный исполняемый
файл для Windows, macOS и Linux.

Сборка (из корня проекта, в активированном .venv):
    pip install -r requirements.txt -r requirements-build.txt
    pyinstaller --clean --noconfirm build_exe.spec

Результат: dist/BettingAdvisor_v<версия>.exe на Windows; на macOS
дополнительно создаётся бандл dist/Betting Advisor_v<версия>.app, на
Linux — исполняемый файл dist/BettingAdvisor_v<версия>. На целевом ПК
не нужны ни Python, ни база данных — sqlite3-файл создаётся в каталоге
данных приложения (см. config.get_app_data_dir).
"""
from PyInstaller.utils.hooks import collect_data_files

import os
import sys

# PyInstaller исполняет spec не из его каталога: без этой строки
# `import config` ниже падает при запуске из другой рабочей директории
# (в том числе в GitHub Actions). SPECPATH — каталог самого spec-файла.
sys.path.insert(0, os.path.abspath(SPECPATH))

import config

datas = collect_data_files("customtkinter")
# Фирменная иконка: .ico (Windows: iconbitmap + иконка .exe) и .png
# (macOS/Linux: iconphoto) кладутся рядом с кодом внутри сборки (datas),
# чтобы окна приложения могли их подхватить через sys._MEIPASS.
datas += [("assets/app_icon.ico", "assets"), ("assets/app_icon.png", "assets")]

a = Analysis(
    ["gui.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name=f"BettingAdvisor_v{config.APP_VERSION}",
    icon="assets/app_icon.ico",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

# На macOS EXE сам по себе не даёт запускаемого приложения: оборачиваем
# его в .app-бандл (zip-архив с ним и прикрепляется к релизу). Иконку
# бандла не задаём: конвертация в .icns требует Pillow, а dock/окно и так
# получают фирменную иконку через ui_theme.apply_window_icon.
if sys.platform == "darwin":
    app = BUNDLE(
        exe,
        name=f"BettingAdvisor_v{config.APP_VERSION}.app",
        info_plist={
            "CFBundleName": "Betting Advisor",
            "CFBundleShortVersionString": config.APP_VERSION,
            "CFBundleVersion": config.APP_VERSION,
            "NSHighResolutionCapable": True,
        },
    )
