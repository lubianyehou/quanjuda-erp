param(
  [switch]$Silent,
  [switch]$RemoveData,
  [int]$Port = 8765
)

$ErrorActionPreference = 'Stop'
$erpRoot = Split-Path -Parent $MyInvocation.MyCommand.Path

if (-not $Silent) {
  Add-Type -AssemblyName System.Windows.Forms
  $confirm = [System.Windows.Forms.MessageBox]::Show(
    "确定要卸载全聚达ERP吗？`n安装目录：$erpRoot`n`n点击「是」继续，下一步可选择是否保留您的数据库和API密钥。",
    "卸载全聚达ERP",
    [System.Windows.Forms.MessageBoxButtons]::YesNo,
    [System.Windows.Forms.MessageBoxIcon]::Question
  )
  if ($confirm -ne [System.Windows.Forms.DialogResult]::Yes) { exit 0 }

  $dataChoice = [System.Windows.Forms.MessageBox]::Show(
    "是否保留本地业务数据（data 目录中的数据库与 API 密钥）？`n`n点击「是」：保留 data 目录（推荐，重装后数据不丢失）`n点击「否」：彻底清空全部数据文件",
    "数据保留确认",
    [System.Windows.Forms.MessageBoxButtons]::YesNoCancel,
    [System.Windows.Forms.MessageBoxIcon]::Warning
  )
  if ($dataChoice -eq [System.Windows.Forms.DialogResult]::Cancel) { exit 0 }
  if ($dataChoice -eq [System.Windows.Forms.DialogResult]::No) { $RemoveData = $true }
}

# 1. Stop running ERP from this install directory
$stopScript = Join-Path $erpRoot 'Stop-ERP.ps1'
if (Test-Path -LiteralPath $stopScript) {
  try { & $stopScript -Port $Port | Out-Null } catch {}
}

# 2. Remove shortcuts (Desktop, Start Menu, Autostart)
$desktopLnk = Join-Path ([Environment]::GetFolderPath('Desktop')) '全聚达ERP.lnk'
$startupLnk = Join-Path ([Environment]::GetFolderPath('Startup')) '全聚达ERP.lnk'
$startMenuDir = Join-Path ([Environment]::GetFolderPath('Programs')) '全聚达ERP'

foreach ($p in @($desktopLnk, $startupLnk)) {
  if (Test-Path -LiteralPath $p) {
    Remove-Item -LiteralPath $p -Force -ErrorAction SilentlyContinue
  }
}
if (Test-Path -LiteralPath $startMenuDir) {
  Remove-Item -LiteralPath $startMenuDir -Recurse -Force -ErrorAction SilentlyContinue
}

# 3. Remove program files (and optionally data)
$keepData = -not $RemoveData
$children = Get-ChildItem -LiteralPath $erpRoot -Force -ErrorAction SilentlyContinue
foreach ($item in $children) {
  if ($keepData -and $item.Name -ieq 'data') { continue }
  if ($item.Name -ieq 'Uninstall-ERP.ps1' -or $item.Name -ieq '卸载全聚达ERP.cmd') { continue }
  Remove-Item -LiteralPath $item.FullName -Recurse -Force -ErrorAction SilentlyContinue
}

# Schedule delayed cleanup of remaining uninstaller files (and root folder if empty)
$cleanupCmd = if ($RemoveData) {
  "ping 127.0.0.1 -n 3 >nul & rd /s /q `"$erpRoot`""
} else {
  "ping 127.0.0.1 -n 3 >nul & del /f /q `"$erpRoot\Uninstall-ERP.ps1`" `"$erpRoot\卸载全聚达ERP.cmd`""
}
Start-Process -FilePath 'cmd.exe' -ArgumentList '/c', $cleanupCmd -WindowStyle Hidden

if (-not $Silent) {
  $doneMsg = if ($keepData) {
    "全聚达ERP程序与快捷方式已卸载。`n您的业务数据已保留在：$erpRoot\data"
  } else {
    "全聚达ERP及全部本地数据已彻底卸载。"
  }
  [System.Windows.Forms.MessageBox]::Show($doneMsg, "卸载完成", [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Information) | Out-Null
} else {
  Write-Host "卸载完成（RemoveData=$RemoveData）。"
}
