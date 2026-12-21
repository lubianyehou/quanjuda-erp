param(
  [string]$Version = '20261209',
  [string]$EmbedPythonZip = ''
)

$ErrorActionPreference = 'Stop'
$erpRoot = Split-Path -Parent $PSScriptRoot
$distRoot = Join-Path $erpRoot 'dist'
$cacheDir = Join-Path $erpRoot 'build_cache'
$installerSrc = Join-Path $erpRoot 'installer'

$pkgName = "全聚达ERP-安装包-$Version"
$stageDir = Join-Path $distRoot $pkgName
$payloadDir = Join-Path $stageDir 'payload'
$zipPath = Join-Path $distRoot "$pkgName.zip"

# 1. Locate embedded Python zip
if (-not $EmbedPythonZip) {
  $found = Get-ChildItem -LiteralPath $cacheDir -Filter 'python-3.13.*-embed-amd64.zip' -ErrorAction SilentlyContinue |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
  if (-not $found) {
    throw "未找到精简 Python 嵌入式压缩包，请先将其放入 $cacheDir"
  }
  $EmbedPythonZip = $found.FullName
}
Write-Host "使用内置 Python 运行时包：$EmbedPythonZip"

# Helper: write UTF-8 with BOM for Windows PowerShell 5.1 Chinese compatibility
function Write-Utf8BomFile {
  param([string]$Path, [string]$Content)
  $utf8Bom = New-Object System.Text.UTF8Encoding($true)
  [System.IO.File]::WriteAllText($Path, $Content, $utf8Bom)
}

function Ensure-Utf8BomCopy {
  param([string]$Src, [string]$Dst)
  $text = [System.IO.File]::ReadAllText($Src, [System.Text.Encoding]::UTF8)
  Write-Utf8BomFile -Path $Dst -Content $text
}

# Helper: write pure ASCII .cmd wrapper (CRLF)
function Write-AsciiCmd {
  param([string]$Path, [string[]]$Lines)
  $content = ($Lines -join "`r`n") + "`r`n"
  [System.IO.File]::WriteAllText($Path, $content, [System.Text.Encoding]::ASCII)
}

# 2. Clean staging directory
if (Test-Path -LiteralPath $stageDir) {
  Remove-Item -LiteralPath $stageDir -Recurse -Force
}
if (Test-Path -LiteralPath $zipPath) {
  Remove-Item -LiteralPath $zipPath -Force
}
$null = New-Item -ItemType Directory -Force -Path $payloadDir
$null = New-Item -ItemType Directory -Force -Path (Join-Path $stageDir 'installer')

# 3. Top-level installer entry & guide
Write-AsciiCmd -Path (Join-Path $stageDir '双击安装-全聚达ERP.cmd') -Lines @(
  '@echo off',
  'powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0installer\Install-Wizard.ps1" %*'
)
Ensure-Utf8BomCopy -Src (Join-Path $installerSrc 'Install-Wizard.ps1') -Dst (Join-Path $stageDir 'installer\Install-Wizard.ps1')
Copy-Item -LiteralPath (Join-Path $installerSrc '使用说明.txt') -Destination (Join-Path $stageDir '使用说明.txt') -Force

# 4. Stage clean ERP application code into payload/
$rootPyFiles = @('server.py', 'import_wb_commission.py', 'scheduled_sync.py', 'sync_cli.py')
foreach ($f in $rootPyFiles) {
  Copy-Item -LiteralPath (Join-Path $erpRoot $f) -Destination (Join-Path $payloadDir $f) -Force
}
foreach ($ps in @('Run-ScheduledSync.ps1', 'Install-Schedule.ps1')) {
  Ensure-Utf8BomCopy -Src (Join-Path $erpRoot $ps) -Dst (Join-Path $payloadDir $ps)
}

# erp/*.py
$erpDst = Join-Path $payloadDir 'erp'
$null = New-Item -ItemType Directory -Force -Path $erpDst
Get-ChildItem -LiteralPath (Join-Path $erpRoot 'erp') -Filter '*.py' -File | ForEach-Object {
  Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $erpDst $_.Name) -Force
}

# static/*
$staticDst = Join-Path $payloadDir 'static'
Copy-Item -LiteralPath (Join-Path $erpRoot 'static') -Destination $staticDst -Recurse -Force

# scripts/* (exclude Build-Installer.ps1 and __pycache__)
$scriptsDst = Join-Path $payloadDir 'scripts'
$null = New-Item -ItemType Directory -Force -Path $scriptsDst
Get-ChildItem -LiteralPath (Join-Path $erpRoot 'scripts') -File | Where-Object {
  $_.Name -ne 'Build-Installer.ps1' -and $_.Extension -ne '.pyc'
} | ForEach-Object {
  if ($_.Extension -eq '.ps1') {
    Ensure-Utf8BomCopy -Src $_.FullName -Dst (Join-Path $scriptsDst $_.Name)
  } else {
    Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $scriptsDst $_.Name) -Force
  }
}

# config/calendar.json + standalone.flag
$cfgDst = Join-Path $payloadDir 'config'
$null = New-Item -ItemType Directory -Force -Path $cfgDst
Copy-Item -LiteralPath (Join-Path $erpRoot 'config\calendar.json') -Destination (Join-Path $cfgDst 'calendar.json') -Force
Write-Utf8BomFile -Path (Join-Path $cfgDst 'standalone.flag') -Content "standalone=1`nversion=$Version`n"

# data/reference (only generic WB commission reference table; ZERO user db/credentials!)
$refDst = Join-Path $payloadDir 'data\reference'
$null = New-Item -ItemType Directory -Force -Path $refDst
$wbRef = Join-Path $erpRoot 'data\reference\20261117WB佣金.xlsx'
if (Test-Path -LiteralPath $wbRef) {
  Copy-Item -LiteralPath $wbRef -Destination (Join-Path $refDst '20261117WB佣金.xlsx') -Force
}

# assets/app.ico
$assetsDst = Join-Path $payloadDir 'assets'
$null = New-Item -ItemType Directory -Force -Path $assetsDst
Copy-Item -LiteralPath (Join-Path $installerSrc 'app.ico') -Destination (Join-Path $assetsDst 'app.ico') -Force

# Installed helper scripts & .cmd launchers inside payload/
foreach ($ps in @('Start-ERP.ps1', 'Stop-ERP.ps1', 'Install-Autostart.ps1', 'Uninstall-ERP.ps1')) {
  Ensure-Utf8BomCopy -Src (Join-Path $installerSrc $ps) -Dst (Join-Path $payloadDir $ps)
}
Copy-Item -LiteralPath (Join-Path $installerSrc '使用说明.txt') -Destination (Join-Path $payloadDir '使用说明.txt') -Force

Write-AsciiCmd -Path (Join-Path $payloadDir '启动全聚达ERP.cmd') -Lines @(
  '@echo off',
  'powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0Start-ERP.ps1" %*'
)
Write-AsciiCmd -Path (Join-Path $payloadDir '停止全聚达ERP.cmd') -Lines @(
  '@echo off',
  'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Stop-ERP.ps1" %*',
  'pause'
)
Write-AsciiCmd -Path (Join-Path $payloadDir '设置开机自启.cmd') -Lines @(
  '@echo off',
  'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Install-Autostart.ps1" %*',
  'pause'
)
Write-AsciiCmd -Path (Join-Path $payloadDir '卸载全聚达ERP.cmd') -Lines @(
  '@echo off',
  'powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0Uninstall-ERP.ps1" %*'
)

# 5. Extract embedded Python 3.13 + bundle tzdata for ZoneInfo on Windows
$pyDst = Join-Path $payloadDir 'runtime\python'
$null = New-Item -ItemType Directory -Force -Path $pyDst
Expand-Archive -LiteralPath $EmbedPythonZip -DestinationPath $pyDst -Force

$tzSrc = (& python -c "import tzdata, pathlib; print(pathlib.Path(tzdata.__file__).parent)").Trim()
if (-not (Test-Path -LiteralPath $tzSrc)) {
  throw "未找到本机 tzdata 包路径：$tzSrc"
}
$siteDst = Join-Path $pyDst 'Lib\site-packages'
$null = New-Item -ItemType Directory -Force -Path $siteDst
Copy-Item -LiteralPath $tzSrc -Destination (Join-Path $siteDst 'tzdata') -Recurse -Force
Get-ChildItem -LiteralPath (Join-Path $siteDst 'tzdata') -Directory -Filter '__pycache__' -Recurse |
  Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

# Configure python313._pth so embedded Python finds ERP root (..\..) and tzdata (Lib\site-packages)
$pthFile = Get-ChildItem -LiteralPath $pyDst -Filter 'python*._pth' | Select-Object -First 1
if (-not $pthFile) {
  throw "精简 Python 目录中未找到 ._pth 配置文件"
}
$zipStdlib = (Get-ChildItem -LiteralPath $pyDst -Filter 'python*.zip' | Select-Object -First 1).Name
$pthContent = @(
  $zipStdlib,
  '.',
  'Lib\site-packages',
  '..\..',
  'import site'
) -join "`r`n"
[System.IO.File]::WriteAllText($pthFile.FullName, $pthContent + "`r`n", [System.Text.Encoding]::ASCII)

# 6. Strict cleanliness & privacy audit
$forbidden = Get-ChildItem -LiteralPath $stageDir -Recurse -Force | Where-Object {
  $_.Name -match '\.(db|db-wal|db-shm|sqlite|sqlite3|log|pyc)$' -or
  $_.Name -match 'dpapi' -or
  $_.Name -in @('__pycache__', 'credentials', 'seed', 'work', 'backups', 'tests')
}
if ($forbidden) {
  $list = ($forbidden | ForEach-Object { $_.FullName }) -join "`n"
  throw "打包安全检查失败，发现禁止包含的文件或目录：`n$list"
}
Write-Host '安全与隐私检查通过：零数据库、零API密钥、零缓存文件。'

# 7. Create UTF-8 ZIP archive with maximum deflate compression via Python zipfile
& python -X utf8 -c @"
import os, pathlib, zipfile

stage = pathlib.Path(r'$stageDir')
out_zip = pathlib.Path(r'$zipPath')
root_name = stage.name
count = 0
with zipfile.ZipFile(out_zip, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
    for path in sorted(stage.rglob('*')):
        if path.is_file():
            arcname = pathlib.PurePosixPath(root_name) / path.relative_to(stage).as_posix()
            zf.write(path, str(arcname))
            count += 1
print(f'Packed {count} files into {out_zip} ({out_zip.stat().st_size:,} bytes)')
"@
if ($LASTEXITCODE -ne 0) {
  throw '生成 ZIP 压缩包失败。'
}

Write-Host "安装包已生成：$zipPath"
