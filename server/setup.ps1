$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvDir = Join-Path $ScriptDir ".venv"
$PythonExe = Join-Path $VenvDir "Scripts\python.exe"
$PipExe = Join-Path $VenvDir "Scripts\pip.exe"
$ReqFile = Join-Path $ScriptDir "requirements.txt"

Write-Host "=== Configurando servidor local Captur ===" -ForegroundColor Cyan

if (-not (Test-Path $PythonExe)) {
    Write-Host "Criando ambiente virtual Python em $VenvDir..."
    python -m venv $VenvDir
}

Write-Host "Instalando dependências (yt-dlp + imageio-ffmpeg)..."
& $PythonExe -m pip install --upgrade pip
if (Test-Path $ReqFile) {
    & $PipExe install -r $ReqFile
} else {
    & $PipExe install yt-dlp imageio-ffmpeg
}

Write-Host "Verificando instalação..."
& $PythonExe -c "import yt_dlp, imageio_ffmpeg; print('yt-dlp:', yt_dlp.version.__version__); print('ffmpeg:', imageio_ffmpeg.get_ffmpeg_exe())"
Write-Host "Configuração concluída com sucesso!" -ForegroundColor Green
