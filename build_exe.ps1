# Собирает автономный BettingAdvisor_<версия>.exe через PyInstaller.
# Использование: .\build_exe.ps1  (из корня проекта, PowerShell)
# Результат: dist\BettingAdvisor_v<версия>.exe — без Python и базы данных
# на целевом ПК (sqlite3-файл создаётся в %APPDATA%\betting_advisor).
# Иконка приложения задаётся в build_exe.spec (icon='assets/app_icon.ico'
# и включение файла в datas); при отсутствии файл генерируется ниже.

$ErrorActionPreference = "Stop"

if (-not (Test-Path ".venv")) {
    py -m venv .venv
}
$python = ".\.venv\Scripts\python.exe"

& $python -m pip install --upgrade pip
& $python -m pip install -r requirements.txt -r requirements-build.txt

# Иконка: генерируем чистым Python (без Pillow), если её ещё нет.
$icon = "assets\app_icon.ico"
if (-not (Test-Path $icon)) {
    Write-Host "Генерирую $icon ..."
    & $python scripts\make_app_icon.py $icon
}

& .\.venv\Scripts\pyinstaller.exe --clean --noconfirm build_exe.spec

Write-Host ""
Write-Host "Готово: dist\BettingAdvisor_v$(& $python -c 'import config; print(config.APP_VERSION)').exe"
