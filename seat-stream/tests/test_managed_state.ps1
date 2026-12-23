$ErrorActionPreference = 'Stop'

$scripts = @(
  (Join-Path $PSScriptRoot '..\Start-SeatFloatView.ps1'),
  (Join-Path $PSScriptRoot '..\Start-SeatStream.ps1')
)
$tempRoot = [IO.Path]::GetTempPath()
$testDir = Join-Path $tempRoot ('cu-managed-state-test-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $testDir -Force | Out-Null
$statePath = Join-Path $testDir 'state.json'

try {
  $current = Get-Process -Id $PID
  foreach ($scriptPath in $scripts) {
    $tokens = $null
    $errors = $null
    $ast = [System.Management.Automation.Language.Parser]::ParseFile(
      $scriptPath,
      [ref]$tokens,
      [ref]$errors
    )
    if ($errors.Count -ne 0) {
      throw "Parse failed for $scriptPath : $($errors[0].Message)"
    }
    $functionAst = $ast.FindAll(
      { param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Get-LiveManagedState' },
      $true
    ) | Select-Object -First 1
    if ($null -eq $functionAst) {
      throw "Get-LiveManagedState missing from $scriptPath"
    }
    Invoke-Expression $functionAst.Extent.Text
    $safeChannelAst = $ast.FindAll(
      { param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'ConvertTo-SafeChannel' },
      $true
    ) | Select-Object -First 1
    if ($null -eq $safeChannelAst) {
      throw "ConvertTo-SafeChannel missing from $scriptPath"
    }
    Invoke-Expression $safeChannelAst.Extent.Text
    $encodedChannel = ConvertTo-SafeChannel -Channel 'A b/c'
    if ((ConvertTo-SafeChannel -Channel '') -ne 'main' -or $encodedChannel -notmatch '^A_b_c--[0-9a-f]{16}$') {
      throw "Channel sanitization mismatch for $scriptPath"
    }
    $reuseFunctionAst = $ast.FindAll(
      { param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Get-SeatStreamReuseError' },
      $true
    ) | Select-Object -First 1
    if ($null -ne $reuseFunctionAst) {
      Invoke-Expression $reuseFunctionAst.Extent.Text
      $screenExisting = [PSCustomObject]@{ port = 18920; source = 'screen'; sessionId = 8 }
      $desktopExisting = [PSCustomObject]@{ port = 18920; source = 'desktop'; sessionId = 8 }
      $readyStatus = [PSCustomObject]@{ state = 'ready'; session = 8 }
      $cases = @(
        @{ Name = 'compatible anode'; Existing = $screenExisting; Port = 18920; Mode = 'anode'; Status = $readyStatus; Expect = $null },
        @{ Name = 'compatible desktop'; Existing = $desktopExisting; Port = 18920; Mode = 'desktop'; Status = $null; Expect = $null },
        @{ Name = 'port mismatch'; Existing = $screenExisting; Port = 18921; Mode = 'anode'; Status = $readyStatus; Expect = 'port 18920 does not match requested port 18921' },
        @{ Name = 'anode source mismatch'; Existing = $desktopExisting; Port = 18920; Mode = 'anode'; Status = $readyStatus; Expect = "source 'desktop'" },
        @{ Name = 'desktop source mismatch'; Existing = $screenExisting; Port = 18920; Mode = 'desktop'; Status = $null; Expect = "source 'screen'" },
        @{ Name = 'anode not ready'; Existing = $screenExisting; Port = 18920; Mode = 'anode'; Status = [PSCustomObject]@{ state = 'starting'; session = 8 }; Expect = "state is 'starting'" },
        @{ Name = 'anode session mismatch'; Existing = $screenExisting; Port = 18920; Mode = 'anode'; Status = [PSCustomObject]@{ state = 'ready'; session = 9 }; Expect = 'session 9 does not match existing SeatStream session 8' },
        @{ Name = 'missing anode status'; Existing = $screenExisting; Port = 18920; Mode = 'anode'; Status = $null; Expect = 'current Anode status was unavailable' }
      )
      foreach ($case in $cases) {
        $reason = Get-SeatStreamReuseError -Existing $case.Existing -RequestedPort $case.Port -RequestedMode $case.Mode -AnodeStatus $case.Status
        if ($null -eq $case.Expect) {
          if ($null -ne $reason) { throw "Unexpected reuse rejection for $($case.Name): $reason" }
        } elseif ($null -eq $reason -or $reason -notlike "*$($case.Expect)*") {
          throw "Reuse validation mismatch for $($case.Name): $reason"
        }
      }
    }
    $mutexFunctionAst = $ast.FindAll(
      { param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Test-ManagedMutex' },
      $true
    ) | Select-Object -First 1
    if ($null -ne $mutexFunctionAst) {
      Invoke-Expression $mutexFunctionAst.Extent.Text
      $mutexName = 'Local\CuManagedStateTest_' + [guid]::NewGuid().ToString('N')
      $created = $false
      $testMutex = New-Object Threading.Mutex($true, $mutexName, [ref]$created)
      try {
        if (-not (Test-ManagedMutex -Name $mutexName)) {
          throw "Live mutex was not detected for $scriptPath"
        }
      } finally {
        $testMutex.Dispose()
      }
      if (Test-ManagedMutex -Name $mutexName) {
        throw "Released mutex was still reported live for $scriptPath"
      }
    }
    $startMutexFunctionAst = $ast.FindAll(
      { param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Enter-StartMutex' },
      $true
    ) | Select-Object -First 1
    if ($null -ne $startMutexFunctionAst) {
      Invoke-Expression $startMutexFunctionAst.Extent.Text
      $startMutexName = 'Local\CuManagedStateStartTest_' + [guid]::NewGuid().ToString('N')
      $startMutex = Enter-StartMutex -Name $startMutexName -TimeoutSeconds 1
      $probeMutex = New-Object Threading.Mutex($false, $startMutexName)
      try {
        $blockedScript = "try { `$m=[Threading.Mutex]::OpenExisting('$startMutexName'); if (`$m.WaitOne(150)) { exit 2 } else { exit 0 } } catch { exit 3 }"
        & powershell.exe -NoProfile -NonInteractive -Command $blockedScript
        if ($LASTEXITCODE -ne 0) {
          throw "Start mutex did not exclude a concurrent starter for $scriptPath"
        }
        $startMutex.ReleaseMutex()
        $startMutex.Dispose()
        $startMutex = $null
        $acquiredScript = "try { `$m=[Threading.Mutex]::OpenExisting('$startMutexName'); if (`$m.WaitOne(1000)) { exit 0 } else { exit 2 } } catch { exit 3 }"
        & powershell.exe -NoProfile -NonInteractive -Command $acquiredScript
        if ($LASTEXITCODE -ne 0) {
          throw "Start mutex was not released by its owner for $scriptPath"
        }
      } finally {
        if ($null -ne $startMutex) {
          try { $startMutex.ReleaseMutex() } catch {}
          $startMutex.Dispose()
        }
        $probeMutex.Dispose()
      }
    }

    [IO.File]::WriteAllText(
      $statePath,
      ('{"pid":' + $current.Id + '}'),
      (New-Object Text.UTF8Encoding($false))
    )
    $live = Get-LiveManagedState -Path $statePath -ExpectedProcessName $current.ProcessName -ExpectedExecutablePath $current.Path
    if ($null -eq $live -or $live.Info.pid -ne $current.Id) {
      throw "Live expected process was not detected for $scriptPath"
    }
    $wrongExe = Get-LiveManagedState -Path $statePath -ExpectedProcessName $current.ProcessName -ExpectedExecutablePath (Join-Path $testDir 'wrong.exe')
    if ($null -ne $wrongExe) {
      throw "Executable path mismatch was accepted for $scriptPath"
    }
    $startedState = '{"pid":' + $current.Id + ',"startedAt":"' + $current.StartTime.ToString('o') + '"}'
    [IO.File]::WriteAllText($statePath, $startedState, (New-Object Text.UTF8Encoding($false)))
    $liveStarted = Get-LiveManagedState -Path $statePath -ExpectedProcessName $current.ProcessName -ExpectedExecutablePath $current.Path
    if ($null -eq $liveStarted) {
      throw "Matching process start time was rejected for $scriptPath"
    }
    $staleStartedState = '{"pid":' + $current.Id + ',"startedAt":"' + $current.StartTime.AddMinutes(-5).ToString('o') + '"}'
    [IO.File]::WriteAllText($statePath, $staleStartedState, (New-Object Text.UTF8Encoding($false)))
    $wrongStart = Get-LiveManagedState -Path $statePath -ExpectedProcessName $current.ProcessName -ExpectedExecutablePath $current.Path
    if ($null -ne $wrongStart) {
      throw "Process start time mismatch was accepted for $scriptPath"
    }
    $wrongName = Get-LiveManagedState -Path $statePath -ExpectedProcessName 'DefinitelyNotCurrentProcess' -ExpectedExecutablePath $current.Path
    if ($null -ne $wrongName) {
      throw "Process name mismatch was accepted for $scriptPath"
    }
    [IO.File]::WriteAllText(
      $statePath,
      '{"pid":0}',
      (New-Object Text.UTF8Encoding($false))
    )
    $invalid = Get-LiveManagedState -Path $statePath -ExpectedProcessName $current.ProcessName -ExpectedExecutablePath $current.Path
    if ($null -ne $invalid) {
      throw "Invalid pid was accepted for $scriptPath"
    }
  }
  Write-Output 'MANAGED_STATE_TEST_OK scripts=2'
}
finally {
  $resolvedRoot = [IO.Path]::GetFullPath($tempRoot)
  $resolvedTest = [IO.Path]::GetFullPath($testDir)
  if ($resolvedTest.StartsWith($resolvedRoot, [StringComparison]::OrdinalIgnoreCase)) {
    Remove-Item -LiteralPath $resolvedTest -Recurse -Force -ErrorAction SilentlyContinue
  }
}
