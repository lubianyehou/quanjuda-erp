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
    param([string]$Uri,[int]$MaxAttempts=4)
    for ($attempt=0; $attempt -lt $MaxAttempts; $attempt++) {
      $tmp = New-TemporaryFile
      $hdr = New-TemporaryFile
      try {
        $curlArgs = @('--ssl-no-revoke','--silent','--show-error','-D',$hdr.FullName,'--output',$tmp.FullName,'--write-out','%{http_code}','--connect-timeout','30','--max-time','120',$Uri,'-H',"Authorization: $env:WB_API_TOKEN",'-H','Content-Type: application/json')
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
      } finally { Remove-Item -LiteralPath $tmp.FullName,$hdr.FullName -ErrorAction SilentlyContinue }
    }
  }

  $identity = ''
  try {
    $seller = Invoke-CurlJson 'https://common-api.wildberries.ru/api/v1/seller-info' 1
    $identity = [string]$seller.tradeMark
    if ($ExpectedIdentity -and $identity -ne $ExpectedIdentity) { throw "WB identity mismatch: $identity" }
  } catch {
    if ($ExpectedIdentity -and ([string]$_.Exception.Message) -match 'WB HTTP 429') {
      $identity = $ExpectedIdentity
    } else {
      throw
    }
  }

  $response = Invoke-CurlJson 'https://common-api.wildberries.ru/api/v1/tariffs/commission'
  [pscustomobject]@{
    identity=$identity
    source_date=(Get-Date).ToString('yyyy-MM-dd')
    items=@($response.report | ForEach-Object { [pscustomobject]@{
      subject_id=[int]$_.subjectID
      parent_id=[int]$_.parentID
      parent_name=[string]$_.parentName
      subject_name=[string]$_.subjectName
      pickup_percent=[double]$_.kgvpPickup
      seller_delivery_percent=[double]$_.kgvpSupplier
      express_percent=[double]$_.kgvpSupplierExpress
      fbs_percent=[double]$_.kgvpMarketplace
      fbw_percent=[double]$_.paidStorageKgvp
      booking_percent=[double]$_.kgvpBooking
    }})
  } | ConvertTo-Json -Depth 8
} finally {
  if ($CredentialPath) { Remove-Item Env:WB_API_TOKEN -ErrorAction SilentlyContinue }
  $token = $null
}
