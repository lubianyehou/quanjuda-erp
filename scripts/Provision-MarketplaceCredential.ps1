param(
  [Parameter(Mandatory=$true)][ValidateSet('ozon','wb','kaspi')][string]$Platform,
  [Parameter(Mandatory=$true)][string]$OutputPath
)

$ErrorActionPreference = 'Stop'
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
[Console]::InputEncoding = $utf8NoBom
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom

$raw = [Console]::In.ReadToEnd()
if (-not $raw) { throw '没有收到API配置。' }
$inputData = $raw | ConvertFrom-Json

function Protect-Value([string]$Value) {
  if (-not $Value) { return $null }
  ConvertFrom-SecureString (ConvertTo-SecureString $Value -AsPlainText -Force)
}

function Require-Value([string]$Value, [string]$Label) {
  if (-not $Value) { throw "$Label 不能为空。" }
}

function Get-ApiRequestId([string]$RawBody) {
  if (-not $RawBody) { return $null }
  try {
    $body = $RawBody | ConvertFrom-Json
    if ($body.requestId) { return [string]$body.requestId }
  } catch {}
  $match = [regex]::Match($RawBody, '"requestId"\s*:\s*"([^"\r\n]+)"')
  if ($match.Success) { return $match.Groups[1].Value }
  return $null
}

function Throw-WbValidationError([int]$StatusCode, [string]$RawBody) {
  $requestId = Get-ApiRequestId $RawBody
  $requestNote = if ($requestId) { "；requestId：$requestId" } else { '' }
  if ($StatusCode -eq 401) {
    throw "WB Token 无效或格式不完整（HTTP 401）。请重新复制完整 Token，确认没有空格、换行或中文标点$requestNote"
  }
  if ($StatusCode -eq 403) {
    throw "WB Token 没有访问店铺信息的权限（HTTP 403）。请在 WB 卖家后台重新生成或调整 Token，并开通店铺信息/common-api 权限$requestNote"
  }
  if ($StatusCode -eq 429) {
    throw "WB API 请求过于频繁（HTTP 429），请稍后重试$requestNote"
  }
  if ($StatusCode -ge 500) {
    throw "WB API 网关暂时异常（HTTP $StatusCode），请稍后重试$requestNote"
  }
  throw "WB API 验证失败（HTTP $StatusCode）。请检查 Token 是否完整、有效且权限正确$requestNote"
}

function Invoke-WbSellerInfo([string]$Token) {
  $tmp = New-TemporaryFile
  try {
    $curlArgs = @(
      '--ssl-no-revoke','--silent','--show-error','--output',$tmp.FullName,
      '--write-out','%{http_code}','--connect-timeout','20','--max-time','60',
      'https://common-api.wildberries.ru/api/v1/seller-info',
      '-H',"Authorization: $Token",'-H','Accept: application/json'
    )
    $statusText = & curl.exe @curlArgs
    $curlExit = $LASTEXITCODE
    $rawBody = Get-Content -Raw -Encoding UTF8 -LiteralPath $tmp.FullName -ErrorAction SilentlyContinue
    if ($curlExit -ne 0) {
      throw "无法连接 WB API（curl退出码 $curlExit），请检查网络或稍后重试。"
    }
    $statusCode = 0
    if (-not [int]::TryParse(([string]$statusText).Trim(), [ref]$statusCode)) {
      throw 'WB API 没有返回有效的HTTP状态码，请稍后重试。'
    }
    if ($statusCode -lt 200 -or $statusCode -ge 300) {
      Throw-WbValidationError $statusCode $rawBody
    }
    try {
      return ($rawBody | ConvertFrom-Json)
    } catch {
      throw 'WB API验证成功，但返回内容不是有效JSON。'
    }
  } finally {
    Remove-Item -LiteralPath $tmp.FullName -ErrorAction SilentlyContinue
  }
}

$identity = $null
$adsSupported = $false
$saved = [ordered]@{ platform=$Platform; created_at=(Get-Date).ToString('o') }

if ($Platform -eq 'ozon') {
  $sellerClientId = [string]$inputData.seller_client_id
  $sellerApiKey = [string]$inputData.seller_api_key
  $performanceClientId = [string]$inputData.performance_client_id
  $performanceClientSecret = [string]$inputData.performance_client_secret
  Require-Value $sellerClientId 'Ozon Seller Client-Id'
  Require-Value $sellerApiKey 'Ozon Seller Api-Key'
  if (($performanceClientId -and -not $performanceClientSecret) -or ($performanceClientSecret -and -not $performanceClientId)) {
    throw 'Ozon Performance Client ID 与 Client Secret 必须同时填写。'
  }
  $seller = Invoke-RestMethod 'https://api-seller.ozon.ru/v1/seller/info' -Method Post -Headers @{
    'Client-Id'=$sellerClientId; 'Api-Key'=$sellerApiKey
  } -ContentType 'application/json' -Body '{}'
  $identity = [string]$seller.company.name
  if (-not $identity) { $identity = [string]$seller.name }
  if (-not $identity) { throw 'Seller API验证成功，但没有返回店铺名称。' }
  $saved.seller_client_id_protected = Protect-Value $sellerClientId
  $saved.seller_api_key_protected = Protect-Value $sellerApiKey
  if ($performanceClientId) {
    $tokenBody = @{client_id=$performanceClientId;client_secret=$performanceClientSecret;grant_type='client_credentials'} | ConvertTo-Json -Compress
    $token = Invoke-RestMethod 'https://api-performance.ozon.ru/api/client/token' -Method Post -ContentType 'application/json' -Body $tokenBody
    if (-not $token.access_token) { throw 'Performance API没有返回Access Token。' }
    $saved.performance_client_id_protected = Protect-Value $performanceClientId
    $saved.performance_client_secret_protected = Protect-Value $performanceClientSecret
    $adsSupported = $true
  }
}
elseif ($Platform -eq 'wb') {
  $token = ([string]$inputData.api_token).Trim()
  Require-Value $token 'WB API Token'
  $seller = Invoke-WbSellerInfo $token
  $identity = [string]$seller.tradeMark
  if (-not $identity) { throw 'WB API验证成功，但没有返回tradeMark。' }
  $saved.token_protected = Protect-Value $token
  $adsSupported = $true
}
else {
  $token = [string]$inputData.api_token
  Require-Value $token 'Kaspi API Token'
  $to = [DateTimeOffset]::Now.ToUnixTimeMilliseconds()
  $from = [DateTimeOffset]::Now.AddDays(-13).ToUnixTimeMilliseconds()
  $query = 'page[number]=0&page[size]=1&filter[orders][state]=NEW&filter[orders][creationDate][$ge]=' + $from + '&filter[orders][creationDate][$le]=' + $to
  $null = Invoke-RestMethod ('https://kaspi.kz/shop/api/v2/orders?' + $query) -Headers @{
    'X-Auth-Token'=$token; Accept='application/vnd.api+json'; 'Content-Type'='application/vnd.api+json'
  }
  $identity = [string]$inputData.store_name
  $saved.token_protected = Protect-Value $token
}

$target = [IO.Path]::GetFullPath($OutputPath)
$parent = Split-Path -Parent $target
$null = New-Item -ItemType Directory -Force -Path $parent
[IO.File]::WriteAllText($target, ($saved | ConvertTo-Json -Depth 6), $utf8NoBom)
[pscustomobject]@{identity=$identity;ads_supported=$adsSupported;credential_path=$target} | ConvertTo-Json -Compress
