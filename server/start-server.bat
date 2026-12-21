@echo off
chcp 65001 >nul
setlocal
set "SCRIPT_DIR=%~dp0"
set "VENV_PY=%SCRIPT_DIR%.venv\Scripts\python.exe"

if not exist "%VENV_PY%" (
    echo Ambiente virtual ainda nao configurado. Executando setup.ps1...
    powershell -ExecutionPolicy Bypass -File "%SCRIPT_DIR%setup.ps1"
    if errorlevel 1 (
        echo.
        echo Erro ao configurar o servidor Captur. Verifique se o Python esta instalado.
        pause
        exit /b 1
    )
)

"%VENV_PY%" "%SCRIPT_DIR%server.py"
if errorlevel 1 (
    echo.
    echo O servidor Captur foi encerrado com erro.
    pause
)
