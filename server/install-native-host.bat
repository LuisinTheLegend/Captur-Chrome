@echo off
chcp 65001 >nul
setlocal
powershell -ExecutionPolicy Bypass -File "%~dp0install-native-host.ps1"
if errorlevel 1 (
    echo.
    echo Erro ao registrar o Native Messaging Host do Captur.
    pause
    exit /b 1
)
echo.
echo Pronto! Agora o Captur inicia o servidor automaticamente sob demanda.
pause
