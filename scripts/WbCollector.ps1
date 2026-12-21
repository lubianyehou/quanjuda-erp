param(
  [Parameter(Mandatory=$true)][string]$Start,
  [Parameter(Mandatory=$true)][string]$End,
  [Parameter(Mandatory=$true)][string[]]$Wanted,
  [string]$ExpectedIdentity = ''
)
$ErrorActionPreference = 'Stop'
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
[Console]::InputEncoding = $utf8NoBom
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom
if (-not $env:WB_API_TOKEN) { throw 'WB_API_TOKEN is missing.' }

$script:LastRateLimitLimit = -1
$script:LastRateLimitRemaining = -1
$script:LastRateLimitReset = 0
$script:LastRateLimitRetry = 0

function Invoke-CurlJson {
  param(
    [Parameter(Mandatory=$true)][string]$Uri,
    [ValidateSet('GET','POST')][string]$Method = 'GET',
    [string]$BodyJson = '',
    [int]$MaxAttempts = 4
  )
  for ($attempt = 0; $attempt -lt $MaxAttempts; $attempt++) {
    $tmp = New-TemporaryFile
    $hdr = New-TemporaryFile
    $bodyTmp = $null
    try {
      $curlArgs = @(
        '--ssl-no-revoke','--silent','--show-error','-D',$hdr.FullName,'--output',$tmp.FullName,
        '--write-out','%{http_code}','--connect-timeout','30','--max-time','120',
        '-X',$Method,$Uri,'-H',"Authorization: $env:WB_API_TOKEN",'-H','Content-Type: application/json'
      )
      if ($BodyJson) {
        # Windows PowerShell 5.1 can strip JSON quotes when a string is passed
        # directly to a native executable. Use a UTF-8 file so curl receives
        # the exact request bytes under both Windows PowerShell and pwsh.
        $bodyTmp = New-TemporaryFile
        [System.IO.File]::WriteAllText($bodyTmp.FullName, $BodyJson, $utf8NoBom)
        $curlArgs += @('--data-binary',"@$($bodyTmp.FullName)")
      }
      $status = & curl.exe @curlArgs
      if ($LASTEXITCODE -ne 0) {
        if ($attempt -lt ($MaxAttempts - 1)) {
          Start-Sleep -Seconds (5 * ($attempt + 1))
          continue
        }
        throw "curl exit $LASTEXITCODE"
      }
      $hdrLines = @(Get-Content -LiteralPath $hdr.FullName -ErrorAction SilentlyContinue)
      $limLine = $hdrLines | Where-Object { $_ -match '^(?i)x-ratelimit-limit\s*:\s*(\d+)' } | Select-Object -First 1
      $remLine = $hdrLines | Where-Object { $_ -match '^(?i)x-ratelimit-remaining\s*:\s*(\d+)' } | Select-Object -First 1
      $rstLine = $hdrLines | Where-Object { $_ -match '^(?i)x-ratelimit-reset\s*:\s*(\d+)' } | Select-Object -First 1
      $rtyLine = $hdrLines | Where-Object { $_ -match '^(?i)(x-ratelimit-retry|retry-after)\s*:\s*(\d+)' } | Select-Object -First 1
      $script:LastRateLimitLimit = if ($limLine -and $limLine -match '(\d+)') { [int]$Matches[1] } else { -1 }
      $script:LastRateLimitRemaining = if ($remLine -and $remLine -match '(\d+)') { [int]$Matches[1] } else { -1 }
      $script:LastRateLimitReset = if ($rstLine -and $rstLine -match '(\d+)') { [int]$Matches[1] } else { 0 }
      $script:LastRateLimitRetry = if ($rtyLine -and $rtyLine -match '(\d+)') { [int]$Matches[1] } else { 0 }

      # WB JSON responses are UTF-8. Windows PowerShell 5.1 otherwise reads
      # BOM-less files with the system ANSI code page and corrupts Russian
      # seller names (for example, "Росточек" becomes Chinese mojibake).
      $raw = Get-Content -Raw -Encoding UTF8 -LiteralPath $tmp.FullName
      if ([int]$status -eq 429) {
        $retrySeconds = [Math]::Max($script:LastRateLimitRetry, $script:LastRateLimitReset)
        if ($retrySeconds -gt 90 -or $attempt -ge ($MaxAttempts - 1)) {
          $retryTag = if ($retrySeconds -gt 0) { " (retry=${retrySeconds}s)" } else { '' }
          throw ("WB HTTP {0}{1}: {2}" -f $status,$retryTag,$raw)
        }
        $waitSeconds = [Math]::Max(21, $retrySeconds + 2)
        Start-Sleep -Seconds $waitSeconds
        continue
      }
      if ([int]$status -lt 200 -or [int]$status -ge 300) {
        throw ("WB HTTP {0}: {1}" -f $status,$raw)
      }
      if (-not $raw) { return $null }
      return ($raw | ConvertFrom-Json)
    }
    finally {
      Remove-Item -LiteralPath $tmp.FullName,$hdr.FullName -ErrorAction SilentlyContinue
      if ($bodyTmp) {
        Remove-Item -LiteralPath $bodyTmp.FullName -ErrorAction SilentlyContinue
      }
    }
  }
}

function Expand-JsonArray {
  param($Value)
  if ($Value -is [System.Array]) {
    foreach ($entry in $Value) { Expand-JsonArray -Value $entry }
  }
  elseif ($null -ne $Value) {
    Write-Output $Value
  }
}

function Get-DayKey {
  param($Value)
  if ($null -eq $Value) { return '' }
  if ($Value -is [datetime]) {
    return $Value.ToString('yyyy-MM-dd',[System.Globalization.CultureInfo]::InvariantCulture)
  }
  $text = ([string]$Value).Trim()
  if ($text -match '^(\d{4}-\d{2}-\d{2})') { return $Matches[1] }
  $parsed = [datetime]::MinValue
  if ([datetime]::TryParse($text,[ref]$parsed)) {
    return $parsed.ToString('yyyy-MM-dd',[System.Globalization.CultureInfo]::InvariantCulture)
  }
  return ''
}

function Get-DoubleOrZero {
  param($Value)
  if ($null -eq $Value) { return 0.0 }
  return [double]$Value
}

$identity = ''
try {
  $seller = Invoke-CurlJson -Uri 'https://common-api.wildberries.ru/api/v1/seller-info' -MaxAttempts 1
  $identity = [string]$seller.tradeMark
  if ($ExpectedIdentity -and $identity -ne $ExpectedIdentity) { throw "WB identity mismatch: $identity" }
}
catch {
  if ($ExpectedIdentity -and ([string]$_.Exception.Message) -match 'WB HTTP 429') {
    $identity = $ExpectedIdentity
  }
  else {
    throw
  }
}

$cards = @()
$cursor = @{limit=100}
do {
  $body = @{settings=@{cursor=$cursor;filter=@{withPhoto=-1}}} | ConvertTo-Json -Depth 10
  $response = Invoke-CurlJson -Uri 'https://content-api.wildberries.ru/content/v2/get/cards/list' -Method POST -BodyJson $body
  $cards += @($response.cards)
  $cursor = @{limit=100;updatedAt=$response.cursor.updatedAt;nmID=$response.cursor.nmID}
} while ([int]$response.cursor.total -eq 100)

$matched = @()
$unmatched = @()
foreach ($sku in $Wanted) {
  $found = @($cards | Where-Object { [string]$_.vendorCode -ceq [string]$sku })
  if ($found.Count -eq 1) {
    $matched += [pscustomobject]@{sku=$sku;nmId=[int64]$found[0].nmID}
  }
  else {
    $unmatched += [pscustomobject]@{sku=$sku;matchCount=$found.Count}
  }
}

$firstDay = [datetime]::ParseExact($Start,'yyyy-MM-dd',[System.Globalization.CultureInfo]::InvariantCulture)
$lastDay = [datetime]::ParseExact($End,'yyyy-MM-dd',[System.Globalization.CultureInfo]::InvariantCulture)
$daySpan = ($lastDay - $firstDay).Days + 1

$funnel = @()
$funnelProducts = @()
$fallbackOrders = @()
$salesSource = 'sales-funnel'
$salesWarning = $null
$salesRateLimited = $false
$salesRateLimitRetry = 0
$fetchedNmIds = @{}
$rateLimitedSkus = @()
$rateLimitedNmIds = @{}
$ids = @(
  $matched | ForEach-Object {
    if ($null -ne $_.nmId -and [string]$_.nmId) {
      [int64]$_.nmId
    }
  }
)
try {
  if ($daySpan -le 2 -and $ids.Count -gt 0) {
    # Fast 1-2 day path: /sales-funnel/products returns up to 1,000 SKUs in ONE API call
    # (selectedPeriod = End; pastPeriod = Start when daySpan == 2), avoiding 20-SKU batching
    # and strict 30-minute rate limits on Base-tier WB accounts.
    $salesSource = 'sales-funnel-products'
    $offset = 0
    $pageLimit = 1000
    do {
      $reqObj = @{
        selectedPeriod = @{ start = $End; end = $End }
        limit = $pageLimit
        offset = $offset
      }
      if ($daySpan -eq 2) {
        $reqObj['pastPeriod'] = @{ start = $Start; end = $Start }
      }
      $body = $reqObj | ConvertTo-Json -Depth 10
      $resp = Invoke-CurlJson -Uri 'https://seller-analytics-api.wildberries.ru/api/analytics/v3/sales-funnel/products' -Method POST -BodyJson $body
      $pageRows = @()
      if ($resp -and $resp.data -and $resp.data.products) {
        $pageRows = @(Expand-JsonArray -Value $resp.data.products)
      }
      $funnelProducts += $pageRows
      $offset += $pageLimit
    } while ($pageRows.Count -eq $pageLimit)
    foreach ($id in $ids) { $fetchedNmIds[[int64]$id] = $true }
  }
  else {
    for ($i=0; $i -lt $ids.Count; $i+=20) {
      $last = [Math]::Min($i+19,$ids.Count-1)
      $batchIds = @(
        $ids[$i..$last] | Where-Object { $null -ne $_ } | ForEach-Object { [int64]$_ }
      )
      if (-not $batchIds.Count) { continue }
      $body = @{
        aggregationLevel='day'
        selectedPeriod=@{start=$Start;end=$End}
        nmIds=$batchIds
      } | ConvertTo-Json -Depth 10
      try {
        $maxTry = if ($i -gt 0 -and $script:LastRateLimitLimit -eq 1) { 1 } else { 4 }
        $batch = Invoke-CurlJson -Uri 'https://seller-analytics-api.wildberries.ru/api/analytics/v3/sales-funnel/products/history' -Method POST -BodyJson $body -MaxAttempts $maxTry
        # Windows PowerShell 5.1 can keep a top-level JSON array as one nested
        # Object[]. Flatten it before reading product/history rows.
        $funnel += @(Expand-JsonArray -Value $batch)
        foreach ($bid in $batchIds) { $fetchedNmIds[[int64]$bid] = $true }
      }
      catch {
        $batchErr = [string]$_.Exception.Message
        if ($fetchedNmIds.Count -gt 0 -and $batchErr -match 'WB HTTP 429') {
          $salesRateLimited = $true
          $salesRateLimitRetry = [Math]::Max($script:LastRateLimitRetry, $script:LastRateLimitReset)
          for ($remIdx = $i; $remIdx -lt $ids.Count; $remIdx++) {
            $rateLimitedNmIds[[int64]$ids[$remIdx]] = $true
          }
          foreach ($m in $matched) {
            if ($rateLimitedNmIds.ContainsKey([int64]$m.nmId)) {
              $rateLimitedSkus += [string]$m.sku
            }
          }
          $salesWarning = "WB分析接口严格限频（冷却约 ${salesRateLimitRetry} 秒），已保存前 $($fetchedNmIds.Count) 个优先SKU数据，其余 $($rateLimitedSkus.Count) 个SKU保留原数据"
          break
        }
        throw
      }
      if ($last -lt ($ids.Count - 1)) {
        if ($script:LastRateLimitLimit -eq 1 -and $script:LastRateLimitRemaining -eq 0 -and $script:LastRateLimitReset -gt 90) {
          $salesRateLimited = $true
          $salesRateLimitRetry = $script:LastRateLimitReset
          for ($remIdx = $last + 1; $remIdx -lt $ids.Count; $remIdx++) {
            $rateLimitedNmIds[[int64]$ids[$remIdx]] = $true
          }
          foreach ($m in $matched) {
            if ($rateLimitedNmIds.ContainsKey([int64]$m.nmId)) {
              $rateLimitedSkus += [string]$m.sku
            }
          }
          $salesWarning = "WB分析接口严格限频（冷却约 ${salesRateLimitRetry} 秒），已保存前 $($fetchedNmIds.Count) 个优先SKU数据，其余 $($rateLimitedSkus.Count) 个SKU保留原数据"
          break
        }
        if ($script:LastRateLimitLimit -ne 1) {
          Start-Sleep -Seconds 21
        }
      }
    }
  }
}
catch {
  $message = [string]$_.Exception.Message
  if ($message -notmatch 'invalid start day|excess limit on days') { throw }
  # sales-funnel only keeps a short history. For expired dates, fall back to the
  # full-store order feed and keep its different revenue basis explicit.
  $salesSource = 'supplier-orders'
  $salesWarning = $message
  $from = [uri]::EscapeDataString("$Start`T00:00:00")
  $fallbackResponse = Invoke-CurlJson -Uri "https://statistics-api.wildberries.ru/api/v1/supplier/orders?dateFrom=$from&flag=0"
  # Invoke-RestMethod/ConvertFrom-Json can preserve a top-level JSON array as
  # one nested Object[]. Force pipeline enumeration before filtering rows.
  $fallbackOrders = @(Expand-JsonArray -Value $fallbackResponse)
  foreach ($id in $ids) { $fetchedNmIds[[int64]$id] = $true }
}

$promotions = Invoke-CurlJson -Uri 'https://advert-api.wildberries.ru/adv/v1/promotion/count'
$advertIds = @($promotions.adverts | ForEach-Object {$_.advert_list} | ForEach-Object {$_.advertId}) | Sort-Object -Unique
$fullstats = @()
$adsError = $null
try {
  # WB fullstats accepts no more than 50 campaign IDs per request.
  for ($i=0; $i -lt $advertIds.Count; $i+=50) {
    $last = [Math]::Min($i+49,$advertIds.Count-1)
    $chunk = @($advertIds[$i..$last]) -join ','
    if (-not $chunk) { continue }
    $stats = Invoke-CurlJson -Uri "https://advert-api.wildberries.ru/adv/v3/fullstats?ids=$chunk&beginDate=$Start&endDate=$End"
    $fullstats += @(Expand-JsonArray -Value $stats)
  }
}
catch {
  # Sales are still usable. Discard partial ad results so the caller keeps the
  # previous ad spend instead of overwriting it with incomplete values or zero.
  $adsError = [string]$_.Exception.Message
  $fullstats = @()
}

$salesByKey = @{}
$fallbackInRange = 0
$fallbackSkuMatched = 0
$fallbackKept = 0
if ($salesSource -eq 'sales-funnel-products') {
  foreach ($entry in @($funnelProducts)) {
    if (-not $entry.product -or -not $entry.statistic) { continue }
    $nmId = [int64]$entry.product.nmId
    if ($entry.statistic.selected) {
      $keyEnd = "$End|$nmId"
      if (-not $salesByKey.ContainsKey($keyEnd)) {
        $salesByKey[$keyEnd] = [pscustomobject]@{units=0.0;sales=0.0}
      }
      $salesByKey[$keyEnd].units += (Get-DoubleOrZero $entry.statistic.selected.orderCount)
      $salesByKey[$keyEnd].sales += (Get-DoubleOrZero $entry.statistic.selected.orderSum)
    }
    if ($daySpan -eq 2 -and $entry.statistic.past) {
      $keyStart = "$Start|$nmId"
      if (-not $salesByKey.ContainsKey($keyStart)) {
        $salesByKey[$keyStart] = [pscustomobject]@{units=0.0;sales=0.0}
      }
      $salesByKey[$keyStart].units += (Get-DoubleOrZero $entry.statistic.past.orderCount)
      $salesByKey[$keyStart].sales += (Get-DoubleOrZero $entry.statistic.past.orderSum)
    }
  }
}
elseif ($salesSource -eq 'sales-funnel') {
  foreach ($product in @($funnel)) {
    $nmId = [int64]$product.product.nmId
    foreach ($history in @($product.history)) {
      $dayKey = Get-DayKey -Value $history.date
      if (-not $dayKey) { continue }
      $key = "$dayKey|$nmId"
      if (-not $salesByKey.ContainsKey($key)) {
        $salesByKey[$key] = [pscustomobject]@{units=0.0;sales=0.0}
      }
      $salesByKey[$key].units += (Get-DoubleOrZero $history.orderCount)
      $salesByKey[$key].sales += (Get-DoubleOrZero $history.orderSum)
    }
  }
}
else {
  $matchedSkuCodes = @{}
  foreach ($item in $matched) { $matchedSkuCodes[[string]$item.sku] = $true }
  foreach ($order in @($fallbackOrders)) {
    $dayKey = Get-DayKey -Value $order.date
    $skuCode = ([string]$order.supplierArticle).Trim()
    if (-not $dayKey -or $dayKey -lt $Start -or $dayKey -gt $End) { continue }
    $fallbackInRange++
    if (-not $matchedSkuCodes.ContainsKey($skuCode)) { continue }
    $fallbackSkuMatched++
    if ([bool]$order.isCancel) { continue }
    $fallbackKept++
    $key = "$dayKey|$skuCode"
    if (-not $salesByKey.ContainsKey($key)) {
      $salesByKey[$key] = [pscustomobject]@{units=0.0;sales=0.0}
    }
    $salesByKey[$key].units += 1.0
    $salesByKey[$key].sales += (Get-DoubleOrZero $order.priceWithDisc)
  }
}

$adsByKey = @{}
foreach ($advert in $fullstats) {
  foreach ($day in @($advert.days)) {
    $dayKey = Get-DayKey -Value $day.date
    foreach ($app in @($day.apps)) {
      foreach ($nm in @($app.nms)) {
        $key = "$dayKey|$([int64]$nm.nmId)"
        if (-not $adsByKey.ContainsKey($key)) { $adsByKey[$key] = 0.0 }
        $adsByKey[$key] += (Get-DoubleOrZero $nm.sum)
      }
    }
  }
}

$result = @()
$dailyResult = @()
foreach ($item in $matched) {
  if ($rateLimitedNmIds.ContainsKey([int64]$item.nmId)) { continue }
  $units = 0.0
  $sales = 0.0
  $spend = if ($adsError) { $null } else { 0.0 }
  for ($cursorDay = $firstDay; $cursorDay -le $lastDay; $cursorDay = $cursorDay.AddDays(1)) {
    $dayKey = $cursorDay.ToString('yyyy-MM-dd')
    $salesKey = if ($salesSource -eq 'supplier-orders') { "$dayKey|$($item.sku)" } else { "$dayKey|$([int64]$item.nmId)" }
    $adKey = "$dayKey|$([int64]$item.nmId)"
    $dayUnits = if ($salesByKey.ContainsKey($salesKey)) {[double]$salesByKey[$salesKey].units} else {0.0}
    $daySales = if ($salesByKey.ContainsKey($salesKey)) {[double]$salesByKey[$salesKey].sales} else {0.0}
    $daySpend = if ($adsError) { $null } elseif ($adsByKey.ContainsKey($adKey)) {[double]$adsByKey[$adKey]} else {0.0}
    $units += $dayUnits
    $sales += $daySales
    if ($null -ne $daySpend) { $spend += $daySpend }
    $dailyResult += [pscustomobject]@{
      date=$dayKey
      sku=$item.sku
      nmId=$item.nmId
      c=$dayUnits
      e=$daySales
      g=if ($null -eq $daySpend) {$null} else {[Math]::Round($daySpend,2)}
      source=$salesSource
    }
  }
  $result += [pscustomobject]@{
    sku=$item.sku
    nmId=$item.nmId
    c=$units
    e=$sales
    g=if ($null -eq $spend) {$null} else {[Math]::Round($spend,2)}
    source=$salesSource
  }
}

[pscustomobject]@{
  identity=$identity
  start=$Start
  end=$End
  cards=$cards.Count
  matched=$result
  daily=$dailyResult
  unmatched=$unmatched
  promotionIds=$advertIds.Count
  adsState=if ($adsError) {'failed'} else {'success'}
  adsError=$adsError
  salesSource=$salesSource
  salesWarning=$salesWarning
  salesRateLimited=$salesRateLimited
  salesRateLimitRetry=$salesRateLimitRetry
  rateLimitedSkus=@($rateLimitedSkus)
  fallbackOrderRows=$fallbackOrders.Count
  fallbackInRange=$fallbackInRange
  fallbackSkuMatched=$fallbackSkuMatched
  fallbackKept=$fallbackKept
} | ConvertTo-Json -Depth 20
