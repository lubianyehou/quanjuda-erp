param(
  [Parameter(Mandatory=$true)][string]$Start,
  [Parameter(Mandatory=$true)][string]$End,
  [Parameter(Mandatory=$true)][string]$CampaignIdsCsv,
  [Parameter(Mandatory=$true)][string]$CredentialPath
)

$ErrorActionPreference = 'Stop'
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
[Console]::InputEncoding = $utf8NoBom
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom
$cfg = Get-Content -Raw -LiteralPath $CredentialPath | ConvertFrom-Json
$CampaignIds = @($CampaignIdsCsv -split ',' | Where-Object { $_ })

function Reveal([string]$value) {
  $secure = ConvertTo-SecureString $value
  $credential = [pscredential]::new('ozon', $secure)
  $credential.GetNetworkCredential().Password
}

function Convert-ReportText([string]$text, [string]$campaignId, [Globalization.CultureInfo]$culture) {
  $lines = @($text -split "`r?`n" | Where-Object { $_ -ne '' })
  if ($lines.Count -lt 2) { return @() }
  $records = (($lines | Select-Object -Skip 1) -join "`n") | ConvertFrom-Csv -Delimiter ';'
  $parsedRows = @()
  foreach ($record in $records) {
    if ([string]$record.'День' -eq 'Всего') { continue }
    $spendProperty = $record.PSObject.Properties | Where-Object { $_.Name -like 'Расход*' } | Select-Object -First 1
    $spend = 0.0
    if ($spendProperty -and [string]$spendProperty.Value) {
      $spend = [double]::Parse([string]$spendProperty.Value, $culture)
    }
    $parsedRows += [pscustomobject]@{
      campaignId = $campaignId
      date = [string]$record.'День'
      sku = [string]$record.'sku'
      spend = $spend
    }
  }
  return $parsedRows
}

$clientIdProtected = if ($cfg.performance_client_id_protected) {$cfg.performance_client_id_protected} else {$cfg.client_id_protected}
$clientSecretProtected = if ($cfg.performance_client_secret_protected) {$cfg.performance_client_secret_protected} else {$cfg.client_secret_protected}
$clientId = Reveal $clientIdProtected
$clientSecret = Reveal $clientSecretProtected
try {
  $tokenBody = @{
    client_id = $clientId
    client_secret = $clientSecret
    grant_type = 'client_credentials'
  } | ConvertTo-Json -Compress
  $token = Invoke-RestMethod 'https://api-performance.ozon.ru/api/client/token' -Method Post -ContentType 'application/json' -Body $tokenBody
  $headers = @{Authorization = "Bearer $($token.access_token)"}
  $rows = @()
  $culture = [Globalization.CultureInfo]::GetCultureInfo('ru-RU')
  $reportUuids = @()
  for ($offset = 0; $offset -lt $CampaignIds.Count; $offset += 10) {
    $last = [Math]::Min($offset + 9, $CampaignIds.Count - 1)
    $batch = @($CampaignIds[$offset..$last])
    $body = @{
      campaigns = $batch
      dateFrom = $Start
      dateTo = $End
      groupBy = 'DATE'
    } | ConvertTo-Json -Compress
    $created = $null
    for ($createAttempt = 0; $createAttempt -lt 24; $createAttempt++) {
      try {
        $created = Invoke-RestMethod 'https://api-performance.ozon.ru/api/client/statistics' -Method Post -Headers $headers -ContentType 'application/json' -Body $body
        break
      }
      catch {
        $detail = [string]$_.ErrorDetails.Message
        $message = $detail
        try {
          $parsed = $detail | ConvertFrom-Json
          if ($parsed.error) { $message = [string]$parsed.error }
        }
        catch {}
        if ($message -match 'активн.*запрос|active request') {
          Start-Sleep -Seconds 5
          continue
        }
        throw
      }
    }
    if (-not $created) { throw 'Ozon Performance report queue stayed busy for 120 seconds.' }
    $uuid = [string]$created.UUID
    if (-not $uuid) { throw 'Ozon Performance did not return a report UUID.' }
    $reportUuids += $uuid

    $status = $null
    for ($attempt = 0; $attempt -lt 60; $attempt++) {
      Start-Sleep -Seconds 2
      $status = Invoke-RestMethod ("https://api-performance.ozon.ru/api/client/statistics/$uuid") -Headers $headers
      if ([string]$status.state -eq 'OK') { break }
      if ([string]$status.state -match 'ERROR|FAILED') { throw "Ozon Performance report failed: $($status.state)" }
    }
    if ([string]$status.state -ne 'OK') { throw "Ozon Performance report timeout: $($status.state)" }

    $response = Invoke-WebRequest ("https://api-performance.ozon.ru/api/client/statistics/report?UUID=$uuid") -Headers $headers
    if ($response.Content -is [string]) {
      $text = [string]$response.Content
      $campaignId = [string]$batch[0]
      if ($text -match '№\s*(\d+)') { $campaignId = [string]$Matches[1] }
      $rows += @(Convert-ReportText $text $campaignId $culture)
    }
    else {
      $memory = [IO.MemoryStream]::new([byte[]]$response.Content)
      $zip = [IO.Compression.ZipArchive]::new($memory, [IO.Compression.ZipArchiveMode]::Read)
      try {
        foreach ($entry in $zip.Entries) {
          $reader = [IO.StreamReader]::new($entry.Open(), [Text.Encoding]::UTF8, $true)
          $text = $reader.ReadToEnd()
          $reader.Dispose()
          $baseName = [IO.Path]::GetFileNameWithoutExtension($entry.Name)
          $campaignId = ($baseName -split '_')[0]
          $rows += @(Convert-ReportText $text $campaignId $culture)
        }
      }
      finally {
        $zip.Dispose()
        $memory.Dispose()
      }
    }
  }
  $summary = @($CampaignIds | ForEach-Object {
    $campaignId = [string]$_
    $matched = @($rows | Where-Object { [string]$_.campaignId -eq $campaignId })
    [pscustomobject]@{
      campaignId = $campaignId
      spend = [Math]::Round((($matched | Measure-Object spend -Sum).Sum), 2)
      rowCount = $matched.Count
    }
  })
  [pscustomobject]@{
    authenticated = $true
    reportUuid = ($reportUuids -join ',')
    reportUuids = $reportUuids
    state = 'OK'
    rows = $rows
    summary = $summary
  } | ConvertTo-Json -Depth 20
}
finally {
  $clientId = $null
  $clientSecret = $null
  $token = $null
  $headers = $null
}
