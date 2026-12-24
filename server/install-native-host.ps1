param(
    [string[]]$ExtraExtensionId = @()
)

$ErrorActionPreference = "Stop"
$ServerDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectRoot = Split-Path -Parent $ServerDir
$ManifestPath = Join-Path $ProjectRoot "extension\manifest.json"
$SetupScript = Join-Path $ServerDir "setup.ps1"
$VenvPython = Join-Path $ServerDir ".venv\Scripts\python.exe"
$NativeBat = Join-Path $ServerDir "native_host.bat"
$HostJsonPath = Join-Path $ServerDir "com.captur.host.json"

if (-not (Test-Path $VenvPython)) {
    Write-Host "Ambiente virtual não encontrado. Executando setup.ps1..." -ForegroundColor Yellow
    & $SetupScript
}

$Manifest = Get-Content -Raw -Encoding UTF8 $ManifestPath | ConvertFrom-Json
if (-not $Manifest.key) {
    throw "Campo 'key' não encontrado em $ManifestPath."
}

$DerBytes = [Convert]::FromBase64String($Manifest.key)
$Sha = [System.Security.Cryptography.SHA256]::Create()
$HashBytes = $Sha.ComputeHash($DerBytes)
$Hex = ($HashBytes | ForEach-Object { $_.ToString("x2") }) -join ""
$Hex32 = $Hex.Substring(0, 32)
$ExtIdChars = foreach ($c in $Hex32.ToCharArray()) {
    $n = [Convert]::ToInt32($c.ToString(), 16)
    [char]([int][char]'a' + $n)
}
$PrimaryExtId = -join $ExtIdChars

$Origins = @("chrome-extension://$PrimaryExtId/")
foreach ($extra in $ExtraExtensionId) {
    if ($extra -and $extra.Trim()) {
        $cleanId = $extra.Trim().Trim("/")
        $origin = "chrome-extension://$cleanId/"
        if ($Origins -notcontains $origin) {
            $Origins += $origin
        }
    }
}

$HostManifest = @{
    name = "com.captur.host"
    description = "Captur On-Demand Local Companion Host"
    path = $NativeBat
    type = "stdio"
    allowed_origins = $Origins
}

$JsonText = $HostManifest | ConvertTo-Json -Depth 4
[System.IO.File]::WriteAllText($HostJsonPath, $JsonText, [System.Text.UTF8Encoding]::new($false))

$RegistryTargets = @(
    "HKCU:\Software\Google\Chrome\NativeMessagingHosts\com.captur.host",
    "HKCU:\Software\Microsoft\Edge\NativeMessagingHosts\com.captur.host",
    "HKCU:\Software\BraveSoftware\Brave-Browser\NativeMessagingHosts\com.captur.host",
    "HKCU:\Software\Chromium\NativeMessagingHosts\com.captur.host",
    "HKCU:\Software\Vivaldi\NativeMessagingHosts\com.captur.host"
)

foreach ($RegPath in $RegistryTargets) {
    New-Item -Path $RegPath -Force | Out-Null
    Set-ItemProperty -Path $RegPath -Name "(Default)" -Value $HostJsonPath
}

Write-Host "Native Messaging Host 'com.captur.host' instalado com sucesso!" -ForegroundColor Green
Write-Host "Extension ID : $PrimaryExtId"
Write-Host "Manifest     : $HostJsonPath"

$SelfTestCode = "import json, struct, subprocess, sys; msg = json.dumps({'action': 'ping'}).encode(); p = subprocess.run([sys.argv[1]], input=struct.pack('<I', len(msg)) + msg, capture_output=True, timeout=10); assert p.returncode == 0, f'exit {p.returncode}: {p.stderr!r}'; body = p.stdout[4:] if len(p.stdout) > 4 else b''; data = json.loads(body.decode('utf-8')); assert data.get('ok') is True, f'unexpected: {data}'; print('OK')"
$TestOutput = & $VenvPython -c $SelfTestCode $NativeBat
if ($LASTEXITCODE -ne 0 -or $TestOutput -notmatch "OK") {
    throw "Falha no teste de comunicação (ping) do native_host.bat: $TestOutput"
}
Write-Host "Teste de comunicação (ping): OK" -ForegroundColor Green
