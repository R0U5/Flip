# validate.ps1 - acceptance checks for Flip (oneclick-installer)
# ASCII only. Static checks always; -Installed also checks a live install.
param(
    [string]$Version = "1.0.0",
    [switch]$Installed
)

$ErrorActionPreference = "Continue"
$PackagingDir = $PSScriptRoot
$RepoRoot = Split-Path -Parent $PackagingDir
$failed = 0

function Check([string]$Name, [bool]$Ok, [string]$Detail = "") {
    if ($Ok) { Write-Host "[PASS] $Name" -ForegroundColor Green }
    else {
        $script:failed++
        if ($Detail) { Write-Host "[FAIL] $Name - $Detail" -ForegroundColor Red }
        else { Write-Host "[FAIL] $Name" -ForegroundColor Red }
    }
}

Write-Host "Validate Flip v$Version"

# ---------- project.json ----------
$pjPath = Join-Path $PackagingDir "project.json"
Check "project.json exists" (Test-Path $pjPath)
if (Test-Path $pjPath) {
    $pj = Get-Content $pjPath -Raw | ConvertFrom-Json
    Check "project.json version matches" ($pj.version -eq $Version) "got $($pj.version)"
    Check "app_id is a GUID" ($pj.app_id -match '^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$')
    Check "stack set" ([bool]$pj.stack)
    Check "runtime_paths present" ([bool]$pj.runtime_paths.config -and [bool]$pj.runtime_paths.token_cache)
}

# ---------- installer.iss ----------
$issPath = Join-Path $PackagingDir "installer.iss"
Check "installer.iss exists" (Test-Path $issPath)
if (Test-Path $issPath) {
    $iss = Get-Content $issPath -Raw
    Check "per-user install (PrivilegesRequired=lowest)" ($iss -match 'PrivilegesRequired=lowest')
    Check "install under localappdata" ($iss -match 'DefaultDirName=\{localappdata\}\\Programs\\')
    Check "AppId set (unique GUID)" (($iss -cmatch '#define MyAppId\s+"\{\{[0-9A-Fa-f-]{36}\}"') -and ($iss -cmatch 'AppId=\{#'))
    Check "upgrade in place (CloseApplications + restartreplace flag)" (($iss -match 'CloseApplications=yes') -and ($iss -match 'restartreplace'))
    Check "silent install supported (SetupLogging)" ($iss -match 'SetupLogging=yes')
    Check "signing hook present (SignTool, off by default)" ($iss -match 'SignTool=')
    Check "no per-machine privilege override" ($iss -notmatch 'PrivilegesRequiredOverridesAllowed')
    Check "upgrade uses previous app dir" ($iss -match 'UsePreviousAppDir=yes')
    Check "setup icon branded" ($iss -match 'SetupIconFile=')
    Check "uninstall removes app files" ($iss -match '\[UninstallDelete\]')
    $ud = ""
    if ($iss -match '(?s)\[UninstallDelete\](.*?)(\r?\n\[|$)') { $ud = $Matches[1] }
    $ud = ($ud -split "`r?`n" | Where-Object { $_ -notmatch '^\s*;' }) -join "`n"
    Check "uninstall never touches APPDATA" (($ud -notmatch 'appdata') -and ($iss -notmatch '\{appdata\}'))
    Check "Start Menu icon" ($iss -match '\{group\}\\')
    Check "Desktop shortcut is unchecked task" ($iss -match 'Flags: unchecked')
    Check "wizard images referenced" (($iss -match 'WizardImageFile=') -and ($iss -match 'WizardSmallImageFile='))
    Check "no Verysilent hard requirement" ($iss -notmatch 'VERYSILENT')
}

# ---------- placeholders ----------
$txtFiles = Get-ChildItem -Path $PackagingDir -Recurse -File -Include *.iss, *.ps1, *.py, *.go, *.json, *.md, *.spec, *.yml |
    Where-Object { $_.FullName -notmatch '\\(dist|build|Output|assets|\\.git)\\' }
$bad = $txtFiles | Where-Object { $_.Name -ne 'validate.ps1' } | Select-String -CaseSensitive -Pattern 'APP_NAME|APP_VERSION|APP_GUID|APP_EXE|APP_STACK|APP_ENTRY|APP_ICON|APP_ACCENT|REPO_URL|ICON_PATH|LAUNCH_COMMAND|<App>|PLACEHOLDER|TODO:' -ErrorAction SilentlyContinue
Check "no placeholder strings" ($bad.Count -eq 0) (($bad | ForEach-Object { "$($_.Filename):$($_.LineNumber)" }) -join ", ")

# ---------- .ps1 ASCII only ----------
$ps1 = Get-ChildItem -Path $PackagingDir -File -Include *.ps1
$nonAscii = @()
foreach ($f in $ps1) {
    $bytes = [System.IO.File]::ReadAllBytes($f.FullName)
    if ($bytes | Where-Object { $_ -gt 127 }) { $nonAscii += $f.Name }
}
Check ".ps1 files are ASCII" ($nonAscii.Count -eq 0) ($nonAscii -join ", ")

# ---------- machine-specific paths ----------
$machine = $txtFiles | Select-String -Pattern 'C:\\Users\\[A-Za-z0-9_.-]+' -ErrorAction SilentlyContinue |
    Where-Object { $_.Line -notmatch '\$env:|%USERPROFILE%' }
Check "no hardcoded per-user paths" ($machine.Count -eq 0) (($machine | ForEach-Object { "$($_.Filename):$($_.LineNumber)" }) -join ", ")

# ---------- launcher ----------
$launcher = Join-Path $PackagingDir "launcher.go"
Check "launcher.go exists" (Test-Path $launcher)
if (Test-Path $launcher) {
    $lg = Get-Content $launcher -Raw
    Check "launcher: --selftest" ($lg -match 'selftest')
    Check "launcher: single-instance mutex" ($lg -match 'CreateMutexW')
    Check "launcher: logs to LOCALAPPDATA" ($lg -match 'LOCALAPPDATA')
    Check "launcher: error dialog" ($lg -match 'MessageBoxW')
}

# ---------- CI workflow ----------
$wf = Join-Path $RepoRoot ".github\workflows\release.yml"
Check "release.yml exists" (Test-Path $wf)
if (Test-Path $wf) {
    $w = Get-Content $wf -Raw
    Check "workflow triggers on v* tags" ($w -match 'tags:\s*\r?\n\s*-\s*"v\*"')
    $uses = [regex]::Matches($w, 'uses:\s*([^\s#]+)') | ForEach-Object { $_.Groups[1].Value }
    $unpinned = $uses | Where-Object { $_ -notmatch '@[0-9a-f]{40}$' }
    Check "all actions pinned to 40-hex SHA" ($unpinned.Count -eq 0) ($unpinned -join ", ")
    Check "minimal permissions block" ($w -match 'permissions:')
}

# ---------- build gate ----------
$build = Join-Path $PackagingDir "build.ps1"
Check "build.ps1 exists" (Test-Path $build)
if (Test-Path $build) {
    $b = Get-Content $build -Raw
    Check "build.ps1 runs launcher --selftest" ($b -match '--selftest')
    Check "build.ps1 runs validate.ps1" ($b -match 'validate\.ps1')
    Check "build.ps1 reads project.json" ($b -match 'project\.json')
    Check "build.ps1 passes icon to make_assets" ($b -match '--icon')
}

# ---------- version is SemVer ----------
Check "version is SemVer" ($Version -match '^\d+\.\d+\.\d+([-.+][0-9A-Za-z.-]+)?$')

# ---------- optional: installed runtime ----------
if ($Installed) {
    $installDir = Join-Path $env:LOCALAPPDATA "Programs\Flip"
    $lxe = Join-Path $installDir "Flip.exe"
    Check "installed launcher exists" (Test-Path $lxe) $lxe
    if (Test-Path $lxe) {
        & $lxe --selftest | Out-Host
        Check "launcher --selftest exits 0" ($LASTEXITCODE -eq 0) "exit $LASTEXITCODE"
    }
    Check "version.json present" (Test-Path (Join-Path $installDir "version.json"))
    Check "uninstaller present" (Test-Path (Join-Path $installDir "unins000.exe"))
    $sm = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Flip\Flip.lnk"
    Check "Start Menu shortcut present" (Test-Path $sm) $sm
}

Write-Host ""
if ($failed -gt 0) {
    Write-Host "$failed check(s) FAILED" -ForegroundColor Red
    exit 1
}
Write-Host "All checks passed" -ForegroundColor Green
exit 0
