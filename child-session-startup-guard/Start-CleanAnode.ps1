param(
  [string]$AnodeExe = (Join-Path $PSScriptRoot '..\work\anode-portable\app\anode.exe'),
  [string]$StateDir = "$env:LOCALAPPDATA\Anode",
  [string]$Channel = 'main',
  [switch]$Hidden,
  [switch]$SignIn,
  [switch]$UseSavedCredential,
  [switch]$IncludeElevated,
  [switch]$DryRun,
  [switch]$RestoreOnly,
  [int]$ReadyWaitSeconds = 180,
  [int]$PostReadyBufferSeconds = 8,
  [string]$CancelFile = '',
  [string]$RecoveryFile = '',
  [string]$GuardLog = ''
)

$ErrorActionPreference = 'Stop'
if ($SignIn -and $UseSavedCredential) {
  throw '-SignIn and -UseSavedCredential are mutually exclusive.'
}
$guardExe = Join-Path $PSScriptRoot 'ChildSessionStartupGuard.exe'
if (-not $RestoreOnly -and -not $DryRun) {
  if (-not (Test-Path -LiteralPath $guardExe)) { throw "Missing $guardExe" }
  if (-not (Test-Path -LiteralPath $AnodeExe)) { throw "Missing $AnodeExe" }
}

if (-not (Test-Path -LiteralPath $StateDir)) {
  New-Item -ItemType Directory -Path $StateDir -Force | Out-Null
}

function Get-SafeChannelToken {
  param([string]$Value)
  if ([string]::IsNullOrEmpty($Value)) { return 'main' }
  if ($Value -match '^[A-Za-z0-9_.-]+$') { return $Value }
  $sha = [Security.Cryptography.SHA256]::Create()
  try {
    $digest = (($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($Value)) | ForEach-Object { $_.ToString('x2') }) -join '').Substring(0, 16)
  } finally { $sha.Dispose() }
  $safe = $Value -replace '[^A-Za-z0-9_.-]', '_'
  if ([string]::IsNullOrWhiteSpace($safe)) { $safe = 'channel' }
  return ($safe + '--' + $digest)
}

$channelValue = if ([string]::IsNullOrEmpty($Channel)) { 'main' } else { $Channel }
$safeChannel = Get-SafeChannelToken -Value $channelValue
$channelSuffix = if ($safeChannel -ieq 'main') { '' } else { '-' + $safeChannel }
if (-not $RecoveryFile) {
  $RecoveryFile = Join-Path $StateDir ("suspended-logon-tasks$channelSuffix.json")
}
if (-not $GuardLog) {
  $GuardLog = Join-Path $StateDir ("startup-guard$channelSuffix.log")
}
$stopFile = Join-Path $StateDir ("startup-guard$channelSuffix.stop")
$auditLog = Join-Path $StateDir ("clean-anode-audit$channelSuffix.log")
$lastSummaryFile = Join-Path $StateDir ("clean-anode-last$channelSuffix.json")
$anodeOut = Join-Path $StateDir ("clean-anode-stdout$channelSuffix.log")
$anodeErr = Join-Path $StateDir ("clean-anode-stderr$channelSuffix.log")
$runId = 'clean_' + (Get-Date).ToString('yyyyMMddHHmmssfff') + '_' + [guid]::NewGuid().ToString('N').Substring(0, 8)
$audit = [ordered]@{
  schemaVersion = 1
  runId = $runId
  channel = $channelValue
  safeChannel = $safeChannel
  startedAt = (Get-Date).ToString('o')
  finishedAt = $null
  dryRun = [bool]$DryRun
  restoreOnly = [bool]$RestoreOnly
  phase = 'initializing'
  ready = $false
  cancelled = $false
  error = $null
  restoreWarning = $null
  recoveryPending = (Test-Path -LiteralPath $RecoveryFile)
  status = $null
  anodePid = $null
  guardPid = $null
  guardLog = $GuardLog
  guardLogOffset = 0
  recoveryFile = $RecoveryFile
  stopFile = $stopFile
  auditLog = $auditLog
  lastSummaryFile = $lastSummaryFile
  discovered = [ordered]@{
    suspendableCount = 0
    skippedCount = 0
    isAdmin = $false
  }
  suspendable = @()
  suspended = @()
  skipped = @()
  restore = [ordered]@{
    startup = $null
    final = $null
  }
  guardEvidence = [ordered]@{
    started = $false
    available = $false
    logPath = $GuardLog
    logOffset = 0
    detectedSession = $null
    protectionStarted = $false
    protectedSession = $null
    explorerSeen = $false
    explorerSession = $null
    protectedCount = $null
    events = @()
  }
  warnings = @()
}

function Add-AuditWarning {
  param([string]$Message)
  if ([string]::IsNullOrWhiteSpace($Message)) { return }
  $audit.warnings = @($audit.warnings) + @($Message)
  [Console]::Error.WriteLine("GUARD_AUDIT_WARNING " + $Message)
}

function Write-JsonAtomic {
  param(
    [string]$Path,
    [object]$Value,
    [int]$Depth = 10
  )
  $fullPath = [IO.Path]::GetFullPath($Path)
  $directory = [IO.Path]::GetDirectoryName($fullPath)
  if ($directory -and -not [IO.Directory]::Exists($directory)) {
    [void][IO.Directory]::CreateDirectory($directory)
  }
  $tempPath = Join-Path $directory (
    '.' + [IO.Path]::GetFileName($fullPath) + '.tmp-' + $PID + '-' + [guid]::NewGuid().ToString('N')
  )
  $json = ConvertTo-Json -InputObject $Value -Depth $Depth
  $encoding = New-Object Text.UTF8Encoding($false)
  $bytes = $encoding.GetBytes($json)
  $stream = $null
  try {
    $stream = New-Object IO.FileStream(
      $tempPath,
      [IO.FileMode]::CreateNew,
      [IO.FileAccess]::Write,
      [IO.FileShare]::None
    )
    $stream.Write($bytes, 0, $bytes.Length)
    $stream.Flush($true)
  }
  finally {
    if ($stream) { $stream.Dispose() }
  }
  try {
    for ($attempt = 0; $attempt -lt 10; $attempt++) {
      try {
        if (Test-Path -LiteralPath $fullPath) {
          [IO.File]::Replace($tempPath, $fullPath, [NullString]::Value)
        }
        else {
          [IO.File]::Move($tempPath, $fullPath)
        }
        return
      }
      catch {
        if ($attempt -eq 9) { throw }
        Start-Sleep -Milliseconds 25
      }
    }
  }
  finally {
    if (Test-Path -LiteralPath $tempPath) {
      Remove-Item -LiteralPath $tempPath -Force -ErrorAction SilentlyContinue
    }
  }
}

function Write-AuditEvent {
  param(
    [string]$EventName,
    [object]$Data = @{},
    [string]$Phase = ''
  )
  if ($Phase) { $audit.phase = $Phase }
  $record = [ordered]@{
    timestamp = (Get-Date).ToString('o')
    runId = $runId
    channel = $channelValue
    event = $EventName
    phase = $audit.phase
    data = $Data
  }
  try {
    $directory = [IO.Path]::GetDirectoryName($auditLog)
    if ($directory -and -not [IO.Directory]::Exists($directory)) {
      [void][IO.Directory]::CreateDirectory($directory)
    }
    $line = ($record | ConvertTo-Json -Compress -Depth 8) + [Environment]::NewLine
    [IO.File]::AppendAllText(
      $auditLog,
      $line,
      (New-Object Text.UTF8Encoding($false))
    )
  }
  catch {
    [Console]::Error.WriteLine("AUDIT_WRITE_FAILED " + $_.Exception.Message)
  }
}

function Write-LastSummary {
  $audit.finishedAt = (Get-Date).ToString('o')
  try {
    Write-JsonAtomic -Path $lastSummaryFile -Value $audit -Depth 12
    return $true
  }
  catch {
    [Console]::Error.WriteLine(
      "LAST_SUMMARY_WRITE_FAILED " + $lastSummaryFile + " err=" + $_.Exception.Message
    )
    return $false
  }
}

function Write-RecoveryRecord {
  param([array]$Items, [string]$Path)
  Write-JsonAtomic -Path $Path -Value @($Items) -Depth 8
}

function Restore-FromRecoveryFile {
  param(
    [string]$Path,
    [int]$Attempt = 1
  )
  $result = [ordered]@{
    exists = $false
    attempted = $false
    ok = $true
    restored = @()
    failed = @()
    remaining = @()
    cleanupError = $null
  }
  if (-not (Test-Path -LiteralPath $Path)) {
    [Console]::WriteLine('RECOVERY_NONE')
    return $result
  }
  $result.exists = $true
  $result.attempted = $true
  try {
    $raw = [IO.File]::ReadAllText($Path, [Text.Encoding]::UTF8)
    $items = @()
    if ($raw.Trim()) {
      $parsed = $raw | ConvertFrom-Json -ErrorAction Stop
      if ($parsed -is [System.Array]) { $items = $parsed } else { $items = @($parsed) }
    }
  }
  catch {
    $errorText = $_.Exception.Message
    $failure = [ordered]@{
      TaskPath = ''
      TaskName = ''
      Error = "recovery file parse failed: $errorText"
      Attempt = $Attempt
    }
    $result.ok = $false
    $result.failed = @($failure)
    $result.remaining = @($failure)
    [Console]::Error.WriteLine(
      "FAILED_RESTORE_RECORD " + $Path + " err=recovery file parse failed: " + $errorText
    )
    return $result
  }
  $restored = @()
  $failed = @()
  $remaining = @()
  foreach ($it in $items) {
    $tp = [string]$it.TaskPath
    $tn = [string]$it.TaskName
    if ([string]::IsNullOrWhiteSpace($tn)) {
      $remainingEntry = [ordered]@{}
      foreach ($prop in $it.PSObject.Properties) {
        $remainingEntry[$prop.Name] = $prop.Value
      }
      $remainingEntry['LastRestoreError'] = 'invalid recovery entry: missing TaskName'
      $remainingEntry['RestoreAttempts'] = ([int]$it.RestoreAttempts) + 1
      $failure = [ordered]@{
        TaskPath = $tp
        TaskName = $tn
        Error = 'invalid recovery entry: missing TaskName'
        Attempt = $Attempt
      }
      $failed = @($failed) + @($failure)
      $remaining = @($remaining) + @($remainingEntry)
      [Console]::Error.WriteLine("FAILED_RESTORE " + $tp + $tn + " err=missing TaskName")
      continue
    }
    try {
      Enable-ScheduledTask -TaskPath $tp -TaskName $tn -ErrorAction Stop | Out-Null
      $check = Get-ScheduledTask -TaskPath $tp -TaskName $tn -ErrorAction Stop
      if ($check.Settings.Enabled -ne $true) {
        throw "task is still disabled after Enable-ScheduledTask"
      }
      $restored = @($restored) + @([ordered]@{
        TaskPath = $tp
        TaskName = $tn
        Attempt = $Attempt
        RestoredAt = (Get-Date).ToString('o')
      })
      [Console]::WriteLine("RESTORED " + $tp + $tn + " enabled=" + $check.Settings.Enabled)
    } catch {
      $errorText = $_.Exception.Message
      [Console]::Error.WriteLine("FAILED_RESTORE " + $tp + $tn + " err=" + $errorText)
      $failure = [ordered]@{
        TaskPath = $tp
        TaskName = $tn
        Error = $errorText
        Attempt = $Attempt
      }
      $failed = @($failed) + @($failure)
      $remainingEntry = [ordered]@{}
      foreach ($prop in $it.PSObject.Properties) {
        $remainingEntry[$prop.Name] = $prop.Value
      }
      $remainingEntry['LastRestoreError'] = $errorText
      $remainingEntry['RestoreAttempts'] = ([int]$it.RestoreAttempts) + 1
      $remaining = @($remaining) + @($remainingEntry)
    }
  }
  $result.restored = $restored
  $result.failed = $failed
  $result.remaining = $remaining
  if ($remaining.Count -eq 0) {
    try {
      Remove-Item -LiteralPath $Path -Force -ErrorAction Stop
      [Console]::WriteLine('RECOVERY_CLEARED')
    }
    catch {
      $result.cleanupError = $_.Exception.Message
      [Console]::Error.WriteLine("RECOVERY_CLEAR_FAILED " + $Path + " err=" + $_.Exception.Message)
    }
    $result.ok = $true
    return $result
  } else {
    try {
      Write-RecoveryRecord -Items $remaining -Path $Path
    }
    catch {
      $result.cleanupError = "failed to rewrite recovery file: " + $_.Exception.Message
      [Console]::Error.WriteLine(
        "RECOVERY_REWRITE_FAILED " + $Path + " err=" + $_.Exception.Message
      )
    }
    $result.ok = $false
    return $result
  }
}

function Restore-WithRetries {
  param(
    [string]$Path,
    [int]$Attempts = 3,
    [int]$DelayMs = 200
  )
  $initialExists = Test-Path -LiteralPath $Path
  $attempted = $false
  $restored = @()
  $last = $null
  $attemptCount = 0
  for ($attempt = 1; $attempt -le [Math]::Max(1, $Attempts); $attempt++) {
    $attemptCount = $attempt
    $last = Restore-FromRecoveryFile -Path $Path -Attempt $attempt
    if ($last.attempted) { $attempted = $true }
    $restored = @($restored) + @($last.restored)
    if ($last.ok) { break }
    if ($attempt -lt $Attempts) {
      Start-Sleep -Milliseconds ($DelayMs * $attempt)
    }
  }
  return [ordered]@{
    exists = $initialExists
    attempted = $attempted
    ok = [bool]($last -and $last.ok)
    attempts = $attemptCount
    restored = $restored
    failed = if ($last) { @($last.failed) } else { @() }
    remaining = if ($last) { @($last.remaining) } else { @() }
    cleanupError = if ($last) { $last.cleanupError } else { $null }
  }
}

function Invoke-RestoreWithRetriesSafe {
  param(
    [string]$Path,
    [int]$Attempts = 3,
    [int]$DelayMs = 200
  )
  try {
    return Restore-WithRetries -Path $Path -Attempts $Attempts -DelayMs $DelayMs
  }
  catch {
    $restoreException = $_.Exception.Message
    return [ordered]@{
      exists = Test-Path -LiteralPath $Path
      attempted = $true
      ok = $false
      attempts = 0
      restored = @()
      failed = @([ordered]@{
        TaskPath = ''
        TaskName = ''
        Error = $restoreException
        Attempt = 0
      })
      remaining = @([ordered]@{
        TaskPath = ''
        TaskName = ''
        Error = $restoreException
      })
      cleanupError = $null
    }
  }
}

function Get-AnodeStatus {
  param([string]$Exe, [string]$Chan, [string]$CancelPath = '', [int]$TimeoutMs = 10000)
  $psi = New-Object System.Diagnostics.ProcessStartInfo
  $psi.FileName = $Exe
  $psi.Arguments = "--channel $Chan status --json"
  $psi.UseShellExecute = $false
  $psi.CreateNoWindow = $true
  $psi.RedirectStandardOutput = $true
  $psi.RedirectStandardError = $true
  $psi.StandardOutputEncoding = [Text.Encoding]::UTF8
  $p = [System.Diagnostics.Process]::Start($psi)
  try {
    $deadline = (Get-Date).AddMilliseconds($TimeoutMs)
    while (-not $p.WaitForExit(200)) {
      if ($CancelPath -and (Test-Path -LiteralPath $CancelPath)) {
        try { $p.Kill() } catch {}
        return $null
      }
      if ((Get-Date) -ge $deadline) {
        try { $p.Kill() } catch {}
        return $null
      }
    }
    $out = $p.StandardOutput.ReadToEnd()
    if (-not $out.Trim()) { return $null }
    return ($out | ConvertFrom-Json)
  } finally {
    $p.Dispose()
  }
}

function Stop-AnodeChannel {
  param([string]$Exe, [string]$Chan, [int]$TimeoutSeconds = 12)
  try {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $Exe
    $psi.Arguments = "--channel $Chan quit"
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $p = [System.Diagnostics.Process]::Start($psi)
    try {
      if (-not $p.WaitForExit($TimeoutSeconds * 1000)) {
        try { $p.Kill() } catch {}
        return $false
      }
      return ($p.ExitCode -eq 0)
    } finally {
      $p.Dispose()
    }
  } catch {
    return $false
  }
}

function Write-LaunchResult {
  param(
    [bool]$Ready,
    [bool]$Cancelled,
    [object]$Status,
    [string]$ErrorText = '',
    [array]$Warnings = @(),
    [string]$RestoreWarning = ''
  )
  $state = $null
  if ($Status) {
    $state = [ordered]@{
      state = $Status.state
      session = $Status.session
      loginComplete = [bool]$Status.loginComplete
      signInPrompt = [bool]$Status.signInPrompt
      credentialState = $Status.credentialState
      credentialUser = $Status.credentialUser
      credentialRejected = [bool]$Status.credentialRejected
      lastError = $Status.lastError
    }
  }
  $result = [ordered]@{
    ready = $Ready
    cancelled = $Cancelled
    error = $ErrorText
    status = $state
    restoreWarning = $RestoreWarning
    warnings = @($Warnings)
  }
  [Console]::WriteLine('LAUNCH_RESULT=' + ($result | ConvertTo-Json -Compress -Depth 5))
}

function ConvertTo-TaskAuditEntry {
  param([object]$Task)
  $delay = ''
  $trigger = $Task.Triggers |
    Where-Object { $_.CimClass.CimClassName -eq 'MSFT_TaskLogonTrigger' } |
    Select-Object -First 1
  if ($null -ne $trigger -and $null -ne $trigger.Delay) {
    $delay = [string]$trigger.Delay
  }
  return [ordered]@{
    taskPath = [string]$Task.TaskPath
    taskName = [string]$Task.TaskName
    runLevel = [string]$Task.Principal.RunLevel
    state = [string]$Task.State
    delay = $delay
    userId = [string]$Task.Principal.UserId
    logonType = [string]$Task.Principal.LogonType
    reason = 'eligible'
  }
}

function Read-GuardEvidence {
  param(
    [string]$Path,
    [long]$Offset = 0
  )
  $result = [ordered]@{
    logPath = $Path
    logOffset = $Offset
    available = $false
    detectedSession = $null
    protectionStarted = $false
    protectedSession = $null
    explorerSeen = $false
    explorerSession = $null
    protectedCount = $null
    events = @()
  }
  if (-not (Test-Path -LiteralPath $Path)) { return $result }
  $text = ''
  try {
    $stream = [IO.File]::Open(
      $Path,
      [IO.FileMode]::Open,
      [IO.FileAccess]::Read,
      [IO.FileShare]::ReadWrite
    )
    try {
      if ($Offset -lt 0 -or $Offset -gt $stream.Length) { $Offset = 0 }
      [void]$stream.Seek($Offset, [IO.SeekOrigin]::Begin)
      $reader = New-Object IO.StreamReader($stream, [Text.Encoding]::UTF8, $true)
      try { $text = $reader.ReadToEnd() } finally { $reader.Dispose() }
    }
    finally {
      try { $stream.Dispose() } catch {}
    }
  }
  catch {
    $result.error = $_.Exception.Message
    return $result
  }
  $result.available = $true
  $interesting = @()
  foreach ($line in ($text -split "`r?`n")) {
    if ([string]::IsNullOrWhiteSpace($line)) { continue }
    if ($line -match 'DETECTED .*id=(\d+)') {
      $result.detectedSession = [int]$Matches[1]
    }
    if ($line -match 'PROTECT start session=(\d+)') {
      $result.protectionStarted = $true
      $result.protectedSession = [int]$Matches[1]
    }
    if ($line -match 'EXPLORER_SEEN session=(\d+)') {
      $result.explorerSeen = $true
      $result.explorerSession = [int]$Matches[1]
    }
    if ($line -match 'WATCH finished protectedCount=(\d+)') {
      $result.protectedCount = [int]$Matches[1]
    }
    if ($line -match 'WATCH (started|finished|stop file)|DETECTED |PROTECT start|\bKEY\s+(?:RunStuffHasBeenRun|StartupHasBeenRun|LogonSoundHasBeenPlayed)\b|EXPLORER_SEEN ') {
      $interesting = @($interesting) + @($line)
    }
  }
  $result.events = @($interesting | Select-Object -Last 40)
  return $result
}

function Test-TaskUserWritable {
  param([object]$Task)
  $rel = ($Task.TaskPath + $Task.TaskName).TrimStart('\')
  $filePath = Join-Path "$env:SystemRoot\System32\Tasks" $rel
  if (-not (Test-Path -LiteralPath $filePath)) { return $false }
  try {
    $acl = [System.IO.File]::GetAccessControl($filePath)
    $me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $rWrite = [System.Security.AccessControl.FileSystemRights]::Write
    $rFull = [System.Security.AccessControl.FileSystemRights]::FullControl
    $rMod = [System.Security.AccessControl.FileSystemRights]::Modify
    $rWData = [System.Security.AccessControl.FileSystemRights]::WriteData
    foreach ($rule in $acl.Access) {
      if ($rule.AccessControlType -ne 'Allow') { continue }
      $id = $rule.IdentityReference.Value
      if ($id -ieq $me -or $id -ieq 'BUILTIN\Users' -or $id -ieq 'NT AUTHORITY\Authenticated Users') {
        $fr = $rule.FileSystemRights
        if ((($fr -band $rFull) -eq $rFull) -or (($fr -band $rMod) -eq $rMod) -or (($fr -band $rWrite) -eq $rWrite) -or (($fr -band $rWData) -eq $rWData)) {
          return $true
        }
      }
    }
  } catch {
    return $false
  }
  return $false
}

function Get-CandidateLogonTasks {
  param([switch]$AllowElevated)
  $all = Get-ScheduledTask -ErrorAction SilentlyContinue | Where-Object {
    $_.TaskPath -notlike '\Microsoft\*' -and
    $_.TaskName -notmatch 'Anode' -and
    $_.Settings.Enabled -eq $true -and
    ($_.Triggers | Where-Object { $_.CimClass.CimClassName -eq 'MSFT_TaskLogonTrigger' -and $_.Enabled -ne $false })
  }
  $suspendable = New-Object System.Collections.Generic.List[object]
  $skipped = New-Object System.Collections.Generic.List[object]
  $isAdmin = (New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

  foreach ($t in $all) {
    $isLimited = ($t.Principal.RunLevel -eq 'Limited')
    $writable = if ($isAdmin) { $true } else { Test-TaskUserWritable -Task $t }
    if (($isLimited -or ($AllowElevated -and $isAdmin)) -and $writable) {
      $suspendable.Add($t)
    } else {
      $reason = if (-not $isLimited -and -not $isAdmin) { 'requires-admin-runlevel-highest' }
                elseif (-not $writable) { 'not-user-writable' }
                else { 'excluded' }
      $delay = ''
      $trigger = $t.Triggers |
        Where-Object { $_.CimClass.CimClassName -eq 'MSFT_TaskLogonTrigger' } |
        Select-Object -First 1
      if ($null -ne $trigger -and $null -ne $trigger.Delay) {
        $delay = [string]$trigger.Delay
      }
      $skipped.Add([PSCustomObject]@{
        TaskPath = $t.TaskPath
        TaskName = $t.TaskName
        RunLevel = "$($t.Principal.RunLevel)"
        State = "$($t.State)"
        Delay = $delay
        UserId = "$($t.Principal.UserId)"
        LogonType = "$($t.Principal.LogonType)"
        Reason = $reason
      })
    }
  }
  return [PSCustomObject]@{
    Suspendable = $suspendable
    Skipped = $skipped
    IsAdmin = $isAdmin
  }
}

function Populate-DiscoveryAudit {
  param([object]$Found)
  $audit.discovered = [ordered]@{
    suspendableCount = [int]$Found.Suspendable.Count
    skippedCount = [int]$Found.Skipped.Count
    isAdmin = [bool]$Found.IsAdmin
  }
  $audit.suspendable = @(
    $Found.Suspendable | ForEach-Object { ConvertTo-TaskAuditEntry -Task $_ }
  )
  $audit.skipped = @(
    $Found.Skipped | ForEach-Object {
      [ordered]@{
        taskPath = [string]$_.TaskPath
        taskName = [string]$_.TaskName
        runLevel = [string]$_.RunLevel
        state = [string]$_.State
        delay = [string]$_.Delay
        userId = [string]$_.UserId
        logonType = [string]$_.LogonType
        reason = [string]$_.Reason
      }
    }
  )
}

function Write-DiscoveryAuditEvent {
  Write-AuditEvent -EventName 'tasks_discovered' -Data ([ordered]@{
    suspendableCount = $audit.discovered.suspendableCount
    skippedCount = $audit.discovered.skippedCount
    isAdmin = $audit.discovered.isAdmin
    suspendable = @($audit.suspendable)
    skipped = @($audit.skipped)
  })
}

if ($RestoreOnly) {
  Write-AuditEvent -EventName 'run_started' -Data ([ordered]@{
    mode = 'restore-only'
    recoveryFile = $RecoveryFile
  }) -Phase 'restoring'
  $restore = Invoke-RestoreWithRetriesSafe -Path $RecoveryFile -Attempts 3 -DelayMs 200
  $audit.restore.startup = $restore
  $audit.recoveryPending = Test-Path -LiteralPath $RecoveryFile
  if ($restore.ok) {
    $audit.phase = 'restore-complete'
    Write-AuditEvent -EventName 'recovery_succeeded' -Data ([ordered]@{
      attempts = $restore.attempts
      restoredCount = @($restore.restored).Count
    })
    if ($restore.cleanupError) {
      Add-AuditWarning ("Recovery file cleanup failed: " + $restore.cleanupError)
    }
  }
  else {
    $remainingCount = @($restore.remaining).Count
    $restoreError = "Recovery of suspended logon tasks did not complete after $($restore.attempts) attempt(s); $remainingCount task(s) remain in $RecoveryFile."
    if ($restore.cleanupError) {
      $restoreError += " Rewrite error: " + $restore.cleanupError
    }
    $audit.phase = 'restore-failed'
    $audit.error = $restoreError
    $audit.restoreWarning = $restoreError
    Add-AuditWarning $restoreError
    Write-AuditEvent -EventName 'recovery_failed' -Data ([ordered]@{
      attempts = $restore.attempts
      failedCount = @($restore.failed).Count
      remainingCount = $remainingCount
      remaining = @($restore.remaining)
    })
  }
  $finishedPhase = if ($restore.ok -and @($audit.warnings).Count -gt 0) {
    'restore-complete-with-warning'
  } else {
    $audit.phase
  }
  $audit.phase = $finishedPhase
  Write-AuditEvent -EventName 'run_finished' -Data ([ordered]@{
    restoreOnly = $true
    restoreOk = [bool]$restore.ok
    attempts = $restore.attempts
    restoredCount = @($restore.restored).Count
    remainingCount = @($restore.remaining).Count
    recoveryPending = [bool]$audit.recoveryPending
    warningCount = @($audit.warnings).Count
  }) -Phase $finishedPhase
  [void](Write-LastSummary)
  if ($restore.ok) { exit 0 } else { exit 2 }
}

$mode = if ($UseSavedCredential) { 'saved-credential' } elseif ($SignIn) { 'sign-in' } else { 'interactive' }
Write-AuditEvent -EventName 'run_started' -Data ([ordered]@{
  mode = $mode
  dryRun = [bool]$DryRun
}) -Phase 'starting'

if ($DryRun) {
  $audit.recoveryPending = Test-Path -LiteralPath $RecoveryFile
  if ($audit.recoveryPending) {
    Write-Output ("RECOVERY_PENDING " + $RecoveryFile)
    Write-AuditEvent -EventName 'recovery_pending' -Data ([ordered]@{
      recoveryFile = $RecoveryFile
      dryRunReadOnly = $true
    })
  }
  $found = Get-CandidateLogonTasks -AllowElevated:$IncludeElevated
  Populate-DiscoveryAudit -Found $found
  Write-DiscoveryAuditEvent
  Write-Output ("DISCOVERED_SUSPENDABLE=" + $found.Suspendable.Count + " SKIPPED=" + $found.Skipped.Count)
  foreach ($t in $found.Suspendable) {
    $delay = ($t.Triggers | Where-Object { $_.CimClass.CimClassName -eq 'MSFT_TaskLogonTrigger' } | Select-Object -First 1).Delay
    Write-Output ("  WILL_SUSPEND " + $t.TaskPath + $t.TaskName + " runLevel=" + $t.Principal.RunLevel + " state=" + $t.State + " delay=" + $delay)
  }
  foreach ($s in $found.Skipped) {
    Write-Output ("  WILL_SKIP " + $s.TaskPath + $s.TaskName + " runLevel=" + $s.RunLevel + " reason=" + $s.Reason)
  }
  $audit.phase = 'dry-run'
  Write-AuditEvent -EventName 'run_finished' -Data ([ordered]@{
    dryRun = $true
    suspendableCount = $audit.discovered.suspendableCount
    skippedCount = $audit.discovered.skippedCount
    recoveryPending = [bool]$audit.recoveryPending
  })
  [void](Write-LastSummary)
  exit 0
}

# Recover leftover suspended tasks before modifying anything for a new launch.
if (Test-Path -LiteralPath $RecoveryFile) {
  Write-Output ("RECOVERY_FOUND " + $RecoveryFile)
  Write-AuditEvent -EventName 'recovery_detected' -Data ([ordered]@{
    recoveryFile = $RecoveryFile
  }) -Phase 'recovering-prior-run'
  $startupRestore = Invoke-RestoreWithRetriesSafe -Path $RecoveryFile -Attempts 3 -DelayMs 200
  $audit.restore.startup = $startupRestore
  if ($startupRestore.ok) {
    $audit.recoveryPending = Test-Path -LiteralPath $RecoveryFile
    Write-AuditEvent -EventName 'recovery_succeeded' -Data ([ordered]@{
      attempts = $startupRestore.attempts
      restoredCount = @($startupRestore.restored).Count
      recoveryPending = [bool]$audit.recoveryPending
    })
    if ($startupRestore.cleanupError) {
      Add-AuditWarning ("Recovery file cleanup failed: " + $startupRestore.cleanupError)
    }
  }
  else {
    $remainingCount = @($startupRestore.remaining).Count
    $restoreError = "Recovery of previously suspended logon tasks failed after $($startupRestore.attempts) attempt(s); $remainingCount task(s) remain in $RecoveryFile."
    if ($startupRestore.cleanupError) {
      $restoreError += " Rewrite error: " + $startupRestore.cleanupError
    }
    $audit.recoveryPending = $true
    $audit.error = $restoreError
    $audit.restoreWarning = $restoreError
    $audit.phase = 'aborted-recovery-failed'
    Add-AuditWarning $restoreError
    Write-AuditEvent -EventName 'recovery_failed' -Data ([ordered]@{
      attempts = $startupRestore.attempts
      failedCount = @($startupRestore.failed).Count
      remainingCount = $remainingCount
      remaining = @($startupRestore.remaining)
      abortedLaunch = $true
    })
    Write-AuditEvent -EventName 'run_finished' -Data ([ordered]@{
      ready = $false
      cancelled = $false
      abortedLaunch = $true
      error = $audit.error
      restoreWarning = $audit.restoreWarning
      recoveryPending = $true
      warningCount = @($audit.warnings).Count
    }) -Phase 'aborted-recovery-failed'
    [void](Write-LastSummary)
    Write-LaunchResult -Ready $false -Cancelled $false -Status $null -ErrorText $restoreError -Warnings @($audit.warnings) -RestoreWarning $restoreError
    exit 2
  }
}

$found = Get-CandidateLogonTasks -AllowElevated:$IncludeElevated
Populate-DiscoveryAudit -Found $found
Write-Output ("DISCOVERED_SUSPENDABLE=" + $found.Suspendable.Count + " SKIPPED=" + $found.Skipped.Count)
foreach ($t in $found.Suspendable) {
  $delay = ($t.Triggers | Where-Object { $_.CimClass.CimClassName -eq 'MSFT_TaskLogonTrigger' } | Select-Object -First 1).Delay
  Write-Output ("  WILL_SUSPEND " + $t.TaskPath + $t.TaskName + " runLevel=" + $t.Principal.RunLevel + " state=" + $t.State + " delay=" + $delay)
}
foreach ($s in $found.Skipped) {
  Write-Output ("  WILL_SKIP " + $s.TaskPath + $s.TaskName + " runLevel=" + $s.RunLevel + " reason=" + $s.Reason)
}
Write-DiscoveryAuditEvent

if ($CancelFile -and (Test-Path -LiteralPath $CancelFile)) {
  $cancelledMessage = 'saved-credential launch cancelled'
  $audit.cancelled = $true
  $audit.error = $cancelledMessage
  $audit.phase = 'cancelled'
  Add-AuditWarning $cancelledMessage
  Write-AuditEvent -EventName 'launch_cancelled'
  Write-AuditEvent -EventName 'run_finished' -Data ([ordered]@{
    ready = $false
    cancelled = $true
    error = $cancelledMessage
    recoveryPending = [bool]$audit.recoveryPending
    warningCount = @($audit.warnings).Count
  }) -Phase 'cancelled'
  [void](Write-LastSummary)
  Write-LaunchResult -Ready $false -Cancelled $true -Status $null -ErrorText $cancelledMessage -Warnings @($audit.warnings)
  exit 3
}

$existingStatus = Get-AnodeStatus -Exe $AnodeExe -Chan $Channel -CancelPath $CancelFile
if ($existingStatus -and $existingStatus.daemonRunning -ne $false -and $existingStatus.state -ne 'stopped') {
  if ($UseSavedCredential -and $existingStatus.state -in @('error', 'logon-error')) {
    Write-Output ("CLEARING_FAILED_CHANNEL state=" + $existingStatus.state)
    Write-AuditEvent -EventName 'clearing_failed_channel' -Data ([ordered]@{
      state = [string]$existingStatus.state
      session = $existingStatus.session
    })
    [void](Stop-AnodeChannel -Exe $AnodeExe -Chan $Channel)
    $existingStatus = Get-AnodeStatus -Exe $AnodeExe -Chan $Channel -CancelPath $CancelFile
  }
  if ($existingStatus -and $existingStatus.daemonRunning -ne $false -and $existingStatus.state -ne 'stopped') {
    $activeError = "Anode channel '$Channel' is already active (state=$($existingStatus.state), session=$($existingStatus.session)). Run 'anode quit' first."
    $audit.error = $activeError
    $audit.phase = 'rejected-active-channel'
    Write-AuditEvent -EventName 'channel_active' -Data ([ordered]@{
      state = [string]$existingStatus.state
      session = $existingStatus.session
    })
    Write-AuditEvent -EventName 'run_finished' -Data ([ordered]@{
      ready = $false
      cancelled = $false
      error = $activeError
      state = [string]$existingStatus.state
      session = $existingStatus.session
      abortedLaunch = $true
      warningCount = @($audit.warnings).Count
    }) -Phase 'rejected-active-channel'
    [void](Write-LastSummary)
    throw $activeError
  }
}

if (Test-Path -LiteralPath $stopFile) { Remove-Item -LiteralPath $stopFile -Force }

$suspended = New-Object System.Collections.Generic.List[object]
$guardProc = $null
$guardStarted = $false
$anodeProc = $null
$anodeLaunched = $false
$ready = $false
$cancelled = $false
$lastStatus = $null
$launchError = ''
$restoreWarning = ''

try {
  foreach ($t in $found.Suspendable) {
    $suspendedAt = (Get-Date).ToString('o')
    $delay = ($t.Triggers | Where-Object { $_.CimClass.CimClassName -eq 'MSFT_TaskLogonTrigger' } | Select-Object -First 1).Delay
    $entry = [ordered]@{
      TaskPath = $t.TaskPath
      TaskName = $t.TaskName
      RunLevel = "$($t.Principal.RunLevel)"
      State = "$($t.State)"
      Delay = [string]$delay
      UserId = "$($t.Principal.UserId)"
      LogonType = "$($t.Principal.LogonType)"
      Reason = 'suspended'
      SuspendedAt = $suspendedAt
    }
    # Record before disabling so even an abrupt crash right after can be recovered.
    $pendingList = New-Object System.Collections.Generic.List[object]
    foreach ($x in $suspended) { $pendingList.Add($x) }
    $pendingList.Add([PSCustomObject]$entry)
    Write-RecoveryRecord -Items $pendingList.ToArray() -Path $RecoveryFile

    try {
      Disable-ScheduledTask -TaskPath $t.TaskPath -TaskName $t.TaskName -ErrorAction Stop | Out-Null
      $suspended.Add([PSCustomObject]$entry)
      $audit.suspended = @($audit.suspended) + @($entry)
      Write-Output ("SUSPENDED " + $t.TaskPath + $t.TaskName)
      Write-AuditEvent -EventName 'task_suspended' -Data ([ordered]@{
        taskPath = [string]$t.TaskPath
        taskName = [string]$t.TaskName
        runLevel = [string]$t.Principal.RunLevel
        delay = [string]$delay
        reason = 'suspended'
      })
    } catch {
      $disableError = $_.Exception.Message
      $message = "SKIP_DISABLE_FAILED " + $t.TaskPath + $t.TaskName + " err=" + $disableError
      Write-Warning $message
      Add-AuditWarning $message
      $audit.skipped = @($audit.skipped) + @([ordered]@{
        taskPath = [string]$t.TaskPath
        taskName = [string]$t.TaskName
        runLevel = [string]$t.Principal.RunLevel
        state = [string]$t.State
        delay = [string]$delay
        userId = [string]$t.Principal.UserId
        logonType = [string]$t.Principal.LogonType
        reason = 'disable-failed'
        error = $disableError
      })
      Write-AuditEvent -EventName 'task_disable_failed' -Data ([ordered]@{
        taskPath = [string]$t.TaskPath
        taskName = [string]$t.TaskName
        error = $disableError
      })
      Write-RecoveryRecord -Items $suspended.ToArray() -Path $RecoveryFile
    }
  }
  if ($suspended.Count -eq 0 -and (Test-Path -LiteralPath $RecoveryFile)) {
    Remove-Item -LiteralPath $RecoveryFile -Force -ErrorAction SilentlyContinue
  }
  $audit.recoveryPending = Test-Path -LiteralPath $RecoveryFile

  if (Test-Path -LiteralPath $GuardLog) {
    try { $audit.guardLogOffset = [long](Get-Item -LiteralPath $GuardLog).Length } catch {}
  }
  $guardProc = Start-Process -FilePath $guardExe -ArgumentList @(
    '--watch', '--log', $GuardLog, '--poll-ms', '15', '--max-seconds', ($ReadyWaitSeconds + 120), '--stop-file', $stopFile
  ) -PassThru -WindowStyle Hidden
  $guardStarted = $true
  $audit.guardPid = $guardProc.Id
  $audit.guardEvidence.started = $true
  $audit.guardEvidence.logPath = $GuardLog
  $audit.guardEvidence.logOffset = $audit.guardLogOffset
  Write-AuditEvent -EventName 'guard_started' -Data ([ordered]@{
    pid = $guardProc.Id
    logPath = $GuardLog
    logOffset = $audit.guardLogOffset
    stopFile = $stopFile
  })

  $anodeArgs = @('--channel', $Channel, 'up', '--state-dir', $StateDir)
  if ($UseSavedCredential) {
    $anodeArgs += '--saved-credential'
    if ($Hidden) { $anodeArgs += '--hidden' }
  }
  elseif ($SignIn) { $anodeArgs += '--sign-in' }
  elseif ($Hidden) { $anodeArgs += '--hidden' }

  $anodeProc = Start-Process -FilePath $AnodeExe -ArgumentList $anodeArgs -PassThru -RedirectStandardOutput $anodeOut -RedirectStandardError $anodeErr
  $anodeLaunched = $true
  $audit.anodePid = $anodeProc.Id
  Write-Output ("STARTED AnodePID=" + $anodeProc.Id + " GuardPID=" + $guardProc.Id + " GuardLog=" + $GuardLog + " RecoveryFile=" + $RecoveryFile)
  Write-AuditEvent -EventName 'anode_started' -Data ([ordered]@{
    pid = $anodeProc.Id
    channel = $Channel
    stdout = $anodeOut
    stderr = $anodeErr
  })

  $deadline = (Get-Date).AddSeconds($ReadyWaitSeconds)
  while ((Get-Date) -lt $deadline) {
    if ($CancelFile -and (Test-Path -LiteralPath $CancelFile)) {
      $cancelled = $true
      $launchError = 'saved-credential launch cancelled'
      Write-Output 'LAUNCHER_CANCELLED'
      Write-AuditEvent -EventName 'launcher_cancelled'
      break
    }
    if ($anodeProc.HasExited) {
      $lastStatus = Get-AnodeStatus -Exe $AnodeExe -Chan $Channel -CancelPath $CancelFile
      $launchError = "ANODE_EXITED code=$($anodeProc.ExitCode)"
      Write-Warning $launchError
      break
    }
    $st = Get-AnodeStatus -Exe $AnodeExe -Chan $Channel -CancelPath $CancelFile
    if ($st) {
      $lastStatus = $st
      if ($st.state -eq 'ready' -and $st.loginComplete -eq $true) {
        $ready = $true
        Write-Output ("SEAT_READY session=" + $st.session + " waitingBufferSec=" + $PostReadyBufferSeconds)
        Write-AuditEvent -EventName 'seat_ready' -Data ([ordered]@{
          session = $st.session
          readyWaitSeconds = $ReadyWaitSeconds
          postReadyBufferSeconds = $PostReadyBufferSeconds
        }) -Phase 'ready-buffering'
        break
      }
      $anodeState = [string]$st.state
      $credentialState = [string]$st.credentialState
      if ($anodeState -in @('error', 'logon-error') -or [bool]$st.credentialRejected -or $credentialState -in @('missing', 'invalid', 'read-error', 'failed', 'rejected', 'locked')) {
        $launchError = if ($st.lastError) { [string]$st.lastError } else { "state=$anodeState credentialState=$credentialState" }
        Write-Warning ("ANODE_ERROR state=" + $anodeState + " credentialState=" + $credentialState + " error=" + $launchError)
        break
      }
    }
    Start-Sleep -Seconds 1
  }

  if (-not $ready -and -not $launchError -and -not $cancelled) {
    $launchError = "Timed out after $ReadyWaitSeconds seconds waiting for Anode"
  }
  if ($ready -and $PostReadyBufferSeconds -gt 0) {
    Start-Sleep -Seconds $PostReadyBufferSeconds
  }
}
catch {
  $exceptionMessage = $_.Exception.Message
  if (-not $launchError) { $launchError = $exceptionMessage }
  Write-Warning ("CLEAN_LAUNCHER_EXCEPTION " + $exceptionMessage)
  Add-AuditWarning ("CLEAN_LAUNCHER_EXCEPTION " + $exceptionMessage)
  Write-AuditEvent -EventName 'launcher_exception' -Data ([ordered]@{
    error = $exceptionMessage
  }) -Phase 'failed'
}
finally {
  if ($suspended.Count -gt 0 -or (Test-Path -LiteralPath $RecoveryFile)) {
    $finalRestore = Invoke-RestoreWithRetriesSafe -Path $RecoveryFile -Attempts 3 -DelayMs 200
    $audit.restore.final = $finalRestore
    if ($finalRestore.ok) {
      $audit.recoveryPending = Test-Path -LiteralPath $RecoveryFile
      Write-AuditEvent -EventName 'recovery_completed' -Data ([ordered]@{
        attempts = $finalRestore.attempts
        restoredCount = @($finalRestore.restored).Count
      })
      if ($finalRestore.cleanupError) {
        Add-AuditWarning ("Recovery file cleanup failed: " + $finalRestore.cleanupError)
      }
    }
    else {
      $remainingCount = @($finalRestore.remaining).Count
      $restoreWarning = "Failed to restore $remainingCount suspended logon task(s) after $($finalRestore.attempts) attempt(s); recovery file retained at $RecoveryFile."
      if ($finalRestore.cleanupError) {
        $restoreWarning += " Rewrite error: " + $finalRestore.cleanupError
      }
      $audit.recoveryPending = Test-Path -LiteralPath $RecoveryFile
      Add-AuditWarning $restoreWarning
      Write-Warning $restoreWarning
      Write-AuditEvent -EventName 'recovery_failed' -Data ([ordered]@{
        attempts = $finalRestore.attempts
        failedCount = @($finalRestore.failed).Count
        remainingCount = $remainingCount
        remaining = @($finalRestore.remaining)
        recoveryFileRetained = [bool]$audit.recoveryPending
        rewriteError = $finalRestore.cleanupError
      })
    }
  }
  if ($guardProc) {
    $guardExitCode = $null
    try {
      if (-not $guardProc.HasExited) {
        [IO.File]::WriteAllText($stopFile, 'stop', (New-Object Text.UTF8Encoding($false)))
        if (-not $guardProc.WaitForExit(5000)) {
          try { [void]$guardProc.Kill() } catch {}
          try { [void]$guardProc.WaitForExit(2000) } catch {}
        }
      }
      if ($guardProc.HasExited) { $guardExitCode = $guardProc.ExitCode }
    }
    catch {
      Add-AuditWarning ("Guard stop failed: " + $_.Exception.Message)
    }
    if (Test-Path -LiteralPath $stopFile) {
      Remove-Item -LiteralPath $stopFile -Force -ErrorAction SilentlyContinue
    }
    if ($guardStarted) {
      $evidence = Read-GuardEvidence -Path $GuardLog -Offset ([long]$audit.guardLogOffset)
      $evidence["started"] = $true
      $audit.guardEvidence = $evidence
    }
    Write-AuditEvent -EventName 'guard_stopped' -Data ([ordered]@{
      exited = [bool]($guardExitCode -ne $null)
      exitCode = $guardExitCode
      detectedSession = $audit.guardEvidence.detectedSession
      protectionStarted = [bool]$audit.guardEvidence.protectionStarted
      protectedSession = $audit.guardEvidence.protectedSession
      explorerSeen = [bool]$audit.guardEvidence.explorerSeen
      protectedCount = $audit.guardEvidence.protectedCount
    })
  }
  Write-Output ("CLEAN_LAUNCHER_DONE ready=" + $ready + " time=" + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss.fff'))
}

if (-not $ready -and $anodeLaunched) {
  $stopped = Stop-AnodeChannel -Exe $AnodeExe -Chan $Channel
  Write-AuditEvent -EventName 'anode_stopped_after_failure' -Data ([ordered]@{
    ok = [bool]$stopped
  })
}

$audit.ready = [bool]$ready
$audit.cancelled = [bool]$cancelled
$audit.error = if ([string]::IsNullOrWhiteSpace($launchError)) { $null } else { $launchError }
$audit.restoreWarning = if ([string]::IsNullOrWhiteSpace($restoreWarning)) { $null } else { $restoreWarning }
if ($lastStatus) {
  $audit.status = [ordered]@{
    state = $lastStatus.state
    session = $lastStatus.session
    loginComplete = [bool]$lastStatus.loginComplete
    signInPrompt = [bool]$lastStatus.signInPrompt
    credentialState = $lastStatus.credentialState
    credentialUser = $lastStatus.credentialUser
    credentialRejected = [bool]$lastStatus.credentialRejected
    lastError = $lastStatus.lastError
  }
}
$audit.recoveryPending = Test-Path -LiteralPath $RecoveryFile
$warningCount = @($audit.warnings).Count
if ($ready -and $warningCount -gt 0) { $audit.phase = 'completed-with-warning' }
elseif ($ready) { $audit.phase = 'completed' }
elseif ($cancelled) { $audit.phase = 'cancelled' }
elseif ($warningCount -gt 0) { $audit.phase = 'failed-with-warning' }
else { $audit.phase = 'failed' }
Write-AuditEvent -EventName 'run_finished' -Data ([ordered]@{
  ready = [bool]$ready
  cancelled = [bool]$cancelled
  session = $audit.status.session
  error = $audit.error
  restoreWarning = $audit.restoreWarning
  recoveryPending = [bool]$audit.recoveryPending
  warningCount = $warningCount
}) -Phase $audit.phase
[void](Write-LastSummary)

Write-LaunchResult -Ready $ready -Cancelled $cancelled -Status $lastStatus -ErrorText $launchError -Warnings @($audit.warnings) -RestoreWarning $restoreWarning
if ($ready) { exit 0 }
if ($cancelled) { exit 3 }
exit 2
