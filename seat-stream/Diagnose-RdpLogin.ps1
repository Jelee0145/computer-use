param(
  [switch]$AsJson,
  [string]$Channel = 'main',
  [string]$StatusFile = ''
)

$ErrorActionPreference = 'Continue'

function Read-Value {
  param([string]$Path, [string]$Name)
  try {
    $property = Get-ItemProperty -LiteralPath $Path -Name $Name -ErrorAction Stop
    return ,$property.$Name
  }
  catch {
    return $null
  }
}

function ConvertTo-Hex {
  param([byte[]]$Bytes)
  if ($null -eq $Bytes) { return '' }
  return (($Bytes | ForEach-Object { $_.ToString('X2') }) -join '')
}

$accountName = [Security.Principal.WindowsIdentity]::GetCurrent().Name.Split('\')[-1]
$account = Get-CimInstance Win32_UserAccount -Filter "Name='$accountName'" |
  Where-Object { $_.LocalAccount } |
  Select-Object -First 1

$logonUi = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Authentication\LogonUI'
$providerGuid = [string](Read-Value $logonUi 'LastLoggedOnProvider')
$providerName = switch ($providerGuid.ToUpperInvariant()) {
  '{D6886603-9D2F-4EB2-B667-1971041FA96B}' { 'windows-hello/ngc' }
  '{F8A0B131-5F68-486C-8040-7E8FC3C85BB6}' { 'microsoft-account-password' }
  '{60B78E88-EAD8-445C-9CFD-0B87F74EA6CD}' { 'local-account-password' }
  default { if ([string]::IsNullOrWhiteSpace($providerGuid)) { 'unknown' } else { $providerGuid } }
}

$passwordless = Read-Value 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\PasswordLess\Device' 'DevicePasswordLessBuildVersion'
$rdpKey = 'HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server\WinStations\RDP-Tcp'
$boundBytes = Read-Value $rdpKey 'SSLCertificateSHA1Hash'
$securityLayer = Read-Value $rdpKey 'SecurityLayer'
$minEncryption = Read-Value $rdpKey 'MinEncryptionLevel'
$userAuthentication = Read-Value $rdpKey 'UserAuthentication'

$boundThumbprint = if ($boundBytes -is [byte[]] -and $boundBytes.Length -eq 20) {
  ($boundBytes | ForEach-Object { $_.ToString('X2') }) -join ''
} else { '' }

$certificate = $null
$certificateStore = ''
if (-not [string]::IsNullOrWhiteSpace($boundThumbprint)) {
  $certificate = Get-Item -LiteralPath "Cert:\LocalMachine\Remote Desktop\$boundThumbprint" -ErrorAction SilentlyContinue
  if ($null -ne $certificate) {
    $certificateStore = 'Remote Desktop'
  }
  else {
    $certificate = Get-Item -LiteralPath "Cert:\LocalMachine\My\$boundThumbprint" -ErrorAction SilentlyContinue
    if ($null -ne $certificate) { $certificateStore = 'My' }
  }
}
else {
  $certificate = Get-ChildItem 'Cert:\LocalMachine\Remote Desktop' -ErrorAction SilentlyContinue |
    Sort-Object NotAfter -Descending |
    Select-Object -First 1
  if ($null -ne $certificate) { $certificateStore = 'Remote Desktop' }
}

$expectedHash = ''
if ($null -ne $certificate) {
  $sha256 = [Security.Cryptography.SHA256]::Create()
  try {
    $digest = $sha256.ComputeHash($certificate.RawData)
    $expectedHash = ConvertTo-Hex $digest
  }
  finally {
    $sha256.Dispose()
  }
}

$clientKey = 'HKCU:\Software\Microsoft\Terminal Server Client\Servers\localhost'
$storedHash = Read-Value $clientKey 'CertHash'
$storedHashHex = if ($storedHash -is [byte[]]) { ConvertTo-Hex $storedHash } else { '' }
$certificateHashMatches = (-not [string]::IsNullOrWhiteSpace($expectedHash)) -and
  ($expectedHash -eq $storedHashHex)

$safeChannel = if ([string]::IsNullOrEmpty($Channel)) { 'main' } elseif ($Channel -match '^[A-Za-z0-9_.-]+$') { $Channel } else {
  $sha = [Security.Cryptography.SHA256]::Create()
  try { $digest = (($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($Channel)) | ForEach-Object { $_.ToString('x2') }) -join '').Substring(0, 16) } finally { $sha.Dispose() }
  $readable = $Channel -replace '[^A-Za-z0-9_.-]', '_'
  if ([string]::IsNullOrEmpty($readable)) { $readable = 'channel' }
  $readable + '--' + $digest
}
if ([string]::IsNullOrWhiteSpace($StatusFile)) {
  $suffix = if ($safeChannel -ieq 'main') { '' } else { '-' + $safeChannel }
  $StatusFile = Join-Path $env:LOCALAPPDATA ("Anode\cu-seat-status$suffix.json")
}

$status = $null
if (Test-Path -LiteralPath $StatusFile -PathType Leaf) {
  try {
    $status = Get-Content -LiteralPath $StatusFile -Raw | ConvertFrom-Json
  }
  catch {
    $status = $null
  }
}

$daemonChannel = if ($null -ne $status -and $null -ne $status.daemon -and
    -not [string]::IsNullOrWhiteSpace([string]$status.daemon.channel)) {
  [string]$status.daemon.channel
}
else {
  'main'
}
$safeGuardChannel = if ([string]::IsNullOrWhiteSpace($daemonChannel)) { 'main' } elseif ($daemonChannel -match '^[A-Za-z0-9_.-]+$') { $daemonChannel } else {
  $sha = [Security.Cryptography.SHA256]::Create()
  try { $digest = (($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($daemonChannel)) | ForEach-Object { $_.ToString('x2') }) -join '').Substring(0, 16) } finally { $sha.Dispose() }
  $readable = $daemonChannel -replace '[^A-Za-z0-9_.-]', '_'
  if ([string]::IsNullOrEmpty($readable)) { $readable = 'channel' }
  $readable + '--' + $digest
}
$guardChannelSuffix = if ($safeGuardChannel -ieq 'main') { '' } else { '-' + $safeGuardChannel }
$stateDirectory = [IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($StatusFile))
$startupGuardSummaryFile = Join-Path $stateDirectory ("clean-anode-last$guardChannelSuffix.json")
$startupGuardSummary = $null
if (Test-Path -LiteralPath $startupGuardSummaryFile -PathType Leaf) {
  try {
    $startupGuardSummary = Get-Content -LiteralPath $startupGuardSummaryFile -Raw | ConvertFrom-Json
  }
  catch {
    $startupGuardSummary = $null
  }
}
$startupGuardRecoveryPending = ($null -ne $startupGuardSummary) -and
  [bool]$startupGuardSummary.recoveryPending
$startupGuardReadinessMissing = ($null -ne $startupGuardSummary) -and
  [bool]$startupGuardSummary.ready -and -not [bool]$startupGuardSummary.dryRun -and
  (
    -not [bool]$startupGuardSummary.guardEvidence.protectionStarted -or
    ([int]$startupGuardSummary.guardEvidence.protectedCount -lt 1)
  )

$events = @()
$provider = 'Microsoft-Windows-TerminalServices-ClientActiveXCore'
try {
  $events = @(Get-WinEvent -FilterHashtable @{
      ProviderName = $provider
      StartTime = (Get-Date).AddMinutes(-30)
    } -ErrorAction Stop |
    Select-Object -First 8 |
    ForEach-Object {
      [ordered]@{
        time = $_.TimeCreated.ToString('o')
        id = [int]$_.Id
        message = (($_.Message -replace '\s+', ' ').Trim())
      }
    })
}
catch {
  $events = @()
}

$state = if ($null -ne $status) { [string]$status.state } else { 'missing' }
$anode = if ($null -ne $status) { $status.anode } else { $null }
$anodeState = if ($null -ne $anode) { [string]$anode.state } else { '' }
$sessionId = if ($null -ne $status) { $status.sessionId } else { $null }
$loginComplete = if ($null -ne $status) { [bool]$status.loginComplete } else { $false }
$credential = if ($null -ne $status -and $null -ne $status.credential) {
  $status.credential
}
elseif ($null -ne $anode) {
  $anode
}
else {
  $null
}
$credentialState = if ($null -ne $credential) { [string]$credential.state } else { '' }
$credentialRejected = if ($null -ne $credential) { [bool]$credential.rejected } else { $false }
$credentialError = if ($null -ne $credential) { [string]$credential.lastError } else { '' }
$topError = if ($null -ne $status) { $status.lastError } else { $null }
$lastErrorCode = if ($null -ne $topError) { [string]$topError.code } else { '' }
$lastErrorMessage = if ($null -ne $topError) { [string]$topError.message } else { '' }
$errorText = ((@($credentialError, $lastErrorCode, $lastErrorMessage) -join ' ') -replace '\s+', ' ').Trim()
$accountLockedByError = $errorText -match '(?i)(\b3335\b|account.{0,24}(lock|block))'
$accountLocked = if ($null -ne $account) {
  ([bool]$account.Lockout -or $accountLockedByError)
}
else {
  $accountLockedByError
}
$seatStreamAlive = ($null -ne $status -and $null -ne $status.seatStream) -and
  [bool]$status.seatStream.alive
$seatFloatViewAlive = ($null -ne $status -and $null -ne $status.seatFloatView) -and
  [bool]$status.seatFloatView.alive
$coreReady = ($anodeState -eq 'ready') -and ($null -ne $sessionId) -and $loginComplete
$componentWarning = $coreReady -and ($state -ne 'READY')

$needsPasswordLogon = ($providerName -eq 'windows-hello/ngc') -and
  ($credentialRejected -or $errorText -match '(?i)(\b2055\b|credssp|ts ssl|authentication)' -or
    (-not $coreReady -and $state -notin @('READY', 'STARTING')))
$passwordSignInDisabled = ($null -ne $passwordless -and [int]$passwordless -ne 0)

$recommendation = if ($startupGuardRecoveryPending) {
  'restore-suspended-logon-tasks'
}
elseif ($coreReady -and $startupGuardReadinessMissing) {
  'session-ready-inspect-startup-guard'
}
elseif ($componentWarning) {
  'session-ready-repair-component-supervision'
}
elseif ($coreReady) {
  'ready'
}
elseif ($accountLocked) {
  if ($needsPasswordLogon) { 'wait-for-unlock-then-sign-in-with-account-password' }
  else { 'wait-for-unlock-no-more-retries' }
}
elseif ($passwordSignInDisabled) {
  'enable-account-password-sign-in'
}
elseif ($needsPasswordLogon) {
  'sign-out-and-sign-in-once-with-account-password'
}
elseif (-not [string]::IsNullOrWhiteSpace($expectedHash) -and -not $certificateHashMatches) {
  'restore-default-rdp-certificate-and-rerun'
}
else {
  'run-ensure-once-and-inspect-client-events'
}

$result = [ordered]@{
  generatedAt = (Get-Date).ToString('o')
  account = $accountName
  accountLocked = $accountLocked
  logonProviderName = $providerName
  logonProviderGuid = $providerGuid
  passwordSignInAllowed = -not $passwordSignInDisabled
  passwordlessBuildVersion = $passwordless
  rdpListener = [ordered]@{
    certificateStore = $certificateStore
    certificateSubject = if ($null -ne $certificate) { $certificate.Subject } else { '' }
    certificateSha256 = $expectedHash
    certHashMatches = $certificateHashMatches
    securityLayer = $securityLayer
    minEncryptionLevel = $minEncryption
    userAuthentication = $userAuthentication
  }
  daemon = [ordered]@{
    statusFileExists = $null -ne $status
    overallState = $state
    state = $state
    anodeState = $anodeState
    coreSessionReady = $coreReady
    stateConsistent = (-not $componentWarning)
    sessionId = $sessionId
    loginComplete = $loginComplete
    credentialState = $credentialState
    credentialRejected = $credentialRejected
    lastErrorCode = $lastErrorCode
    lastErrorMessage = $lastErrorMessage
    credentialError = $credentialError
  }
  componentHealth = [ordered]@{
    seatStreamAlive = $seatStreamAlive
    seatFloatViewAlive = $seatFloatViewAlive
    viewerVisible = if ($null -ne $anode) { $anode.viewerVisible } else { $null }
    componentWarning = $componentWarning
  }
  startupGuard = [ordered]@{
    summaryFile = $startupGuardSummaryFile
    summaryExists = $null -ne $startupGuardSummary
    runId = if ($null -ne $startupGuardSummary) { $startupGuardSummary.runId } else { $null }
    phase = if ($null -ne $startupGuardSummary) { $startupGuardSummary.phase } else { $null }
    ready = if ($null -ne $startupGuardSummary) { [bool]$startupGuardSummary.ready } else { $false }
    recoveryPending = $startupGuardRecoveryPending
    restoreWarning = if ($null -ne $startupGuardSummary) { $startupGuardSummary.restoreWarning } else { $null }
    suspendableCount = if ($null -ne $startupGuardSummary) {
      [int]$startupGuardSummary.discovered.suspendableCount
    }
    else {
      0
    }
    suspendedCount = if ($null -ne $startupGuardSummary) { @($startupGuardSummary.suspended).Count } else { 0 }
    skippedCount = if ($null -ne $startupGuardSummary) {
      [int]$startupGuardSummary.discovered.skippedCount
    }
    else {
      0
    }
    guardStarted = if ($null -ne $startupGuardSummary) { [bool]$startupGuardSummary.guardEvidence.started } else { $false }
    detectedSession = if ($null -ne $startupGuardSummary) { $startupGuardSummary.guardEvidence.detectedSession } else { $null }
    protectionStarted = if ($null -ne $startupGuardSummary) {
      [bool]$startupGuardSummary.guardEvidence.protectionStarted
    }
    else {
      $false
    }
    protectedSession = if ($null -ne $startupGuardSummary) {
      $startupGuardSummary.guardEvidence.protectedSession
    }
    else {
      $null
    }
    explorerSeen = if ($null -ne $startupGuardSummary) { [bool]$startupGuardSummary.guardEvidence.explorerSeen } else { $false }
    protectedCount = if ($null -ne $startupGuardSummary) {
      $startupGuardSummary.guardEvidence.protectedCount
    }
    else {
      $null
    }
    warnings = if ($null -ne $startupGuardSummary) { @($startupGuardSummary.warnings) } else { @() }
    suspendedTasks = if ($null -ne $startupGuardSummary) {
      @($startupGuardSummary.suspended | ForEach-Object {
          [ordered]@{
            taskPath = [string]$_.TaskPath
            taskName = [string]$_.TaskName
            delay = [string]$_.Delay
            runLevel = [string]$_.RunLevel
          }
        })
    }
    else {
      @()
    }
    skippedTasks = if ($null -ne $startupGuardSummary) {
      @($startupGuardSummary.skipped | ForEach-Object {
          [ordered]@{
            taskPath = [string]$_.taskPath
            taskName = [string]$_.taskName
            delay = [string]$_.delay
            runLevel = [string]$_.runLevel
            reason = [string]$_.reason
          }
        })
    }
    else {
      @()
    }
  }
  recentClientEvents = $events
  recommendedAction = $recommendation
}

if ($AsJson) {
  $result | ConvertTo-Json -Depth 8
  exit 0
}

Write-Output "ACCOUNT=$accountName"
Write-Output "ACCOUNT_LOCKED=$accountLocked"
Write-Output "LOGON_PROVIDER=$providerName"
Write-Output "LOGON_PROVIDER_GUID=$providerGuid"
Write-Output "PASSWORD_SIGN_IN_ALLOWED=$(-not $passwordSignInDisabled)"
Write-Output "RDP_CERT_STORE=$certificateStore"
Write-Output "CERT_HASH_MATCH=$certificateHashMatches"
Write-Output "DAEMON_STATE=$state"
Write-Output "ANODE_STATE=$anodeState"
Write-Output "CORE_SESSION_READY=$coreReady"
Write-Output "STATE_CONSISTENT=$(-not $componentWarning)"
Write-Output "SEAT_STREAM_ALIVE=$seatStreamAlive"
Write-Output "SEAT_FLOAT_VIEW_ALIVE=$seatFloatViewAlive"
Write-Output "STARTUP_GUARD_PHASE=$(if ($null -ne $startupGuardSummary) { $startupGuardSummary.phase } else { 'missing' })"
Write-Output "STARTUP_GUARD_PROTECTION_STARTED=$(if ($null -ne $startupGuardSummary) { [bool]$startupGuardSummary.guardEvidence.protectionStarted } else { $false })"
Write-Output "STARTUP_GUARD_PROTECTED_SESSION=$(if ($null -ne $startupGuardSummary) { $startupGuardSummary.guardEvidence.protectedSession } else { '' })"
Write-Output "STARTUP_GUARD_PROTECTED_COUNT=$(if ($null -ne $startupGuardSummary) { $startupGuardSummary.guardEvidence.protectedCount } else { '' })"
Write-Output "STARTUP_GUARD_RECOVERY_PENDING=$startupGuardRecoveryPending"
Write-Output "CREDENTIAL_STATE=$credentialState"
Write-Output "RECOMMENDED_ACTION=$recommendation"
