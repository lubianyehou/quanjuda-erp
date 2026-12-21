param(
  [switch]$Remove
)

$ErrorActionPreference = 'Stop'
$erpRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$startupFolder = [Environment]::GetFolderPath('Startup')
$shortcutPath = Join-Path $startupFolder '全聚达ERP.lnk'

if ($Remove) {
  if (Test-Path -LiteralPath $shortcutPath) {
    Remove-Item -LiteralPath $shortcutPath -Force
    Write-Host "已取消开机自动启动：$shortcutPath"
  } else {
    Write-Host "当前未设置开机自动启动。"
  }
  exit 0
}

$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = 'powershell.exe'
$shortcut.Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$(Join-Path $erpRoot 'Start-ERP.ps1')`" -NoBrowser"
$shortcut.WorkingDirectory = $erpRoot
$iconPath = Join-Path $erpRoot 'assets\app.ico'
if (Test-Path -LiteralPath $iconPath) {
  $shortcut.IconLocation = "$iconPath,0"
}
$shortcut.Description = '全聚达ERP 后台服务自动启动'
$shortcut.Save()
Write-Host "已设置当前 Windows 用户登录后自动后台启动：$shortcutPath"
