$ErrorActionPreference = "Stop"
$ServerDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$HostJsonPath = Join-Path $ServerDir "com.captur.host.json"

$RegistryTargets = @(
    "HKCU:\Software\Google\Chrome\NativeMessagingHosts\com.captur.host",
    "HKCU:\Software\Microsoft\Edge\NativeMessagingHosts\com.captur.host",
    "HKCU:\Software\BraveSoftware\Brave-Browser\NativeMessagingHosts\com.captur.host",
    "HKCU:\Software\Chromium\NativeMessagingHosts\com.captur.host"
)

foreach ($RegPath in $RegistryTargets) {
    if (Test-Path $RegPath) {
        Remove-Item -Path $RegPath -Recurse -Force
    }
}

if (Test-Path $HostJsonPath) {
    Remove-Item -Path $HostJsonPath -Force
}

Write-Host "Native Messaging Host 'com.captur.host' removido." -ForegroundColor Yellow
