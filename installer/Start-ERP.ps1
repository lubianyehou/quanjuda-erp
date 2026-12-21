param(
  [int]$Port = 8765,
  [switch]$NoBrowser
)

$ErrorActionPreference = 'Stop'
$erpRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$bundledPython = Join-Path $erpRoot 'runtime\python\python.exe'
if (Test-Path -LiteralPath $bundledPython) {
  $pythonPath = $bundledPython
} else {
  $cmd = Get-Command python -ErrorAction SilentlyContinue
  if (-not $cmd) {
    Add-Type -AssemblyName System.Windows.Forms
    [System.Windows.Forms.MessageBox]::Show(
      "未找到内置 Python 运行时（runtime\python\python.exe），请重新运行安装程序修复。",
      "全聚达ERP 启动失败",
      [System.Windows.Forms.MessageBoxButtons]::OK,
      [System.Windows.Forms.MessageBoxIcon]::Error
    ) | Out-Null
    exit 1
  }
  $pythonPath = $cmd.Source
}

$healthUrl = "http://127.0.0.1:$Port/api/health"
$pageUrl = "http://127.0.0.1:$Port/"

Set-Location -LiteralPath $erpRoot

$listener = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if ($listener) {
  try {
    $health = Invoke-RestMethod -Uri $healthUrl -TimeoutSec 3
    if ($health.ok) {
      if (-not $NoBrowser) { Start-Process $pageUrl }
      Write-Host "全聚达ERP已经在运行（端口 $Port）。"
      exit 0
    }
  } catch {
    $msg = "端口 $Port 已被其他程序占用，请先关闭占用程序后再启动全聚达ERP。"
    Write-Error $msg
    if (-not $NoBrowser) {
      Add-Type -AssemblyName System.Windows.Forms
      [System.Windows.Forms.MessageBox]::Show($msg, "全聚达ERP 启动失败", [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Warning) | Out-Null
    }
    exit 1
  }
}

$dbPath = Join-Path $erpRoot 'data\erp.db'
$referencePath = Join-Path $erpRoot 'data\reference\20261117WB佣金.xlsx'
if (-not (Test-Path -LiteralPath $dbPath) -and (Test-Path -LiteralPath $referencePath)) {
  & $pythonPath -X utf8 (Join-Path $erpRoot 'import_wb_commission.py') $referencePath --source-date 2026-11-17 | Out-Null
  if ($LASTEXITCODE -ne 0) {
    throw '首次初始化数据库与WB佣金表失败。'
  }
}

$logDir = Join-Path $erpRoot 'data\logs'
$null = New-Item -ItemType Directory -Force -Path $logDir
$stdoutPath = Join-Path $logDir 'server.stdout.log'
$stderrPath = Join-Path $logDir 'server.stderr.log'

$serverProcess = Start-Process -FilePath $pythonPath `
  -ArgumentList @('-X', 'utf8', (Join-Path $erpRoot 'server.py'), '--host', '127.0.0.1', '--port', "$Port") `
  -WorkingDirectory $erpRoot -WindowStyle Hidden -PassThru `
  -RedirectStandardOutput $stdoutPath -RedirectStandardError $stderrPath

$ready = $false
for ($attempt = 0; $attempt -lt 60; $attempt++) {
  Start-Sleep -Milliseconds 250
  if ($serverProcess.HasExited) { break }
  try {
    $health = Invoke-RestMethod -Uri $healthUrl -TimeoutSec 2
    if ($health.ok) { $ready = $true; break }
  } catch {}
}

if (-not $ready) {
  if (-not $serverProcess.HasExited) { Stop-Process -Id $serverProcess.Id -Force -ErrorAction SilentlyContinue }
  $errorText = if (Test-Path -LiteralPath $stderrPath) {
    (Get-Content -LiteralPath $stderrPath -Tail 20 -ErrorAction SilentlyContinue) -join "`n"
  } else { '' }
  $failMsg = "ERP 服务启动失败。`n$errorText"
  if (-not $NoBrowser) {
    Add-Type -AssemblyName System.Windows.Forms
    [System.Windows.Forms.MessageBox]::Show($failMsg, "全聚达ERP 启动失败", [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Error) | Out-Null
  }
  throw $failMsg
}

if (-not $NoBrowser) {
  Start-Process $pageUrl
}
Write-Host "全聚达ERP已启动，进程ID：$($serverProcess.Id)，访问地址：$pageUrl"
