$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$data = Join-Path $root 'data'
if (-not (Test-Path -LiteralPath $data)) { New-Item -ItemType Directory -Path $data | Out-Null }
$log = Join-Path $data 'scheduled-sync.log'
$bundledPython = Join-Path $root 'runtime\python\python.exe'
$python = if (Test-Path -LiteralPath $bundledPython) { $bundledPython } else { (Get-Command python -ErrorAction Stop).Source }
Set-Location -LiteralPath $root
try {
  & $python (Join-Path $root 'scheduled_sync.py') *>> $log
}
catch {
  ("{0} ERROR {1}" -f (Get-Date -Format o), $_.Exception.Message) | Add-Content -LiteralPath $log
  throw
}
