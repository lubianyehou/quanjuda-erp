param([string]$CredentialPath='',[string]$ExpectedIdentity='')
$ErrorActionPreference = 'Stop'
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
[Console]::InputEncoding = $utf8NoBom
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom
$token = $null
try {
  if ($CredentialPath) {
    $entry = Get-Content -Raw -Encoding UTF8 -LiteralPath $CredentialPath | ConvertFrom-Json
    $secure = ConvertTo-SecureString ([string]$entry.token_protected)
    $credential = [pscredential]::new('wb',$secure)
    $token = $credential.GetNetworkCredential().Password
    $env:WB_API_TOKEN = $token
  }
  if (-not $env:WB_API_TOKEN) { throw 'WB_API_TOKEN is missing.' }

  function Invoke-CurlJson {
    param([string]$Uri,[string]$Method='GET',[string]$BodyJson='',[int]$MaxAttempts=4)
    for ($attempt=0; $attempt -lt $MaxAttempts; $attempt++) {
      $tmp = New-TemporaryFile
      $hdr = New-TemporaryFile
      $bodyTmp = $null
      try {
        $curlArgs = @('--ssl-no-revoke','--silent','--show-error','-D',$hdr.FullName,'--output',$tmp.FullName,'--write-out','%{http_code}','--connect-timeout','30','--max-time','120','-X',$Method,$Uri,'-H',"Authorization: $env:WB_API_TOKEN",'-H','Content-Type: application/json')
        if ($BodyJson) {
          $bodyTmp = New-TemporaryFile
          [System.IO.File]::WriteAllText($bodyTmp.FullName, $BodyJson, $utf8NoBom)
          $curlArgs += @('--data-binary',"@$($bodyTmp.FullName)")
        }
        $status = & curl.exe @curlArgs
        $raw = Get-Content -Raw -Encoding UTF8 -LiteralPath $tmp.FullName -ErrorAction SilentlyContinue
        if ($LASTEXITCODE -eq 0 -and [int]$status -ge 200 -and [int]$status -lt 300) { return ($raw | ConvertFrom-Json) }
        if ($attempt -eq ($MaxAttempts-1)) { throw "WB HTTP $status`: $raw" }
        $waitSeconds = 4 * ($attempt + 1)
        if ([int]$status -eq 429) {
          $retryHeader = Get-Content -LiteralPath $hdr.FullName -ErrorAction SilentlyContinue | Where-Object { $_ -match '^(?i)(x-ratelimit-retry|retry-after)\s*:\s*(\d+)' } | Select-Object -First 1
          if ($retryHeader -and $retryHeader -match '(\d+)') {
            $retryVal = [int]$Matches[1]
            if ($retryVal -gt 120) { throw "WB HTTP $status`: $raw" }
            $waitSeconds = [Math]::Max($waitSeconds, [Math]::Min($retryVal + 1, 65))
          }
        }
        Start-Sleep -Seconds $waitSeconds
      } finally {
        Remove-Item -LiteralPath $tmp.FullName,$hdr.FullName -ErrorAction SilentlyContinue
        if ($bodyTmp) { Remove-Item -LiteralPath $bodyTmp.FullName -ErrorAction SilentlyContinue }
      }
    }
  }

  function Resolve-WbIdentity {
    param([string]$Expected)
    try {
      $seller = Invoke-CurlJson 'https://common-api.wildberries.ru/api/v1/seller-info' 'GET' '' 1
      $tradeMark = [string]$seller.tradeMark
      if ($Expected -and $tradeMark -ne $Expected) { throw "WB identity mismatch: $tradeMark" }
      return $tradeMark
    } catch {
      $msg = [string]$_.Exception.Message
      if ($Expected -and $msg -match 'WB HTTP 429') {
        return $Expected
      }
      throw
    }
  }

  $identity = Resolve-WbIdentity -Expected $ExpectedIdentity
  $cards = @(); $cursor = @{limit=100}
  do {
    $body = @{settings=@{cursor=$cursor;filter=@{withPhoto=-1}}} | ConvertTo-Json -Depth 10
    $response = Invoke-CurlJson 'https://content-api.wildberries.ru/content/v2/get/cards/list' 'POST' $body
    $cards += @($response.cards)
    $cursor = @{limit=100;updatedAt=$response.cursor.updatedAt;nmID=$response.cursor.nmID}
    if ([int]$response.cursor.total -eq 100) { Start-Sleep -Milliseconds 650 }
  } while ([int]$response.cursor.total -eq 100)

  [pscustomobject]@{
    identity=$identity
    items=@($cards | ForEach-Object { [pscustomobject]@{
      platform_sku=[string]$_.vendorCode; external_id=[string]$_.nmID
      subject_id=[int]$_.subjectID; subject_name=[string]$_.subjectName
      name=if ($_.title) {[string]$_.title} elseif ($_.subjectName) {[string]$_.subjectName} else {[string]$_.vendorCode}
    }})
  } | ConvertTo-Json -Depth 8
} finally {
  if ($CredentialPath) { Remove-Item Env:WB_API_TOKEN -ErrorAction SilentlyContinue }
  $token = $null
}
