param(
  [Parameter(Mandatory=$true)][ValidateSet('Fetch','ReplyReview','ReplyQuestion')][string]$Action,
  [string]$CredentialPath = '',
  [string]$ItemId = '',
  [int]$Take = 100
)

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
    $token = ([pscredential]::new('wb', $secure)).GetNetworkCredential().Password
    $env:WB_API_TOKEN = $token
  }
  if (-not $env:WB_API_TOKEN) {
    throw 'WB_API_TOKEN is missing.'
  }

  function Invoke-WbFeedbackCurl {
    param(
      [string]$Uri,
      [string]$Method = 'GET',
      [string]$BodyJson = '',
      [int]$MaxAttempts = 4
    )
    for ($attempt = 0; $attempt -lt $MaxAttempts; $attempt++) {
      $tmp = New-TemporaryFile
      $hdr = New-TemporaryFile
      $bodyTmp = $null
      try {
        $curlArgs = @(
          '--ssl-no-revoke','--silent','--show-error',
          '-D',$hdr.FullName,'--output',$tmp.FullName,'--write-out','%{http_code}',
          '--connect-timeout','25','--max-time','90',
          '-X',$Method,$Uri,
          '-H',"Authorization: $env:WB_API_TOKEN",
          '-H','Content-Type: application/json'
        )
        if ($BodyJson) {
          $bodyTmp = New-TemporaryFile
          [System.IO.File]::WriteAllText($bodyTmp.FullName, $BodyJson, $utf8NoBom)
          $curlArgs += @('--data-binary', "@$($bodyTmp.FullName)")
        }
        $statusText = & curl.exe @curlArgs
        $curlExit = $LASTEXITCODE
        $raw = Get-Content -Raw -Encoding UTF8 -LiteralPath $tmp.FullName -ErrorAction SilentlyContinue
        $status = 0
        [void][int]::TryParse(([string]$statusText).Trim(), [ref]$status)
        if ($curlExit -eq 0 -and $status -ge 200 -and $status -lt 300) {
          $hdrLines = Get-Content -LiteralPath $hdr.FullName -ErrorAction SilentlyContinue
          $remLine = $hdrLines | Where-Object { $_ -match '^(?i)x-ratelimit-remaining\s*:\s*(\d+)' } | Select-Object -First 1
          $rstLine = $hdrLines | Where-Object { $_ -match '^(?i)x-ratelimit-reset\s*:\s*(\d+)' } | Select-Object -First 1
          $script:LastRateLimitRemaining = if ($remLine -and $remLine -match '(\d+)') { [int]$Matches[1] } else { -1 }
          $script:LastRateLimitReset = if ($rstLine -and $rstLine -match '(\d+)') { [int]$Matches[1] } else { 0 }
          if (-not $raw) { return $null }
          return ($raw | ConvertFrom-Json)
        }
        if ($status -eq 401 -or $status -eq 403 -or $attempt -eq ($MaxAttempts - 1)) {
          throw "WB Feedbacks HTTP $status`: $raw"
        }
        $waitSeconds = 3 * ($attempt + 1)
        if ($status -eq 429) {
          $retryLine = Get-Content -LiteralPath $hdr.FullName -ErrorAction SilentlyContinue |
            Where-Object { $_ -match '^(?i)(x-ratelimit-retry|retry-after)\s*:\s*(\d+)' } |
            Select-Object -First 1
          if ($retryLine -and $retryLine -match '(\d+)') {
            $retryVal = [int]$Matches[1]
            if ($retryVal -gt 130) {
              throw "WB Feedbacks HTTP $status`: $raw"
            }
            $waitSeconds = [Math]::Max($waitSeconds, $retryVal + 2)
          }
          else {
            $waitSeconds = [Math]::Max($waitSeconds, 15 * ($attempt + 1))
          }
        }
        Start-Sleep -Seconds $waitSeconds
      }
      finally {
        Remove-Item -LiteralPath $tmp.FullName, $hdr.FullName -ErrorAction SilentlyContinue
        if ($bodyTmp) { Remove-Item -LiteralPath $bodyTmp.FullName -ErrorAction SilentlyContinue }
      }
    }
  }

  if ($Action -eq 'Fetch') {
    $limit = [Math]::Max(1, [Math]::Min($Take, 500))
    $reviews = @()
    $questions = @()
    $unansweredReviews = 0
    $unansweredQuestions = 0
    $warnings = @()

    $script:LastRateLimitRemaining = -1
    $script:LastRateLimitReset = 0
    try {
      $reviewsResp = Invoke-WbFeedbackCurl -Uri ("https://feedbacks-api.wildberries.ru/api/v1/feedbacks?isAnswered=false&take=$limit&skip=0&order=dateDesc")
      if ($reviewsResp -and $reviewsResp.data) {
        if ($reviewsResp.data.feedbacks) { $reviews = @($reviewsResp.data.feedbacks) }
        $unansweredReviews = [int]$reviewsResp.data.countUnanswered
      }
    }
    catch {
      $warnings += ("WB评价抓取受限：" + ([string]$_.Exception.Message))
    }

    if ($script:LastRateLimitRemaining -eq 0 -and $script:LastRateLimitReset -gt 60) {
      $warnings += ("该店铺 WB 评价接口限频较严（冷却约 {0} 秒/次），本轮已优先拉取评价，跳过提问抓取避免触发 429" -f $script:LastRateLimitReset)
    }
    else {
      Start-Sleep -Seconds 3
      try {
        $questionsResp = Invoke-WbFeedbackCurl -Uri ("https://feedbacks-api.wildberries.ru/api/v1/questions?isAnswered=false&take=$limit&skip=0&order=dateDesc")
        if ($questionsResp -and $questionsResp.data) {
          if ($questionsResp.data.questions) { $questions = @($questionsResp.data.questions) }
          $unansweredQuestions = [int]$questionsResp.data.countUnanswered
        }
      }
      catch {
        $warnings += ("WB提问抓取受限：" + ([string]$_.Exception.Message))
      }
    }

    if ($warnings.Count -eq 2) {
      throw ($warnings -join '；')
    }

    [pscustomobject]@{
      reviews = $reviews
      questions = $questions
      unanswered_reviews = $unansweredReviews
      unanswered_questions = $unansweredQuestions
      warnings = $warnings
    } | ConvertTo-Json -Depth 16
  }
  elseif ($Action -eq 'ReplyReview') {
    $replyText = ([Console]::In.ReadToEnd()).Trim()
    if (-not $ItemId -or -not $replyText) { throw 'ItemId and reply text are required.' }
    $body = @{ id = $ItemId; text = $replyText } | ConvertTo-Json -Depth 4 -Compress
    $null = Invoke-WbFeedbackCurl -Uri 'https://feedbacks-api.wildberries.ru/api/v1/feedbacks/answer' -Method 'POST' -BodyJson $body -MaxAttempts 3
    [pscustomobject]@{ ok = $true; id = $ItemId } | ConvertTo-Json -Compress
  }
  elseif ($Action -eq 'ReplyQuestion') {
    $replyText = ([Console]::In.ReadToEnd()).Trim()
    if (-not $ItemId -or -not $replyText) { throw 'ItemId and reply text are required.' }
    $body = @{ id = $ItemId; answer = @{ text = $replyText }; state = 'wbRu' } | ConvertTo-Json -Depth 4 -Compress
    $null = Invoke-WbFeedbackCurl -Uri 'https://feedbacks-api.wildberries.ru/api/v1/questions' -Method 'PATCH' -BodyJson $body -MaxAttempts 3
    [pscustomobject]@{ ok = $true; id = $ItemId } | ConvertTo-Json -Compress
  }
}
finally {
  if ($CredentialPath) { Remove-Item Env:WB_API_TOKEN -ErrorAction SilentlyContinue }
  $token = $null
}
