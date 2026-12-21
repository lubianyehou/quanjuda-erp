param(
  [Parameter(Mandatory=$true)][string]$CredentialPath
)

$ErrorActionPreference = 'Stop'
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
[Console]::InputEncoding = $utf8NoBom
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom

function Protect-Value([string]$Value) {
  ConvertFrom-SecureString (ConvertTo-SecureString $Value -AsPlainText -Force)
}

$raw = [Console]::In.ReadToEnd()
if (-not $raw) { throw '没有收到Performance API配置。' }
$inputData = $raw | ConvertFrom-Json
$clientId = [string]$inputData.performance_client_id
$clientSecret = [string]$inputData.performance_client_secret
if (-not $clientId -or -not $clientSecret) {
  throw 'Ozon Performance Client ID 与 Client Secret 必须同时填写。'
}

$tokenBody = @{
  client_id=$clientId
  client_secret=$clientSecret
  grant_type='client_credentials'
} | ConvertTo-Json -Compress
$token = Invoke-RestMethod 'https://api-performance.ozon.ru/api/client/token' -Method Post -ContentType 'application/json' -Body $tokenBody
if (-not $token.access_token) { throw 'Performance API没有返回Access Token。' }

$target = [IO.Path]::GetFullPath($CredentialPath)
$parent = Split-Path -Parent $target
$null = New-Item -ItemType Directory -Force -Path $parent
$saved = [ordered]@{ platform='ozon'; created_at=(Get-Date).ToString('o') }
if (Test-Path -LiteralPath $target) {
  $existing = Get-Content -LiteralPath $target -Raw -Encoding UTF8 | ConvertFrom-Json
  foreach ($property in $existing.PSObject.Properties) {
    $saved[$property.Name] = $property.Value
  }
}
$saved.performance_client_id_protected = Protect-Value $clientId
$saved.performance_client_secret_protected = Protect-Value $clientSecret
$saved.performance_updated_at = (Get-Date).ToString('o')

$temporary = "$target.tmp"
[IO.File]::WriteAllText($temporary, ($saved | ConvertTo-Json -Depth 6), $utf8NoBom)
Move-Item -LiteralPath $temporary -Destination $target -Force
[pscustomobject]@{ads_supported=$true;validated=$true} | ConvertTo-Json -Compress
