param(
  [switch]$Silent,
  [string]$InstallDir = '',
  [switch]$NoDesktopShortcut,
  [switch]$NoStartMenu,
  [switch]$NoAutostart,
  [switch]$NoLaunch,
  [int]$Port = 8765
)

$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$pkgRoot = Split-Path -Parent $scriptDir
$payloadDir = Join-Path $pkgRoot 'payload'
$appVersion = '2026-12-09'

if (-not (Test-Path -LiteralPath $payloadDir)) {
  throw "安装包不完整：未找到 payload 目录（$payloadDir）。请先将压缩包完整解压后再运行安装程序。"
}

function Get-DefaultInstallDir {
  if (Test-Path -LiteralPath 'D:\') {
    try {
      $probe = [System.IO.DriveInfo]::new('D')
      if ($probe.IsReady -and $probe.DriveType -eq [System.IO.DriveType]::Fixed) {
        return 'D:\全聚达ERP'
      }
    } catch {}
  }
  return 'C:\全聚达ERP'
}

function New-ShortcutFile {
  param(
    [string]$Path,
    [string]$TargetPath,
    [string]$Arguments,
    [string]$WorkingDirectory,
    [string]$IconPath,
    [string]$Description
  )
  $parent = Split-Path -Parent $Path
  if (-not (Test-Path -LiteralPath $parent)) {
    New-Item -ItemType Directory -Force -Path $parent | Out-Null
  }
  $shell = New-Object -ComObject WScript.Shell
  $sc = $shell.CreateShortcut($Path)
  $sc.TargetPath = $TargetPath
  $sc.Arguments = $Arguments
  $sc.WorkingDirectory = $WorkingDirectory
  if ($IconPath -and (Test-Path -LiteralPath $IconPath)) {
    $sc.IconLocation = "$IconPath,0"
  }
  $sc.Description = $Description
  $sc.Save()
}

function Invoke-ErpInstall {
  param(
    [string]$TargetDir,
    [bool]$CreateDesktop,
    [bool]$CreateStartMenu,
    [bool]$EnableAutostart,
    [bool]$LaunchAfter,
    [int]$ServerPort,
    [scriptblock]$OnProgress
  )

  $report = {
    param([int]$pct, [string]$msg)
    if ($OnProgress) { & $OnProgress $pct $msg } else { Write-Host "[$pct%] $msg" }
  }

  $TargetDir = $TargetDir.Trim().TrimEnd('\')
  if (-not $TargetDir) { throw '安装目录不能为空。' }

  $fullTarget = [System.IO.Path]::GetFullPath($TargetDir)
  $fullPkg = [System.IO.Path]::GetFullPath($pkgRoot)
  if ($fullTarget.ToLowerInvariant().StartsWith($fullPkg.ToLowerInvariant())) {
    throw "请不要将程序安装到解压安装包目录内部，请选择独立路径（例如 D:\全聚达ERP）。"
  }

  & $report 5 "准备安装目录：$fullTarget"
  $null = New-Item -ItemType Directory -Force -Path $fullTarget

  # 1. If an older instance in TargetDir is running, stop it safely before upgrading
  $existingStop = Join-Path $fullTarget 'Stop-ERP.ps1'
  if (Test-Path -LiteralPath $existingStop) {
    & $report 12 '检测到目标目录已有旧版安装，正在尝试停止运行中的 ERP 服务...'
    try { & $existingStop -Port $ServerPort | Out-Null } catch {}
    Start-Sleep -Milliseconds 500
  }

  # 2. Replace code/runtime directories cleanly while preserving user data/
  $replaceDirs = @('erp', 'static', 'scripts', 'runtime', 'assets')
  $step = 18
  foreach ($dirName in $replaceDirs) {
    $src = Join-Path $payloadDir $dirName
    $dst = Join-Path $fullTarget $dirName
    if (Test-Path -LiteralPath $src) {
      & $report $step "正在部署组件：$dirName ..."
      if (Test-Path -LiteralPath $dst) {
        Remove-Item -LiteralPath $dst -Recurse -Force
      }
      Copy-Item -LiteralPath $src -Destination $dst -Recurse -Force
    }
    $step += 10
  }

  # 3. Deploy config & reference data (preserve customized calendar.json & existing user database)
  & $report 70 '正在部署配置与通用参考表（保留已有业务数据）...'
  $cfgDir = Join-Path $fullTarget 'config'
  $null = New-Item -ItemType Directory -Force -Path $cfgDir
  Copy-Item -LiteralPath (Join-Path $payloadDir 'config\standalone.flag') -Destination (Join-Path $cfgDir 'standalone.flag') -Force
  $dstCal = Join-Path $cfgDir 'calendar.json'
  if (-not (Test-Path -LiteralPath $dstCal)) {
    Copy-Item -LiteralPath (Join-Path $payloadDir 'config\calendar.json') -Destination $dstCal -Force
  }

  $refDstDir = Join-Path $fullTarget 'data\reference'
  $null = New-Item -ItemType Directory -Force -Path $refDstDir
  Get-ChildItem -LiteralPath (Join-Path $payloadDir 'data\reference') -File -ErrorAction SilentlyContinue | ForEach-Object {
    Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $refDstDir $_.Name) -Force
  }
  $null = New-Item -ItemType Directory -Force -Path (Join-Path $fullTarget 'data\tmp')
  $null = New-Item -ItemType Directory -Force -Path (Join-Path $fullTarget 'data\logs')

  # 4. Copy root scripts & launch wrappers
  & $report 78 '正在写入启动、停止与卸载脚本...'
  Get-ChildItem -LiteralPath $payloadDir -File | ForEach-Object {
    Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $fullTarget $_.Name) -Force
  }

  # 5. First-time DB initialization (never overwrite existing erp.db!)
  $dbPath = Join-Path $fullTarget 'data\erp.db'
  $bundledPython = Join-Path $fullTarget 'runtime\python\python.exe'
  $refXlsx = Join-Path $fullTarget 'data\reference\20261117WB佣金.xlsx'
  if (-not (Test-Path -LiteralPath $dbPath)) {
    & $report 84 '首次安装：正在初始化独立数据库并导入 WB 通用佣金参考表...'
    Push-Location -LiteralPath $fullTarget
    try {
      if (Test-Path -LiteralPath $refXlsx) {
        $initOut = & $bundledPython -X utf8 (Join-Path $fullTarget 'import_wb_commission.py') $refXlsx --source-date 2026-11-17 2>&1
        if ($LASTEXITCODE -ne 0) {
          throw "数据库初始化失败：$($initOut -join ' ')"
        }
      } else {
        $initOut = & $bundledPython -X utf8 -c "from erp.db import init_db; init_db()" 2>&1
        if ($LASTEXITCODE -ne 0) {
          throw "数据库初始化失败：$($initOut -join ' ')"
        }
      }
    } finally {
      Pop-Location
    }
  } else {
    & $report 84 '检测到已有数据库 data\erp.db，已自动保留全部业务数据。'
  }

  # 6. Shortcuts
  $iconPath = Join-Path $fullTarget 'assets\app.ico'
  $startPs1 = Join-Path $fullTarget 'Start-ERP.ps1'
  $stopPs1 = Join-Path $fullTarget 'Stop-ERP.ps1'
  $uninstallPs1 = Join-Path $fullTarget 'Uninstall-ERP.ps1'

  if ($CreateDesktop) {
    & $report 90 '正在创建桌面快捷方式...'
    $desktopLnk = Join-Path ([Environment]::GetFolderPath('Desktop')) '全聚达ERP.lnk'
    New-ShortcutFile -Path $desktopLnk `
      -TargetPath 'powershell.exe' `
      -Arguments "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$startPs1`"" `
      -WorkingDirectory $fullTarget `
      -IconPath $iconPath `
      -Description '启动全聚达ERP并打开浏览器'
  }

  if ($CreateStartMenu) {
    & $report 93 '正在创建开始菜单快捷方式...'
    $menuDir = Join-Path ([Environment]::GetFolderPath('Programs')) '全聚达ERP'
    New-ShortcutFile -Path (Join-Path $menuDir '全聚达ERP.lnk') `
      -TargetPath 'powershell.exe' `
      -Arguments "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$startPs1`"" `
      -WorkingDirectory $fullTarget -IconPath $iconPath -Description '启动全聚达ERP'
    New-ShortcutFile -Path (Join-Path $menuDir '停止全聚达ERP.lnk') `
      -TargetPath 'powershell.exe' `
      -Arguments "-NoProfile -ExecutionPolicy Bypass -File `"$stopPs1`"" `
      -WorkingDirectory $fullTarget -IconPath $iconPath -Description '停止全聚达ERP后台服务'
    New-ShortcutFile -Path (Join-Path $menuDir '卸载全聚达ERP.lnk') `
      -TargetPath 'powershell.exe' `
      -Arguments "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$uninstallPs1`"" `
      -WorkingDirectory $fullTarget -IconPath $iconPath -Description '卸载全聚达ERP'
  }

  if ($EnableAutostart) {
    & $report 96 '正在配置开机自动后台启动...'
    & (Join-Path $fullTarget 'Install-Autostart.ps1') | Out-Null
  }

  if ($LaunchAfter) {
    & $report 98 '正在启动全聚达ERP服务并打开浏览器...'
    & $startPs1 -Port $ServerPort | Out-Null
  }

  & $report 100 "安装完成！安装路径：$fullTarget"
  return $fullTarget
}

if ($Silent) {
  $target = if ($InstallDir) { $InstallDir } else { Get-DefaultInstallDir }
  Invoke-ErpInstall `
    -TargetDir $target `
    -CreateDesktop (-not $NoDesktopShortcut) `
    -CreateStartMenu (-not $NoStartMenu) `
    -EnableAutostart (-not $NoAutostart) `
    -LaunchAfter (-not $NoLaunch) `
    -ServerPort $Port | Out-Null
  exit 0
}

# --- Native Windows Forms GUI Installer ---
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

$form = New-Object System.Windows.Forms.Form
$form.Text = "全聚达ERP · 独立版安装向导 ($appVersion)"
$form.Size = New-Object System.Drawing.Size(600, 495)
$form.StartPosition = 'CenterScreen'
$form.FormBorderStyle = 'FixedDialog'
$form.MaximizeBox = $false
$form.BackColor = [System.Drawing.Color]::FromArgb(248, 250, 252)
$form.Font = New-Object System.Drawing.Font('Microsoft YaHei UI', 9.5)

$icoPath = Join-Path $payloadDir 'assets\app.ico'
if (Test-Path -LiteralPath $icoPath) {
  try { $form.Icon = New-Object System.Drawing.Icon($icoPath) } catch {}
}

# Header Banner
$banner = New-Object System.Windows.Forms.Panel
$banner.Dock = 'Top'
$banner.Height = 86
$banner.BackColor = [System.Drawing.Color]::White
$form.Controls.Add($banner)

$accent = New-Object System.Windows.Forms.Panel
$accent.Dock = 'Top'
$accent.Height = 4
$accent.BackColor = [System.Drawing.Color]::FromArgb(2, 132, 199)
$banner.Controls.Add($accent)

$titleLbl = New-Object System.Windows.Forms.Label
$titleLbl.Text = '全聚达ERP · 独立店铺版安装向导'
$titleLbl.Font = New-Object System.Drawing.Font('Microsoft YaHei UI', 14, [System.Drawing.FontStyle]::Bold)
$titleLbl.ForeColor = [System.Drawing.Color]::FromArgb(15, 23, 42)
$titleLbl.Location = New-Object System.Drawing.Point(24, 18)
$titleLbl.AutoSize = $true
$banner.Controls.Add($titleLbl)

$subLbl = New-Object System.Windows.Forms.Label
$subLbl.Text = "版本 $appVersion · 内置精简 Python 运行时，无需额外安装环境 · 纯净独立运行"
$subLbl.Font = New-Object System.Drawing.Font('Microsoft YaHei UI', 9)
$subLbl.ForeColor = [System.Drawing.Color]::FromArgb(100, 116, 139)
$subLbl.Location = New-Object System.Drawing.Point(25, 52)
$subLbl.AutoSize = $true
$banner.Controls.Add($subLbl)

$sep = New-Object System.Windows.Forms.Panel
$sep.Dock = 'Bottom'
$sep.Height = 1
$sep.BackColor = [System.Drawing.Color]::FromArgb(226, 232, 240)
$banner.Controls.Add($sep)

# Install Directory Group
$dirLbl = New-Object System.Windows.Forms.Label
$dirLbl.Text = '安装位置：'
$dirLbl.Location = New-Object System.Drawing.Point(24, 104)
$dirLbl.AutoSize = $true
$dirLbl.ForeColor = [System.Drawing.Color]::FromArgb(30, 41, 59)
$form.Controls.Add($dirLbl)

$dirBox = New-Object System.Windows.Forms.TextBox
$dirBox.Text = if ($InstallDir) { $InstallDir } else { Get-DefaultInstallDir }
$dirBox.Location = New-Object System.Drawing.Point(24, 128)
$dirBox.Size = New-Object System.Drawing.Size(442, 28)
$form.Controls.Add($dirBox)

$browseBtn = New-Object System.Windows.Forms.Button
$browseBtn.Text = '浏览...'
$browseBtn.Location = New-Object System.Drawing.Point(476, 127)
$browseBtn.Size = New-Object System.Drawing.Size(84, 29)
$browseBtn.FlatStyle = 'Standard'
$browseBtn.Add_Click({
  $dlg = New-Object System.Windows.Forms.FolderBrowserDialog
  $dlg.Description = '请选择全聚达ERP安装目录'
  $dlg.SelectedPath = $dirBox.Text
  if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
    $chosen = $dlg.SelectedPath
    if (-not ($chosen -match '全聚达ERP$')) {
      $chosen = Join-Path $chosen '全聚达ERP'
    }
    $dirBox.Text = $chosen
  }
})
$form.Controls.Add($browseBtn)

# Checkboxes
$chkDesktop = New-Object System.Windows.Forms.CheckBox
$chkDesktop.Text = '创建桌面快捷方式（双击直接启动全聚达ERP）'
$chkDesktop.Checked = $true
$chkDesktop.Location = New-Object System.Drawing.Point(26, 168)
$chkDesktop.AutoSize = $true
$form.Controls.Add($chkDesktop)

$chkMenu = New-Object System.Windows.Forms.CheckBox
$chkMenu.Text = '创建开始菜单快捷方式（含启动、停止与卸载）'
$chkMenu.Checked = $true
$chkMenu.Location = New-Object System.Drawing.Point(26, 196)
$chkMenu.AutoSize = $true
$form.Controls.Add($chkMenu)

$chkAuto = New-Object System.Windows.Forms.CheckBox
$chkAuto.Text = '开机登录后自动在后台启动 ERP（保证定时同步与评价回复正常运行）'
$chkAuto.Checked = $true
$chkAuto.Location = New-Object System.Drawing.Point(26, 224)
$chkAuto.AutoSize = $true
$form.Controls.Add($chkAuto)

$chkLaunch = New-Object System.Windows.Forms.CheckBox
$chkLaunch.Text = '安装完成后立即启动 ERP 并打开浏览器'
$chkLaunch.Checked = $true
$chkLaunch.Location = New-Object System.Drawing.Point(26, 252)
$chkLaunch.AutoSize = $true
$form.Controls.Add($chkLaunch)

$tipLbl = New-Object System.Windows.Forms.Label
$tipLbl.Text = '说明：本包为纯净独立版，不含原电脑店铺与密钥。若目标目录已有旧版，将自动保留 data 业务数据。'
$tipLbl.ForeColor = [System.Drawing.Color]::FromArgb(71, 85, 105)
$tipLbl.Font = New-Object System.Drawing.Font('Microsoft YaHei UI', 8.5)
$tipLbl.Location = New-Object System.Drawing.Point(24, 286)
$tipLbl.Size = New-Object System.Drawing.Size(536, 22)
$form.Controls.Add($tipLbl)

# Progress & Log
$progressBar = New-Object System.Windows.Forms.ProgressBar
$progressBar.Location = New-Object System.Drawing.Point(24, 314)
$progressBar.Size = New-Object System.Drawing.Size(536, 18)
$progressBar.Minimum = 0
$progressBar.Maximum = 100
$form.Controls.Add($progressBar)

$logBox = New-Object System.Windows.Forms.TextBox
$logBox.Multiline = $true
$logBox.ReadOnly = $true
$logBox.ScrollBars = 'Vertical'
$logBox.BackColor = [System.Drawing.Color]::White
$logBox.ForeColor = [System.Drawing.Color]::FromArgb(51, 65, 85)
$logBox.Font = New-Object System.Drawing.Font('Microsoft YaHei UI', 8.5)
$logBox.Location = New-Object System.Drawing.Point(24, 340)
$logBox.Size = New-Object System.Drawing.Size(536, 62)
$logBox.Text = "准备就绪。点击「开始安装」即可完成一键部署。"
$form.Controls.Add($logBox)

# Buttons
$cancelBtn = New-Object System.Windows.Forms.Button
$cancelBtn.Text = '关闭'
$cancelBtn.Location = New-Object System.Drawing.Point(368, 414)
$cancelBtn.Size = New-Object System.Drawing.Size(88, 32)
$cancelBtn.Add_Click({ $form.Close() })
$form.Controls.Add($cancelBtn)

$installBtn = New-Object System.Windows.Forms.Button
$installBtn.Text = '开始安装'
$installBtn.Location = New-Object System.Drawing.Point(464, 414)
$installBtn.Size = New-Object System.Drawing.Size(96, 32)
$installBtn.BackColor = [System.Drawing.Color]::FromArgb(2, 132, 199)
$installBtn.ForeColor = [System.Drawing.Color]::White
$installBtn.FlatStyle = 'Flat'
$installBtn.FlatAppearance.BorderSize = 0

$installBtn.Add_Click({
  $installBtn.Enabled = $false
  $browseBtn.Enabled = $false
  $dirBox.Enabled = $false
  $chkDesktop.Enabled = $false
  $chkMenu.Enabled = $false
  $chkAuto.Enabled = $false
  $chkLaunch.Enabled = $false
  $cancelBtn.Enabled = $false
  $logBox.Clear()

  $onProgress = {
    param([int]$pct, [string]$msg)
    $progressBar.Value = [Math]::Min(100, [Math]::Max(0, $pct))
    $logBox.AppendText("[$pct%] $msg`r`n")
    [System.Windows.Forms.Application]::DoEvents()
  }

  try {
    $installedPath = Invoke-ErpInstall `
      -TargetDir $dirBox.Text `
      -CreateDesktop $chkDesktop.Checked `
      -CreateStartMenu $chkMenu.Checked `
      -EnableAutostart $chkAuto.Checked `
      -LaunchAfter $chkLaunch.Checked `
      -ServerPort $Port `
      -OnProgress $onProgress

    $installBtn.Text = '安装完成'
    $cancelBtn.Enabled = $true
    $cancelBtn.Text = '完成并退出'
    [System.Windows.Forms.MessageBox]::Show(
      "全聚达ERP 安装成功！`n`n安装目录：$installedPath`n访问地址：http://127.0.0.1:$Port/`n`n首次使用请进入「数据更新中心 → 店铺API」添加您的店铺密钥。",
      "安装完成",
      [System.Windows.Forms.MessageBoxButtons]::OK,
      [System.Windows.Forms.MessageBoxIcon]::Information
    ) | Out-Null
  } catch {
    $errMsg = $_.Exception.Message
    $logBox.AppendText("[错误] $errMsg`r`n")
    [System.Windows.Forms.MessageBox]::Show(
      "安装过程中出现错误：`n$errMsg",
      "安装失败",
      [System.Windows.Forms.MessageBoxButtons]::OK,
      [System.Windows.Forms.MessageBoxIcon]::Error
    ) | Out-Null
    $installBtn.Enabled = $true
    $browseBtn.Enabled = $true
    $dirBox.Enabled = $true
    $chkDesktop.Enabled = $true
    $chkMenu.Enabled = $true
    $chkAuto.Enabled = $true
    $chkLaunch.Enabled = $true
    $cancelBtn.Enabled = $true
  }
})
$form.Controls.Add($installBtn)

[void]$form.ShowDialog()
