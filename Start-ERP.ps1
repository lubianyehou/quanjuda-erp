$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = (Get-Command python -ErrorAction Stop).Source
Set-Location -LiteralPath $root
& $python (Join-Path $root 'server.py') --host 127.0.0.1 --port 8765
