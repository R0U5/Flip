# build.ps1 - one-command local build for Flip (oneclick-installer)
# ASCII only. Run from anywhere: paths derive from this script's folder.
param(
    [string]$Version = "",
    [switch]$SkipPayload,
    [switch]$SkipInstaller,
    [switch]$SkipValidate
)

# Native tools (PyInstaller) write INFO logs to stderr; PS 5.1 turns that into
# a terminating error under 'Stop'. We check $LASTEXITCODE explicitly instead.
$ErrorActionPreference = "Continue"
$PackagingDir = $PSScriptRoot
$RepoRoot = Split-Path -Parent $PackagingDir
$DistDir = Join-Path $PackagingDir "dist"
$AssetsDir = Join-Path $PackagingDir "assets"
$BuildDir = Join-Path $PackagingDir "build"

$proj = Get-Content (Join-Path $PackagingDir "project.json") -Raw | ConvertFrom-Json
if (-not $Version) { $Version = $proj.version }
$AppName = $proj.name
$Accent = $proj.accent
$IconSource = $proj.icon_source
if (-not $IconSource) { $IconSource = $proj.icon }
if ($IconSource -and -not [System.IO.Path]::IsPathRooted($IconSource)) {
    $IconSource = Join-Path $RepoRoot $IconSource
}

Write-Host "=== Flip build v$Version ==="
Write-Host "repo:     $RepoRoot"
Write-Host "packaging:$PackagingDir"

# 0. sanity
if ($Version -notmatch '^\d+\.\d+\.\d+([-.+].+)?$') {
    Write-Error "Invalid version '$Version' (expected SemVer)"
    exit 1
}
New-Item -ItemType Directory -Force -Path $DistDir | Out-Null
New-Item -ItemType Directory -Force -Path $AssetsDir | Out-Null

# 1. branded assets
Write-Host "[1/6] assets..."
python (Join-Path $PackagingDir "make_assets.py") --app-name $AppName --accent-color $Accent --icon $IconSource --output-dir $AssetsDir
if ($LASTEXITCODE -ne 0) { Write-Error "make_assets.py failed"; exit 1 }

# 2. PyInstaller payload (onedir)
Write-Host "[2/6] PyInstaller onedir..."
if ($SkipPayload) {
    Write-Host "      skipped (-SkipPayload)"
} else {
$prevEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
python -m pip show pyinstaller *> $null
$hasPyInstaller = ($LASTEXITCODE -eq 0)
$ErrorActionPreference = $prevEap
if (-not $hasPyInstaller) {
    Write-Host "PyInstaller not installed - installing into current Python..."
    python -m pip install --quiet --disable-pip-version-check pyinstaller
    if ($LASTEXITCODE -ne 0) { Write-Error "Could not install PyInstaller"; exit 1 }
}
if (Test-Path $BuildDir) { Remove-Item -Recurse -Force $BuildDir }
python -m PyInstaller --noconfirm --clean --distpath $DistDir --workpath $BuildDir (Join-Path $PackagingDir "app.spec")
if ($LASTEXITCODE -ne 0) { Write-Error "PyInstaller build failed"; exit 1 }
if (-not (Test-Path (Join-Path $DistDir "app\FlipApp.exe"))) {
    Write-Error "PyInstaller output missing: dist\app\FlipApp.exe"
    exit 1
}
}

# 3. native launcher
Write-Host "[3/6] Go launcher..."
go build -ldflags "-s -w" -o (Join-Path $DistDir "Flip.exe") (Join-Path $PackagingDir "launcher.go")
if ($LASTEXITCODE -ne 0) { Write-Error "Go launcher build failed"; exit 1 }
Write-Host "[3/6] launcher selftest..."
& (Join-Path $DistDir "Flip.exe") --selftest
if ($LASTEXITCODE -ne 0) { Write-Error "launcher --selftest failed"; exit 1 }

# 4. version.json + example config
Write-Host "[4/6] version.json..."
$vj = @{
    app     = $AppName
    version = $Version
    repo    = $proj.repo
    built   = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
} | ConvertTo-Json
[System.IO.File]::WriteAllText((Join-Path $DistDir "version.json"), $vj, (New-Object System.Text.UTF8Encoding $false))
Copy-Item (Join-Path $RepoRoot "config.example.json") (Join-Path $DistDir "config.example.json") -Force

# 5. Inno Setup installer
Write-Host "[5/6] Inno Setup installer..."
if (-not $SkipInstaller) {
    $iscc = Get-ChildItem -Path @("C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        "C:\Program Files\Inno Setup 6\ISCC.exe",
        (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe")) -ErrorAction SilentlyContinue |
        Select-Object -First 1 -ExpandProperty FullName
    if (-not $iscc) {
        Write-Error "ISCC.exe not found. Install Inno Setup 6: winget install JRSoftware.InnoSetup"
        exit 1
    }
    $issPath = Join-Path $PackagingDir "installer.iss"
    $issText = Get-Content $issPath -Raw
    $issText = [regex]::Replace($issText, '#define MyAppVersion "[^"]*"', '#define MyAppVersion "' + $Version + '"')
    $issText = [regex]::Replace($issText, 'OutputBaseFilename=[^\r\n]*', 'OutputBaseFilename=' + $AppName + '-Setup-' + $Version)
    $genIss = Join-Path $PackagingDir "installer.generated.iss"
    [System.IO.File]::WriteAllText($genIss, $issText, (New-Object System.Text.UTF8Encoding $false))
    Push-Location $PackagingDir
    try {
        & $iscc /Q $genIss
        if ($LASTEXITCODE -ne 0) { Write-Error "ISCC failed"; exit 1 }
    } finally {
        Pop-Location
        Remove-Item $genIss -ErrorAction SilentlyContinue
    }
    $setup = Join-Path $PackagingDir ("Output\" + $AppName + "-Setup-" + $Version + ".exe")
    if (-not (Test-Path $setup)) { Write-Error "Installer not produced: $setup"; exit 1 }
    Write-Host "installer: $setup"
}

# 6. static validation
Write-Host "[6/6] validate..."
if (-not $SkipValidate) {
    & (Join-Path $PackagingDir "validate.ps1") -Version $Version
    if ($LASTEXITCODE -ne 0) { Write-Error "validate.ps1 failed"; exit 1 }
}

Write-Host "=== build OK ==="
