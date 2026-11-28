# 一键构建 IMA Sync Windows x64 独立应用（绿色便携版 ZIP + 可选 Inno Setup 安装包）
param(
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $ProjectRoot

$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) {
    $Python = "python"
}

$Version = (& $Python -c "import sys; sys.path.insert(0, 'src'); import normsync; print(normsync.__version__)").Trim()
Write-Host "==> Building IMA Sync v$Version (Windows x64)..." -ForegroundColor Cyan

if (-not $SkipTests) {
    Write-Host "==> Running pytest..." -ForegroundColor Cyan
    & $Python -m pytest -q
    if ($LASTEXITCODE -ne 0) { throw "Tests failed." }
}

Write-Host "==> Generating application icon..." -ForegroundColor Cyan
& $Python scripts\generate_icon.py
if ($LASTEXITCODE -ne 0) { throw "Icon generation failed." }

Write-Host "==> Running PyInstaller..." -ForegroundColor Cyan
& $Python -m PyInstaller --noconfirm --clean packaging\IMASync.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed." }

$DistDir = Join-Path $ProjectRoot "dist\IMA Sync"
$ReleaseDir = Join-Path $ProjectRoot "release"
New-Item -ItemType Directory -Force -Path $ReleaseDir | Out-Null

# 打包绿色便携版 ZIP（内置 portable.flag，数据就近存储在程序目录 data/ 与 logs/）
$PortableStage = Join-Path $ProjectRoot "build\portable_stage\IMA Sync"
if (Test-Path $PortableStage) { Remove-Item -Recurse -Force $PortableStage }
New-Item -ItemType Directory -Force -Path $PortableStage | Out-Null
Copy-Item -Path (Join-Path $DistDir "*") -Destination $PortableStage -Recurse -Force
Set-Content -Path (Join-Path $PortableStage "portable.flag") -Value "Portable mode enabled: data and logs are stored beside IMA Sync.exe." -Encoding UTF8

$ZipPath = Join-Path $ReleaseDir "IMA-Sync-Portable-$Version-win-x64.zip"
if (Test-Path $ZipPath) { Remove-Item -Force $ZipPath }
Compress-Archive -Path $PortableStage -DestinationPath $ZipPath -CompressionLevel Optimal
Write-Host "==> Portable archive created: $ZipPath" -ForegroundColor Green

# 若本机已安装 Inno Setup，自动生成标准 Windows x64 安装程序
$IsccCmd = Get-Command iscc.exe -ErrorAction SilentlyContinue
$IsccPath = $null
if ($IsccCmd) {
    $IsccPath = $IsccCmd.Source
} else {
    $DefaultIscc = "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe"
    if (Test-Path $DefaultIscc) { $IsccPath = $DefaultIscc }
}
if ($IsccPath) {
    Write-Host "==> Running Inno Setup to build x64 installer..." -ForegroundColor Cyan
    & $IsccPath "/DMyAppVersion=$Version" "packaging\installer.iss"
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup build failed." }
    Write-Host "==> Installer created in: $ReleaseDir" -ForegroundColor Green
} else {
    Write-Host "==> Inno Setup (ISCC.exe) not found locally; skipped Setup .exe (GitHub Actions will build it automatically)." -ForegroundColor Yellow
}

# 清理中间构建目录 build/，避免误点不含 _internal 依赖的中间态 exe
$BuildDir = Join-Path $ProjectRoot "build"
if (Test-Path $BuildDir) { Remove-Item -Recurse -Force $BuildDir }
Write-Host "==> Done! Launchable exe: $DistDir\IMA Sync.exe" -ForegroundColor Green
