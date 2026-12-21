param(
  [Parameter(Mandatory=$true)][string]$Start,
  [Parameter(Mandatory=$true)][string]$End,
  [Parameter(Mandatory=$true)][string]$CollectorPath,
  [Parameter(Mandatory=$true)][string]$PythonPath,
  [Parameter(Mandatory=$true)][string]$OutputPath,
  [string]$CredentialPath = '',
  [string]$ExpectedIdentity = ''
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
    $credential = [pscredential]::new('wb',$secure)
    $token = $credential.GetNetworkCredential().Password
    $env:WB_API_TOKEN = $token
  }
  $collectorOutput = @(& $PythonPath -X utf8 $CollectorPath --start $Start --end $End --output $OutputPath --expected-identity $ExpectedIdentity 2>&1)
  if ($LASTEXITCODE -ne 0) {
    $detail = ($collectorOutput | ForEach-Object { [string]$_ }) -join "`n"
    throw ("WB finance collector exit {0}: {1}" -f $LASTEXITCODE,$detail)
  }
}
finally {
  if ($CredentialPath) { Remove-Item Env:WB_API_TOKEN -ErrorAction SilentlyContinue }
  $token = $null
}
