param(
  [Parameter(Mandatory=$true)][string]$Start,
  [Parameter(Mandatory=$true)][string]$End,
  [Parameter(Mandatory=$true)][string]$WantedJson,
  [Parameter(Mandatory=$true)][string]$CollectorPath,
  [string]$CredentialPath = '',
  [string]$ExpectedIdentity = ''
)
$ErrorActionPreference = 'Stop'
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
[Console]::InputEncoding = $utf8NoBom
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom
$parsedWanted = $WantedJson | ConvertFrom-Json
# Windows PowerShell 5.1 may preserve a top-level JSON array as a single
# nested Object[]. Sending that object to a [string[]] parameter collapses the
# whole catalog into one invalid SKU. Re-enumerate and coerce every SKU here.
$wanted = @($parsedWanted | ForEach-Object { [string]$_ })
$token = $null
try {
  if ($CredentialPath) {
    $entry = Get-Content -Raw -LiteralPath $CredentialPath | ConvertFrom-Json
    $secure = ConvertTo-SecureString ([string]$entry.token_protected)
    $credential = [pscredential]::new('wb',$secure)
    $token = $credential.GetNetworkCredential().Password
    $env:WB_API_TOKEN = $token
  }
  & $CollectorPath -Start $Start -End $End -Wanted $wanted -ExpectedIdentity $ExpectedIdentity
}
finally {
  if ($CredentialPath) { Remove-Item Env:WB_API_TOKEN -ErrorAction SilentlyContinue }
  $token = $null
}
