# Збирає Vzhyk-Setup.exe компілятором, який уже є у Windows. Запуск: pwsh installer\build.ps1
param([string]$Out = "$PSScriptRoot\Vzhyk-Setup.exe", [switch]$Test)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot
$tmp = Join-Path ([IO.Path]::GetTempPath()) "vzhyk-build-$PID"
# Лише перелічене: профілі, відео й ключі власника сюди не потраплять
$files = 'app.py', 'buffer_api.py', 'config.py', 'download.py', 'farm.py', 'highlights.py', 'keys.py', 'live.py', 'main.py', 'media.py', 'phone.py', 'render.py', 'roster.py', 'transcribe.py', 'words.py', 'youtube.py',
    'studio.html', 'words.txt', 'studio.bat', 'run.bat', 'requirements.txt', 'README.md', 'ОПИС.md', 'ЛІЦЕНЗІЇ.txt',
    'assets/yunet.onnx', 'assets/brand/avatar.png', 'assets/brand/mark.png', 'assets/brand/vzhyk.ico', 'profiles/_example.yaml'
try {
    New-Item -ItemType Directory $tmp | Out-Null
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [IO.Compression.ZipFile]::Open("$tmp\app.zip", 'Create')
    foreach ($f in $files) { [void][IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, (Join-Path $root $f), $f) }
    $zip.Dispose()
    $options = @(if ($Test) { '/define:TEST', '/target:exe' } else { '/target:winexe' })
    & "$env:windir\Microsoft.NET\Framework64\v4.0.30319\csc.exe" /nologo /optimize /platform:x64 /codepage:65001 @options "/out:$Out" `
        "/win32icon:$root\assets\brand\vzhyk.ico" "/win32manifest:$PSScriptRoot\app.manifest" "/resource:$tmp\app.zip,app.zip" `
        "/resource:$root\assets\brand\avatar.png,logo.png" "/resource:$root\ЛІЦЕНЗІЇ.txt,licences.txt" `
        "/resource:$PSScriptRoot\packages.txt,packages.txt" "/resource:$PSScriptRoot\packages-nvidia.txt,packages-nvidia.txt" `
        /r:System.IO.Compression.dll /r:System.IO.Compression.FileSystem.dll /r:System.Windows.Forms.dll /r:System.Drawing.dll "$PSScriptRoot\Setup.cs"
    if ($LASTEXITCODE) { throw 'Не зібралося' }
    Get-Item $Out | Select-Object Name, Length
    'SHA-256: ' + (Get-FileHash $Out).Hash
} finally { if (Test-Path $tmp) { Remove-Item $tmp -Recurse -Force } }
