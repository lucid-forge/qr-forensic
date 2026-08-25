@echo off
setlocal
title QR Forensic
cd /d "%~dp0"

set "PYTHON_COMMAND=python"
where python >nul 2>&1
if errorlevel 1 (
    where py >nul 2>&1
    if errorlevel 1 (
        echo [ERREUR] Python est introuvable.
        echo Installez Python 3.12 ou plus recent, puis relancez ce fichier.
        pause
        exit /b 1
    )
    set "PYTHON_COMMAND=py -3"
)

%PYTHON_COMMAND% -c "import PIL, zxingcpp, reedsolo, cv2" >nul 2>&1
if errorlevel 1 (
    echo Installation des dependances requises...
    %PYTHON_COMMAND% -m pip install -r "requirements.txt"
    if errorlevel 1 (
        echo [ERREUR] L'installation des dependances a echoue.
        pause
        exit /b 1
    )
)

%PYTHON_COMMAND% "run_qr_forensic.py"
if errorlevel 1 pause
endlocal
