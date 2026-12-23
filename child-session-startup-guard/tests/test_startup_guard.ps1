param(
  [string]$ScriptPath = (Join-Path $PSScriptRoot '..\Start-CleanAnode.ps1'),
  [switch]$KeepTemp
)

$ErrorActionPreference = 'Stop'
$scriptPath = (Resolve-Path -LiteralPath $ScriptPath).Path
$script:Passed = 0
$script:Failed = 0
$script:MockRestoreCalls = New-Object System.Collections.Generic.List[string]
$script:MockFailTasks = @{}
$powerShellExe = (Get-Process -Id $PID).Path
if (-not $powerShellExe) {
  $powerShellExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
}

function Assert-True {
  param([bool]$Condition, [string]$Message)
  if (-not $Condition) { throw $Message }
}

function Assert-Equal {
  param([object]$Actual, [object]$Expected, [string]$Message)
  if ($Actual -is [Array] -or $Expected -is [Array]) {
    $actualArray = @($Actual)
    $expectedArray = @($Expected)
    $differences = @(
      Compare-Object -ReferenceObject $actualArray -DifferenceObject $expectedArray -SyncWindow 0
    )
    if ($actualArray.Count -ne $expectedArray.Count -or $differences.Count -gt 0) {
      throw "$Message (expected '$($expectedArray -join ',')', actual '$($actualArray -join ',')')"
    }
  }
  elseif ($Actual -ne $Expected) {
    throw "$Message (expected '$Expected', actual '$Actual')"
  }
}

function Invoke-TestCase {
  param([string]$Name, [scriptblock]$Body)
  try {
    & $Body
    $script:Passed++
    Write-Output ("PASS " + $Name)
  }
  catch {
    $script:Failed++
    Write-Output ("FAIL " + $Name + ": " + $_.Exception.Message)
  }
}

function Invoke-WithCapturedConsole {
  param([scriptblock]$Action)
  $oldOut = [Console]::Out
  $oldErr = [Console]::Error
  $capturedOut = New-Object IO.StringWriter
  $capturedErr = New-Object IO.StringWriter
  [Console]::SetOut($capturedOut)
  [Console]::SetError($capturedErr)
  try {
    $value = & $Action
  }
  finally {
    [Console]::SetOut($oldOut)
    [Console]::SetError($oldErr)
  }
  return [pscustomobject]@{
    Value = $value
    Stdout = $capturedOut.ToString()
    Stderr = $capturedErr.ToString()
  }
}

function Import-GuardFunctions {
  param([string]$Path, [string[]]$Names)
  $tokens = $null
  $errors = $null
  $ast = [System.Management.Automation.Language.Parser]::ParseFile(
    $Path,
    [ref]$tokens,
    [ref]$errors
  )
  if ($errors.Count -gt 0) {
    throw ("PowerShell parse failed: " + ($errors | Out-String))
  }
  $definitions = New-Object System.Collections.Generic.List[scriptblock]
  $allFunctions = @(
    $ast.FindAll(
      {
        param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst]
      },
      $true
    )
  )
  foreach ($name in $Names) {
    $matched = @($allFunctions | Where-Object { $_.Name -eq $name })
    if ($matched.Count -ne 1) {
      throw "Expected one function '$name', found $($matched.Count)"
    }
    $definitions.Add([scriptblock]::Create($matched[0].Extent.Text))
  }
  return [pscustomobject]@{
    Ast = $ast
    Definitions = $definitions
  }
}

function Invoke-CleanAnodeScript {
  param([string[]]$Arguments)
  $psi = New-Object System.Diagnostics.ProcessStartInfo
  $psi.FileName = $powerShellExe
  $allArgs = @(
    '-NoProfile',
    '-ExecutionPolicy', 'Bypass',
    '-File', $scriptPath
  ) + @($Arguments)
  $quotedArgs = foreach ($arg in $allArgs) {
    $text = [string]$arg
    if ($text -match '[\s"]') {
      '"' + ($text -replace '"', '\"') + '"'
    }
    else {
      $text
    }
  }
  $psi.Arguments = $quotedArgs -join ' '
  $psi.UseShellExecute = $false
  $psi.CreateNoWindow = $true
  $psi.RedirectStandardOutput = $true
  $psi.RedirectStandardError = $true
  $psi.StandardOutputEncoding = [Text.Encoding]::UTF8
  $psi.StandardErrorEncoding = [Text.Encoding]::UTF8
  $process = [System.Diagnostics.Process]::Start($psi)
  try {
    $stdout = $process.StandardOutput.ReadToEnd()
    $stderr = $process.StandardError.ReadToEnd()
    $process.WaitForExit()
    return [pscustomobject]@{
      ExitCode = $process.ExitCode
      Stdout = $stdout
      Stderr = $stderr
    }
  }
  finally {
    $process.Dispose()
  }
}

function Get-TempFiles {
  param([string]$Directory)
  return @(
    Get-ChildItem -LiteralPath $Directory -Force -File |
      Where-Object { $_.Name -like '.*.tmp-*' }
  )
}

function Enable-ScheduledTask {
  [CmdletBinding()]
  param(
    [Parameter(Position = 0)][string]$TaskPath,
    [Parameter(Position = 1)][string]$TaskName
  )
  $script:MockRestoreCalls.Add($TaskPath + '|' + $TaskName)
  if ($script:MockFailTasks.ContainsKey($TaskName) -and $script:MockFailTasks[$TaskName]) {
    throw "simulated Enable-ScheduledTask failure for $TaskName"
  }
}

function Get-ScheduledTask {
  [CmdletBinding()]
  param(
    [Parameter(Position = 0)][string]$TaskPath,
    [Parameter(Position = 1)][string]$TaskName
  )
  return [pscustomobject]@{
    TaskPath = $TaskPath
    TaskName = $TaskName
    Settings = [pscustomobject]@{ Enabled = $true }
  }
}

$tempRoot = Join-Path (
  [IO.Path]::GetTempPath()
) ('cu-guard-tests-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $tempRoot -Force | Out-Null

try {
  $guardBundle = Import-GuardFunctions -Path $scriptPath -Names @(
    'Get-SafeChannelToken',
    'Write-JsonAtomic',
    'Write-RecoveryRecord',
    'Restore-FromRecoveryFile',
    'Restore-WithRetries',
    'Invoke-RestoreWithRetriesSafe',
    'Read-GuardEvidence',
    'ConvertTo-TaskAuditEntry'
  )
  foreach ($definition in $guardBundle.Definitions) {
    . $definition
  }
  $ast = $guardBundle.Ast

  Invoke-TestCase 'PowerShell AST parses cleanly' {
    Assert-True ($null -ne $ast) 'AST should exist'
    $tokens = $null
    $errors = $null
    [void][System.Management.Automation.Language.Parser]::ParseFile(
      $scriptPath,
      [ref]$tokens,
      [ref]$errors
    )
    Assert-Equal $errors.Count 0 'Script should have no parse errors'
  }

  Invoke-TestCase 'Channel tokens are stable and sanitized' {
    Assert-Equal (Get-SafeChannelToken -Value '') 'main' 'Empty channel maps to main'
    Assert-Equal (Get-SafeChannelToken -Value 'main') 'main' 'Main channel stays main'
      $encoded = Get-SafeChannelToken -Value 'alpha/beta:01'
      Assert-True ($encoded -match '^alpha_beta_01--[0-9a-f]{16}$') 'Punctuation is encoded without collisions'
      Assert-Equal (Get-SafeChannelToken -Value 'alpha/beta:01') $encoded 'Encoding is stable'
  }

  Invoke-TestCase 'Recovery record writes atomic JSON arrays' {
    $directory = Join-Path $tempRoot 'atomic'
    New-Item -ItemType Directory -Path $directory -Force | Out-Null
    $path = Join-Path $directory 'suspended-logon-tasks.json'
    $one = [ordered]@{
      TaskPath = '\Fixture\'
      TaskName = 'One'
      SuspendedAt = '2026-12-22T10:00:00.0000000+08:00'
      RunLevel = 'Limited'
      Delay = 'PT3S'
    }
    Write-RecoveryRecord -Items @($one) -Path $path
    $rawOne = [IO.File]::ReadAllText($path, [Text.Encoding]::UTF8).Trim()
    Assert-True ($rawOne.StartsWith('[') -and $rawOne.EndsWith(']')) 'Single item must be a JSON array'
    $parsedOne = ConvertFrom-Json -InputObject $rawOne
    Assert-Equal @($parsedOne).Count 1 'Single item array should parse to one entry'
    Assert-Equal @($parsedOne)[0].TaskName 'One' 'Single entry name should round-trip'

    $two = [ordered]@{
      TaskPath = '\Fixture\'
      TaskName = 'Two'
      SuspendedAt = '2026-12-22T10:01:00.0000000+08:00'
      RunLevel = 'Limited'
      Delay = 'PT1M'
    }
    Write-RecoveryRecord -Items @($one, $two) -Path $path
    $rawTwo = [IO.File]::ReadAllText($path, [Text.Encoding]::UTF8)
    Assert-True ($rawTwo.Trim().StartsWith('[') -and $rawTwo.Trim().EndsWith(']')) 'Replacement must remain a JSON array'
    $parsedTwo = ConvertFrom-Json -InputObject $rawTwo
    Assert-Equal $parsedTwo.Count 2 'Replacement should contain two entries'
    Assert-Equal $parsedTwo[1].TaskName 'Two' 'Replacement entry should be present'
    Assert-Equal (Get-TempFiles -Directory $directory).Count 0 'No temporary files should remain'
  }

  Invoke-TestCase 'Guard log evidence honors offsets and parses key events' {
    $path = Join-Path $tempRoot 'startup-guard.log'
    $prefix = "2026-12-22 11:00:00.000 DETECTED via WTSGetChildSessionId id=7 user= keyExistedBefore=False`r`n"
    [IO.File]::WriteAllText($path, $prefix, (New-Object Text.UTF8Encoding($false)))
    $offset = [long](Get-Item -LiteralPath $path).Length
    $newLog = @(
      '2026-12-22 11:39:17.648 WATCH started pid=5944 parentSession=7 user=example-user pollMs=15 maxSeconds=165'
      '2026-12-22 11:39:19.474 DETECTED via WTSGetChildSessionId id=8 user= keyExistedBefore=False'
      '2026-12-22 11:39:19.476 PROTECT start session=8 source=WTSGetChildSessionId baseRc=0 baseDisp=created'
      '2026-12-22 11:39:19.476   KEY RunStuffHasBeenRun rc=0 disp=created'
      '2026-12-22 11:39:19.476   KEY StartupHasBeenRun rc=0 disp=created'
      '2026-12-22 11:39:19.477   KEY LogonSoundHasBeenPlayed rc=0 disp=created'
      '2026-12-22 11:39:21.193 EXPLORER_SEEN session=8'
      '2026-12-22 11:39:32.552 WATCH stop file detected, exiting'
      '2026-12-22 11:39:32.553 WATCH finished protectedCount=1'
    ) -join "`r`n"
    [IO.File]::AppendAllText(
      $path,
      $newLog + "`r`n",
      (New-Object Text.UTF8Encoding($false))
    )
    $evidence = Read-GuardEvidence -Path $path -Offset $offset
    Assert-True ([bool]$evidence.available) 'Guard log should be readable'
    Assert-Equal $evidence.detectedSession 8 'Detected session should be parsed'
    Assert-True ([bool]$evidence.protectionStarted) 'Protection start should be parsed'
    Assert-Equal $evidence.protectedSession 8 'Protected session should be parsed'
    Assert-True ([bool]$evidence.explorerSeen) 'Explorer seen should be parsed'
    Assert-Equal $evidence.explorerSession 8 'Explorer session should be parsed'
    Assert-Equal $evidence.protectedCount 1 'Protected count should be parsed'
    Assert-True ($evidence.events.Count -ge 8) 'Key guard events should be retained'
    Assert-True (($evidence.events -join "`n") -notmatch 'id=7') 'Old log content before offset must be ignored'

    $endOffset = [long](Get-Item -LiteralPath $path).Length
    $emptyEvidence = Read-GuardEvidence -Path $path -Offset $endOffset
    Assert-Equal $emptyEvidence.detectedSession $null 'No events should be parsed at end offset'
    Assert-Equal $emptyEvidence.events.Count 0 'End offset should yield no events'
  }

  Invoke-TestCase 'Restore success clears recovery file' {
    $path = Join-Path $tempRoot 'restore-success.json'
    $script:MockRestoreCalls.Clear()
    $script:MockFailTasks.Clear()
    Write-RecoveryRecord -Items @([ordered]@{
      TaskPath = '\Fixture\'
      TaskName = 'Good'
      SuspendedAt = '2026-12-22T10:00:00.0000000+08:00'
    }) -Path $path
    $captured = Invoke-WithCapturedConsole {
      Invoke-RestoreWithRetriesSafe -Path $path -Attempts 2 -DelayMs 1
    }
    $result = $captured.Value
    Assert-True ([bool]$result.ok) 'Restore should succeed'
    Assert-Equal $result.attempts 1 'Success should stop after one attempt'
    Assert-Equal @($result.restored).Count 1 'One task should be restored'
    Assert-Equal @($result.remaining).Count 0 'No tasks should remain'
    Assert-Equal $script:MockRestoreCalls.Count 1 'Enable-ScheduledTask should be called once'
    Assert-True (-not (Test-Path -LiteralPath $path)) 'Recovery file should be removed'
    Assert-Equal (Get-TempFiles -Directory $tempRoot).Count 0 'No temporary files should remain'
  }

  Invoke-TestCase 'Partial restore retries failures and preserves metadata' {
    $path = Join-Path $tempRoot 'restore-partial.json'
    $script:MockRestoreCalls.Clear()
    $script:MockFailTasks = @{ Bad = $true }
    $items = @(
      [ordered]@{
        TaskPath = '\Fixture\'
        TaskName = 'Good'
        SuspendedAt = '2026-12-22T10:00:00.0000000+08:00'
        RunLevel = 'Limited'
        Delay = 'PT3S'
      },
      [ordered]@{
        TaskPath = '\Fixture\'
        TaskName = 'Bad'
        SuspendedAt = '2026-12-22T10:00:01.0000000+08:00'
        RunLevel = 'Limited'
        Delay = 'PT1M'
        UserId = 'fixture-user'
      }
    )
    Write-RecoveryRecord -Items $items -Path $path
    $captured = Invoke-WithCapturedConsole {
      Invoke-RestoreWithRetriesSafe -Path $path -Attempts 2 -DelayMs 1
    }
    $result = $captured.Value
    Assert-True (-not [bool]$result.ok) 'Partial restore should report failure'
    Assert-Equal $result.attempts 2 'Configured retries should run'
    Assert-Equal @($result.restored).Count 1 'Restored task should be reported once'
    Assert-Equal @($result.failed).Count 1 'Final failed task should be reported'
    Assert-Equal @($result.remaining).Count 1 'Remaining task should be reported'
    Assert-Equal $script:MockRestoreCalls.Count 3 'Good is restored once and Bad is retried twice'
    Assert-True (@($script:MockRestoreCalls -match '\|Bad$').Count -eq 2) 'Bad task should be retried'
    Assert-True (Test-Path -LiteralPath $path) 'Failed recovery file must be retained'
    $raw = [IO.File]::ReadAllText($path, [Text.Encoding]::UTF8).Trim()
    Assert-True ($raw.StartsWith('[') -and $raw.EndsWith(']')) 'Remaining file must stay a JSON array'
    $remaining = @($raw | ConvertFrom-Json)
    Assert-Equal $remaining.Count 1 'Only failed task should remain in file'
    Assert-Equal $remaining[0].TaskName 'Bad' 'Failed task name should be retained'
    Assert-Equal $remaining[0].RunLevel 'Limited' 'RunLevel metadata should be retained'
    Assert-Equal $remaining[0].Delay 'PT1M' 'Delay metadata should be retained'
    Assert-Equal $remaining[0].UserId 'fixture-user' 'User metadata should be retained'
    Assert-Equal $remaining[0].RestoreAttempts 2 'Retry count should be persisted'
    Assert-True ([string]$remaining[0].LastRestoreError -match 'simulated') 'Last error should be persisted'
    Assert-Equal (Get-TempFiles -Directory $tempRoot).Count 0 'No temporary files should remain'
  }

  Invoke-TestCase 'Malformed recovery file fails without modification' {
    $path = Join-Path $tempRoot 'restore-malformed.json'
    $script:MockRestoreCalls.Clear()
    $script:MockFailTasks.Clear()
    [IO.File]::WriteAllText(
      $path,
      '{not-json',
      (New-Object Text.UTF8Encoding($false))
    )
    $captured = Invoke-WithCapturedConsole {
      Invoke-RestoreWithRetriesSafe -Path $path -Attempts 3 -DelayMs 1
    }
    $result = $captured.Value
    Assert-True (-not [bool]$result.ok) 'Malformed file should fail'
    Assert-Equal $result.attempts 3 'Malformed file should be retried'
    Assert-Equal $script:MockRestoreCalls.Count 0 'Malformed file must not call task cmdlets'
    Assert-Equal ([IO.File]::ReadAllText($path, [Text.Encoding]::UTF8)) '{not-json' 'Malformed file must be preserved'
    Assert-True ($captured.Stderr -match 'parse failed') 'Parse failure should be reported'
  }

  Invoke-TestCase 'Main channel DryRun writes audit and last summary' {
    $directory = Join-Path $tempRoot 'dry-main'
    $run = Invoke-CleanAnodeScript -Arguments @('-DryRun', '-StateDir', $directory, '-Channel', 'main')
    Assert-Equal $run.ExitCode 0 "DryRun failed: $($run.Stderr)"
    $match = [regex]::Match(
      $run.Stdout,
      '(?m)^DISCOVERED_SUSPENDABLE=(\d+) SKIPPED=(\d+)\r?$'
    )
    Assert-True $match.Success 'Legacy discovery summary line should exist'
    $suspendableCount = [int]$match.Groups[1].Value
    $skippedCount = [int]$match.Groups[2].Value
    Assert-True ($run.Stdout -notmatch '(?m)^STARTED |^SEAT_READY |^LAUNCH_RESULT=') 'DryRun must not launch'

    $auditPath = Join-Path $directory 'clean-anode-audit.log'
    $lastPath = Join-Path $directory 'clean-anode-last.json'
    Assert-True (Test-Path -LiteralPath $auditPath) 'Main audit log should exist'
    Assert-True (Test-Path -LiteralPath $lastPath) 'Main last summary should exist'
    Assert-Equal @(Get-ChildItem -LiteralPath $directory -Name | Sort-Object) @(
      'clean-anode-audit.log',
      'clean-anode-last.json'
    ) 'Main DryRun should create only audit files'

    $auditRecords = @(
      Get-Content -LiteralPath $auditPath -Encoding UTF8 |
        Where-Object { -not [string]::IsNullOrWhiteSpace($_) } |
        ForEach-Object { $_ | ConvertFrom-Json }
    )
    Assert-True ($auditRecords.Count -ge 3) 'Audit should contain structured events'
    Assert-Equal @($auditRecords | Where-Object { $_.event -eq 'run_started' }).Count 1 'run_started should be logged once'
    Assert-Equal @($auditRecords | Where-Object { $_.event -eq 'tasks_discovered' }).Count 1 'tasks_discovered should be logged once'
    Assert-Equal @($auditRecords | Where-Object { $_.event -eq 'run_finished' }).Count 1 'run_finished should be logged once'

    $last = Get-Content -LiteralPath $lastPath -Raw -Encoding UTF8 | ConvertFrom-Json
    Assert-True ([bool]$last.dryRun) 'dryRun flag should be true'
    Assert-Equal $last.phase 'dry-run' 'DryRun phase should be recorded'
    Assert-Equal $last.channel 'main' 'Channel should be main'
    Assert-Equal $last.safeChannel 'main' 'Safe channel should be main'
    Assert-Equal $last.discovered.suspendableCount $suspendableCount 'Suspendable count should match stdout'
    Assert-Equal $last.discovered.skippedCount $skippedCount 'Skipped count should match stdout'
    Assert-True (-not [bool]$last.guardEvidence.started) 'DryRun must not start guard'
    Assert-True (-not [bool]$last.recoveryPending) 'Clean DryRun has no pending recovery'
    Assert-True ($last.startedAt -and $last.finishedAt) 'Start and finish times should be present'
    Assert-True ($last.recoveryFile -like '*\suspended-logon-tasks.json') 'Main recovery filename should remain compatible'
    Assert-True ($last.guardLog -like '*\startup-guard.log') 'Main guard log filename should remain compatible'
    Assert-True ($last.stopFile -like '*\startup-guard.stop') 'Main stop filename should remain compatible'
    Assert-True ($last.auditLog -like '*\clean-anode-audit.log') 'Main audit filename should remain compatible'
    Assert-True ($last.lastSummaryFile -like '*\clean-anode-last.json') 'Main summary filename should remain compatible'

    $skippedRecords = @(
      $auditRecords |
        Where-Object { $_.event -eq 'tasks_discovered' } |
        ForEach-Object { $_.data.skipped }
    )
    Assert-Equal @($skippedRecords).Count $skippedCount 'Audit event should include skipped tasks'
    foreach ($task in @($last.skipped)) {
      Assert-True ($task.taskName -or $task.taskPath) 'Skipped task identity should be recorded'
      Assert-True ($task.reason -in @(
        'requires-admin-runlevel-highest',
        'not-user-writable',
        'excluded',
        'disable-failed'
      )) "Unexpected skipped reason: $($task.reason)"
      Assert-True ($null -ne $task.runLevel) 'Skipped task RunLevel should be recorded'
      Assert-True ($null -ne $task.delay) 'Skipped task delay should be recorded'
    }
    foreach ($task in @($last.suspendable)) {
      Assert-Equal $task.reason 'eligible' 'Suspendable eligibility should be explicit'
      Assert-True ($task.taskName -or $task.taskPath) 'Suspendable task identity should be recorded'
      Assert-True ($null -ne $task.delay) 'Suspendable task delay should be recorded'
    }
  }

  Invoke-TestCase 'DryRun reports pending recovery without modifying it' {
    $directory = Join-Path $tempRoot 'dry-pending'
    New-Item -ItemType Directory -Path $directory -Force | Out-Null
    $recoveryPath = Join-Path $directory 'suspended-logon-tasks.json'
    $fixture = '[{"TaskPath":"\\Fixture\\","TaskName":"PendingTask","SuspendedAt":"2026-12-22T10:00:00.0000000+08:00","RunLevel":"Limited","Delay":"PT3S"}]'
    [IO.File]::WriteAllText($recoveryPath, $fixture, (New-Object Text.UTF8Encoding($false)))
    $before = [IO.File]::ReadAllBytes($recoveryPath)
    $run = Invoke-CleanAnodeScript -Arguments @('-DryRun', '-StateDir', $directory, '-Channel', 'main')
    Assert-Equal $run.ExitCode 0 "DryRun failed: $($run.Stderr)"
    Assert-True ($run.Stdout -match ('(?m)^RECOVERY_PENDING ' + [regex]::Escape($recoveryPath))) 'Pending recovery should be reported'
    $after = [IO.File]::ReadAllBytes($recoveryPath)
    Assert-Equal $after.Length $before.Length 'Pending recovery size must not change'
    Assert-Equal ([Convert]::ToBase64String($after)) ([Convert]::ToBase64String($before)) 'Pending recovery bytes must not change'
    $last = Get-Content -LiteralPath (Join-Path $directory 'clean-anode-last.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    Assert-True ([bool]$last.recoveryPending) 'Summary should mark recovery pending'
    Assert-Equal $last.restore.startup $null 'DryRun must not attempt startup restore'
    Assert-Equal $last.restore.final $null 'DryRun must not attempt final restore'
    $records = @(
      Get-Content -LiteralPath (Join-Path $directory 'clean-anode-audit.log') -Encoding UTF8 |
        Where-Object { -not [string]::IsNullOrWhiteSpace($_) } |
        ForEach-Object { $_ | ConvertFrom-Json }
    )
    Assert-True (@($records | Where-Object { $_.event -eq 'recovery_pending' }).Count -eq 1) 'Audit should log recovery_pending'
  }

  Invoke-TestCase 'Repeated DryRun appends audit and atomically replaces last summary' {
    $directory = Join-Path $tempRoot 'dry-repeat'
    $first = Invoke-CleanAnodeScript -Arguments @('-DryRun', '-StateDir', $directory, '-Channel', 'main')
    Assert-Equal $first.ExitCode 0 "First DryRun failed: $($first.Stderr)"
    $lastPath = Join-Path $directory 'clean-anode-last.json'
    $firstLast = Get-Content -LiteralPath $lastPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $second = Invoke-CleanAnodeScript -Arguments @('-DryRun', '-StateDir', $directory, '-Channel', 'main')
    Assert-Equal $second.ExitCode 0 "Second DryRun failed: $($second.Stderr)"
    $secondLast = Get-Content -LiteralPath $lastPath -Raw -Encoding UTF8 | ConvertFrom-Json
    Assert-True ($secondLast.runId -ne $firstLast.runId) 'Last summary should advance to the second run'
    Assert-Equal (Get-TempFiles -Directory $directory).Count 0 'Atomic replace should leave no temporary files'
    $records = @(
      Get-Content -LiteralPath (Join-Path $directory 'clean-anode-audit.log') -Encoding UTF8 |
        Where-Object { -not [string]::IsNullOrWhiteSpace($_) } |
        ForEach-Object { $_ | ConvertFrom-Json }
    )
    Assert-Equal @($records | Where-Object { $_.event -eq 'run_started' }).Count 2 'Audit should retain both runs'
    Assert-Equal @($records | Where-Object { $_.event -eq 'run_finished' }).Count 2 'Both runs should have finish events'
  }

  Invoke-TestCase 'Non-main channels isolate every state file' {
    $directory = Join-Path $tempRoot 'channel-isolation'
    New-Item -ItemType Directory -Path $directory -Force | Out-Null
    $mainRecovery = Join-Path $directory 'suspended-logon-tasks.json'
    $mainFixture = '[{"TaskPath":"\\Main\\","TaskName":"Untouched"}]'
    [IO.File]::WriteAllText($mainRecovery, $mainFixture, (New-Object Text.UTF8Encoding($false)))
    $mainBefore = [IO.File]::ReadAllBytes($mainRecovery)

    $run = Invoke-CleanAnodeScript -Arguments @(
      '-DryRun',
      '-StateDir', $directory,
      '-Channel', 'alpha/beta:01'
    )
    Assert-Equal $run.ExitCode 0 "Non-main DryRun failed: $($run.Stderr)"
    $names = @(Get-ChildItem -LiteralPath $directory -Name | Sort-Object)
      $channelToken = Get-SafeChannelToken -Value 'alpha/beta:01'
      Assert-True ($names -contains "clean-anode-audit-$channelToken.log") 'Non-main audit should use suffix'
      Assert-True ($names -contains "clean-anode-last-$channelToken.json") 'Non-main summary should use suffix'
    Assert-True ($names -notcontains 'clean-anode-audit.log') 'Non-main run must not write main audit'
    Assert-True ($names -notcontains 'clean-anode-last.json') 'Non-main run must not write main summary'
      Assert-Equal @(Get-ChildItem -LiteralPath $directory -Name -Filter "*$channelToken*").Count 2 'Only channel audit files should exist'
    $mainAfter = [IO.File]::ReadAllBytes($mainRecovery)
    Assert-Equal ([Convert]::ToBase64String($mainAfter)) ([Convert]::ToBase64String($mainBefore)) 'Main recovery file must stay untouched'

    $last = Get-Content -LiteralPath (
        Join-Path $directory "clean-anode-last-$channelToken.json"
    ) -Raw -Encoding UTF8 | ConvertFrom-Json
    Assert-Equal $last.channel 'alpha/beta:01' 'Original channel should be preserved'
      Assert-Equal $last.safeChannel $channelToken 'Encoded channel should be recorded'
      Assert-True ($last.recoveryFile -like "*\suspended-logon-tasks-$channelToken.json") 'Recovery path should be channel-isolated'
      Assert-True ($last.guardLog -like "*\startup-guard-$channelToken.log") 'Guard log path should be channel-isolated'
      Assert-True ($last.stopFile -like "*\startup-guard-$channelToken.stop") 'Stop path should be channel-isolated'
      Assert-True ($last.auditLog -like "*\clean-anode-audit-$channelToken.log") 'Audit path should be channel-isolated'
      Assert-True ($last.lastSummaryFile -like "*\clean-anode-last-$channelToken.json") 'Summary path should be channel-isolated'
    Assert-True (-not [bool]$last.recoveryPending) 'Main recovery file must not affect non-main channel'
  }

  Invoke-TestCase 'RestoreOnly surfaces parse failure and writes audit' {
    $directory = Join-Path $tempRoot 'restore-only-failure'
    New-Item -ItemType Directory -Path $directory -Force | Out-Null
    $recoveryPath = Join-Path $directory 'suspended-logon-tasks-audit-failure.json'
    [IO.File]::WriteAllText($recoveryPath, '{not-json', (New-Object Text.UTF8Encoding($false)))
    $run = Invoke-CleanAnodeScript -Arguments @(
      '-RestoreOnly',
      '-StateDir', $directory,
      '-Channel', 'audit-failure'
    )
    Assert-Equal $run.ExitCode 2 'Malformed recovery should return exit code 2'
    Assert-True ($run.Stderr -match 'GUARD_AUDIT_WARNING') 'Exit diagnostics should contain an explicit warning'
    Assert-True ($run.Stderr -match 'Recovery of suspended logon tasks did not complete') 'Warning should explain recovery failure'
    Assert-True ($run.Stdout -notmatch 'STARTED |SEAT_READY |LAUNCH_RESULT=') 'RestoreOnly must never launch Anode'
    Assert-Equal ([IO.File]::ReadAllText($recoveryPath, [Text.Encoding]::UTF8)) '{not-json' 'Malformed recovery file must remain intact'

    $lastPath = Join-Path $directory 'clean-anode-last-audit-failure.json'
    $auditPath = Join-Path $directory 'clean-anode-audit-audit-failure.log'
    Assert-True (Test-Path -LiteralPath $lastPath) 'RestoreOnly last summary should exist'
    Assert-True (Test-Path -LiteralPath $auditPath) 'RestoreOnly audit log should exist'
    $last = Get-Content -LiteralPath $lastPath -Raw -Encoding UTF8 | ConvertFrom-Json
    Assert-True ([bool]$last.restoreOnly) 'restoreOnly flag should be true'
    Assert-Equal $last.phase 'restore-failed' 'RestoreOnly should record failed phase'
    Assert-True (-not [bool]$last.restore.startup.ok) 'Restore start result should be failed'
    Assert-Equal $last.restore.startup.attempts 3 'Startup restore should record three attempts'
    Assert-True ([bool]$last.recoveryPending) 'Pending recovery should remain true'
    Assert-True ([string]$last.restoreWarning -match 'did not complete') 'Restore warning should be persisted'
    Assert-True (@($last.warnings).Count -ge 1) 'Warnings array should be populated'
    Assert-Equal $last.guardPid $null 'RestoreOnly must not start guard'
    Assert-Equal $last.anodePid $null 'RestoreOnly must not start Anode'

    $records = @(
      Get-Content -LiteralPath $auditPath -Encoding UTF8 |
        Where-Object { -not [string]::IsNullOrWhiteSpace($_) } |
        ForEach-Object { $_ | ConvertFrom-Json }
    )
    Assert-Equal @($records | Where-Object { $_.event -eq 'recovery_failed' }).Count 1 'recovery_failed should be logged'
    Assert-Equal @($records | Where-Object { $_.event -eq 'run_finished' }).Count 1 'run_finished should be logged'
    Assert-Equal @($records | Where-Object { $_.event -eq 'guard_started' }).Count 0 'Guard must not be started'
    Assert-Equal @($records | Where-Object { $_.event -eq 'anode_started' }).Count 0 'Anode must not be started'
  }
}
finally {
  if (-not $KeepTemp -and (Test-Path -LiteralPath $tempRoot)) {
    $fullTemp = [IO.Path]::GetFullPath($tempRoot)
    $tempBase = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\') + '\'
    $leaf = [IO.Path]::GetFileName($fullTemp)
    if (
      $fullTemp.StartsWith($tempBase, [StringComparison]::OrdinalIgnoreCase) -and
      $leaf.StartsWith('cu-guard-tests-', [StringComparison]::OrdinalIgnoreCase)
    ) {
      [IO.Directory]::Delete($fullTemp, $true)
    }
    else {
      Write-Output ("WARNING: refusing to delete unexpected temp path " + $fullTemp)
    }
  }
  elseif ($KeepTemp) {
    Write-Output ("KEEP_TEMP=" + $tempRoot)
  }
}

Write-Output ("SUMMARY passed=" + $script:Passed + " failed=" + $script:Failed)
if ($script:Failed -gt 0) { exit 1 }
exit 0
