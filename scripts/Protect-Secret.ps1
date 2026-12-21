param(
  [Parameter(Mandatory=$true)][ValidateSet('Protect','Unprotect')][string]$Action,
  [Parameter(Mandatory=$true)][string]$Path
)

$ErrorActionPreference = 'Stop'
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
[Console]::InputEncoding = $utf8NoBom
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom

$target = [IO.Path]::GetFullPath($Path)

if ($Action -eq 'Protect') {
  $secret = ([Console]::In.ReadToEnd()).Trim()
  if (-not $secret) { throw '密钥不能为空。' }
  $protected = ConvertFrom-SecureString (ConvertTo-SecureString $secret -AsPlainText -Force)
  $parent = Split-Path -Parent $target
  $null = New-Item -ItemType Directory -Force -Path $parent
  $payload = [ordered]@{
    secret_protected = $protected
    updated_at = (Get-Date).ToString('o')
  }
  [IO.File]::WriteAllText($target, ($payload | ConvertTo-Json -Depth 4), $utf8NoBom)
  $secret = $null
  [pscustomobject]@{ ok = $true } | ConvertTo-Json -Compress
}
else {
  if (-not (Test-Path -LiteralPath $target)) { throw '密钥文件不存在。' }
  $entry = Get-Content -Raw -Encoding UTF8 -LiteralPath $target | ConvertFrom-Json
  $secure = ConvertTo-SecureString ([string]$entry.secret_protected)
  $plain = ([pscredential]::new('secret', $secure)).GetNetworkCredential().Password
  [Console]::Out.Write($plain)
  $plain = $null
}
