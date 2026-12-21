param(
  [int]$Port = 8765
)

$ErrorActionPreference = 'Stop'
$erpRoot = (Split-Path -Parent $MyInvocation.MyCommand.Path).ToLowerInvariant()
$listeners = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
if (-not $listeners) {
  Write-Host "全聚达ERP当前未运行（端口 $Port）。"
  exit 0
}

$stopped = 0
foreach ($listener in $listeners) {
  $process = Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)" -ErrorAction SilentlyContinue
  if (-not $process) { continue }
  $commandLine = [string]$process.CommandLine
  if ($process.Name -notmatch '^python' -or $commandLine.ToLowerInvariant() -notmatch 'server\.py' -or $commandLine.ToLowerInvariant() -notmatch [regex]::Escape($erpRoot)) {
    throw "端口 $Port 由其他目录或程序占用，已拒绝停止：$commandLine"
  }
  Stop-Process -Id $listener.OwningProcess -Force
  $stopped++
  Write-Host "全聚达ERP已停止（进程ID：$($listener.OwningProcess)）。"
}
if ($stopped -eq 0) {
  Write-Host "未找到属于当前安装目录的 ERP 进程。"
}
