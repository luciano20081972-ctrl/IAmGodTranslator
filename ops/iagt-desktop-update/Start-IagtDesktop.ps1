#requires -Version 5.1
[CmdletBinding()]
param([switch]$VerifyOnly, [switch]$InstallOnly, [switch]$InstallChromium, [string]$Python)

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$members = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
foreach ($line in Get-Content -LiteralPath (Join-Path $root 'SHA256SUMS')) {
    if ($line -cnotmatch '^([a-f0-9]{64})  ([A-Za-z0-9_. /-]+)$') { throw 'Invalid release manifest.' }
    $hash, $name = $Matches[1], $Matches[2]
    if ($name.StartsWith('/') -or $name -match '(^|/)[.]{1,2}(/|$)' -or !$members.Add($name)) {
        throw 'Invalid or duplicate package member.'
    }
    if ((Get-FileHash -LiteralPath (Join-Path $root $name) -Algorithm SHA256).Hash.ToLowerInvariant() -cne $hash) {
        throw "Package checksum differs for $name."
    }
}
foreach ($required in @('Start-IagtDesktop.ps1','release.json','app/app.py','windows-cp312-amd64.lock','START-HERE.md')) {
    if (!$members.Contains($required)) { throw "Missing package member $required." }
}
Write-Host 'Release package checksums verified.'
if ($VerifyOnly) { exit 0 }
if (!$Python) { $Python = 'py'; $select = @('-3.12') } else { $select = @() }
$platform = & $Python @select -I -c 'import sys; print(sys.platform, sys.version_info.major, sys.version_info.minor, (sys.maxsize.bit_length()+1)//8)'
if ($LASTEXITCODE -ne 0 -or $platform -cne 'win32 3 12 8') { throw 'Install Windows x64 CPython 3.12 before setup.' }
$venv = Join-Path $root '.venv'
$pythonExe = Join-Path $venv 'Scripts/python.exe'
if (!(Test-Path -LiteralPath $pythonExe -PathType Leaf)) {
    & $Python @select -I -m venv $venv
    if ($LASTEXITCODE -ne 0) { throw 'The release virtual environment could not be created.' }
}
$wheelhouse = Join-Path $root 'wheels'
$lock = Join-Path $root 'windows-cp312-amd64.lock'
& $pythonExe -I -m pip --isolated --disable-pip-version-check install --no-index --only-binary ':all:' --require-hashes --find-links $wheelhouse -r $lock
if ($LASTEXITCODE -ne 0) { throw 'Offline installation of the pinned wheels failed.' }
& $pythonExe -I -m pip --isolated --disable-pip-version-check check
if ($LASTEXITCODE -ne 0) { throw 'The release virtual environment failed its dependency check.' }
& $pythonExe -I -c 'import tkinter, customtkinter, requests, bs4, playwright'
if ($LASTEXITCODE -ne 0) { throw 'A required Windows module could not be initialized.' }
if ($InstallChromium) {
    & $pythonExe -I -m playwright install chromium
    if ($LASTEXITCODE -ne 0) { throw 'Playwright Chromium installation failed.' }
}
if ($InstallOnly) { exit 0 }
Push-Location (Join-Path $root 'app')
try {
    & $pythonExe -E -s -B app.py
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
