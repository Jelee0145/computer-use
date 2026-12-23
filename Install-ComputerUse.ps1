param(
  [switch]$Preflight,
  [switch]$CheckOnly,
  [switch]$ForceBuild,
  [switch]$SkipAnodeBuild,
  [switch]$SkipAnodeSelfTest,
  [switch]$RunTests,
  [switch]$AsJson,
  [string]$Root = $PSScriptRoot,
  [string]$AnodeExe = '',
  [string]$PythonExe = '',
  [string]$DotNetExe = '',
  [string]$AnodeSourceDir = ''
)

$ErrorActionPreference = 'Stop'
if ($Preflight -and $CheckOnly) {
  throw '-Preflight and -CheckOnly are mutually exclusive.'
}
$checkMode = [bool]($Preflight -or $CheckOnly)
if ($AsJson -and -not $checkMode) {
  throw '-AsJson is only valid with -Preflight or -CheckOnly.'
}

$rootPath = [IO.Path]::GetFullPath($Root)
if (-not (Test-Path -LiteralPath $rootPath -PathType Container)) {
  throw "Project root not found: $rootPath"
}
$anodeTarget = [IO.Path]::GetFullPath((Join-Path $rootPath 'work\anode-portable\app\anode.exe'))
$anodeRequestedPath = if ([string]::IsNullOrWhiteSpace($AnodeExe)) {
  $anodeTarget
}
else {
  [IO.Path]::GetFullPath($AnodeExe)
}

function Invoke-CapturedProcess {
  param(
    [string]$FilePath,
    [string[]]$Arguments = @(),
    [int]$TimeoutMs = 15000
  )
  $psi = New-Object System.Diagnostics.ProcessStartInfo
  $psi.FileName = $FilePath
  $psi.Arguments = (@($Arguments) -join ' ')
  $psi.UseShellExecute = $false
  $psi.CreateNoWindow = $true
  $psi.RedirectStandardOutput = $true
  $psi.RedirectStandardError = $true
  try {
    $process = [System.Diagnostics.Process]::Start($psi)
  }
  catch {
    return [pscustomobject]@{
      ExitCode = -1
      StdOut = ''
      StdErr = $_.Exception.Message
      TimedOut = $false
    }
  }
  $outTask = $process.StandardOutput.ReadToEndAsync()
  $errTask = $process.StandardError.ReadToEndAsync()
  $timedOut = $false
  if (-not $process.WaitForExit($TimeoutMs)) {
    $timedOut = $true
    try { $process.Kill() } catch {}
    try { [void]$process.WaitForExit(5000) } catch {}
  }
  $stdout = ''
  $stderr = ''
  if ($outTask.Wait(5000)) {
    try { $stdout = $outTask.Result } catch {}
  }
  if ($errTask.Wait(5000)) {
    try { $stderr = $errTask.Result } catch {}
  }
  $exitCode = if ($timedOut) { -2 } elseif ($process.HasExited) { $process.ExitCode } else { -3 }
  $process.Dispose()
  return [pscustomobject]@{
    ExitCode = $exitCode
    StdOut = [string]$stdout
    StdErr = [string]$stderr
    TimedOut = $timedOut
  }
}

function Get-CommandPath {
  param([string]$Name)
  $command = Get-Command $Name -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($null -eq $command) { return '' }
  if (-not [string]::IsNullOrWhiteSpace([string]$command.Source)) { return [string]$command.Source }
  return [string]$command.Definition
}

function Test-PythonCandidate {
  param([string]$Path, [string]$Source)
  if ([string]::IsNullOrWhiteSpace($Path) -or -not (Test-Path -LiteralPath $Path -PathType Leaf)) {
    return [pscustomobject]@{
      Ok = $false
      Path = $Path
      Version = ''
      Source = $Source
      Error = "not found: $Path"
      ExactSupported = $false
    }
  }
  $resolved = (Resolve-Path -LiteralPath $Path).Path
  $probe = Invoke-CapturedProcess -FilePath $resolved -Arguments @('--version') -TimeoutMs 5000
  $text = ($probe.StdOut + ' ' + $probe.StdErr).Trim()
  if ($probe.ExitCode -ne 0 -or $text -notmatch 'Python\s+(\d+\.\d+\.\d+)') {
    return [pscustomobject]@{
      Ok = $false
      Path = $resolved
      Version = ''
      Source = $Source
      Error = "version probe failed (exit $($probe.ExitCode)): $text"
      ExactSupported = $false
    }
  }
  $versionText = $Matches[1]
  $ok = ([version]$versionText -ge [version]'3.12.0')
  return [pscustomobject]@{
    Ok = $ok
    Path = $resolved
    Version = $versionText
    Source = $Source
    Error = if ($ok) { '' } else { "Python 3.12 or newer is required; found $versionText" }
    ExactSupported = ($versionText -like '3.12.*')
  }
}

function Resolve-ComputerUsePython {
  param([string]$Requested)
  if (-not [string]::IsNullOrWhiteSpace($Requested)) {
    $path = $Requested
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
      $found = Get-CommandPath -Name $Requested
      if (-not [string]::IsNullOrWhiteSpace($found)) { $path = $found }
    }
    $result = Test-PythonCandidate -Path $path -Source 'argument'
    $result | Add-Member -NotePropertyName Explicit -NotePropertyValue $true
    return $result
  }

  $candidates = New-Object System.Collections.ArrayList
  if (-not [string]::IsNullOrWhiteSpace($env:COMPUTER_USE_PYTHON)) {
    [void]$candidates.Add(@{ Path = $env:COMPUTER_USE_PYTHON; Source = 'COMPUTER_USE_PYTHON' })
  }
  $pythonCommand = Get-CommandPath -Name 'python'
  if (-not [string]::IsNullOrWhiteSpace($pythonCommand)) {
    [void]$candidates.Add(@{ Path = $pythonCommand; Source = 'PATH' })
  }
  $localPython = Join-Path $env:USERPROFILE '.local\bin\python.exe'
  [void]$candidates.Add(@{ Path = $localPython; Source = 'user-local' })
  $uvCommand = Get-CommandPath -Name 'uv'
  if (-not [string]::IsNullOrWhiteSpace($uvCommand)) {
    $uvFind = Invoke-CapturedProcess -FilePath $uvCommand -Arguments @('python', 'find', '3.12') -TimeoutMs 10000
    $uvPath = $uvFind.StdOut.Trim().Split("`n")[0].Trim()
    if ($uvFind.ExitCode -eq 0 -and -not [string]::IsNullOrWhiteSpace($uvPath)) {
      [void]$candidates.Add(@{ Path = $uvPath; Source = 'uv' })
    }
  }

  $seen = @{}
  $lastError = 'No Python interpreter was found.'
  foreach ($candidate in $candidates) {
    $key = ([string]$candidate.Path).ToLowerInvariant()
    if ([string]::IsNullOrWhiteSpace($key) -or $seen.ContainsKey($key)) { continue }
    $seen[$key] = $true
    $tested = Test-PythonCandidate -Path $candidate.Path -Source $candidate.Source
    if ($tested.Ok) {
      $tested | Add-Member -NotePropertyName Explicit -NotePropertyValue $false
      return $tested
    }
    $lastError = $tested.Error
  }
  return [pscustomobject]@{
    Ok = $false
    Path = ''
    Version = ''
    Source = ''
    Error = $lastError
    ExactSupported = $false
    Explicit = $false
  }
}

function Resolve-ComputerUseDotNet {
  param([string]$Requested)
  if (-not [string]::IsNullOrWhiteSpace($Requested)) {
    $path = $Requested
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
      $found = Get-CommandPath -Name $Requested
      if (-not [string]::IsNullOrWhiteSpace($found)) { $path = $found }
    }
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
      return [pscustomobject]@{ Ok = $false; Path = ''; Version = ''; Error = "not found: $Requested" }
    }
    $probe = Invoke-CapturedProcess -FilePath $path -Arguments @('--version') -TimeoutMs 8000
    $version = ($probe.StdOut + ' ' + $probe.StdErr).Trim()
    if ($probe.ExitCode -eq 0 -and $version -match '^(\d+)\.') {
      if ([int]$Matches[1] -ge 10) {
        return [pscustomobject]@{ Ok = $true; Path = (Resolve-Path -LiteralPath $path).Path; Version = $version; Error = '' }
      }
      return [pscustomobject]@{ Ok = $false; Path = $path; Version = $version; Error = ".NET 10 SDK is required; found $version" }
    }
    return [pscustomobject]@{ Ok = $false; Path = $path; Version = ''; Error = "could not query dotnet version (exit $($probe.ExitCode))" }
  }

  $candidates = New-Object System.Collections.ArrayList
  if (-not [string]::IsNullOrWhiteSpace($env:COMPUTER_USE_DOTNET)) {
    [void]$candidates.Add($env:COMPUTER_USE_DOTNET)
  }
  [void]$candidates.Add((Join-Path $rootPath 'work\dotnet-sdk\dotnet.exe'))
  $dotnetCommand = Get-CommandPath -Name 'dotnet'
  if (-not [string]::IsNullOrWhiteSpace($dotnetCommand)) { [void]$candidates.Add($dotnetCommand) }
  $programDotnet = Join-Path $env:ProgramFiles 'dotnet\dotnet.exe'
  [void]$candidates.Add($programDotnet)

  $seen = @{}
  $versions = New-Object System.Collections.ArrayList
  foreach ($candidate in $candidates) {
    if ([string]::IsNullOrWhiteSpace($candidate) -or -not (Test-Path -LiteralPath $candidate -PathType Leaf)) { continue }
    $resolved = (Resolve-Path -LiteralPath $candidate).Path
    $key = $resolved.ToLowerInvariant()
    if ($seen.ContainsKey($key)) { continue }
    $seen[$key] = $true
    $probe = Invoke-CapturedProcess -FilePath $resolved -Arguments @('--version') -TimeoutMs 8000
    $version = ($probe.StdOut + ' ' + $probe.StdErr).Trim()
    if ($probe.ExitCode -eq 0 -and $version -match '^(\d+)\.') {
      [void]$versions.Add($version)
      if ([int]$Matches[1] -ge 10) {
        return [pscustomobject]@{ Ok = $true; Path = $resolved; Version = $version; Error = '' }
      }
    }
  }
  $foundText = if ($versions.Count -gt 0) { 'found: ' + ($versions -join ', ') } else { 'none found' }
  return [pscustomobject]@{
    Ok = $false
    Path = ''
    Version = ''
    Error = ".NET 10 SDK was not found ($foundText). It is only required to rebuild patched Anode."
  }
}

function Get-WebView2RuntimeVersion {
  $guid = '{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
  $keys = @(
    "HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\$guid",
    "HKLM:\SOFTWARE\Microsoft\EdgeUpdate\Clients\$guid",
    "HKCU:\SOFTWARE\Microsoft\EdgeUpdate\Clients\$guid"
  )
  foreach ($key in $keys) {
    if (-not (Test-Path -LiteralPath $key)) { continue }
    try {
      $value = [string](Get-ItemProperty -LiteralPath $key -Name pv -ErrorAction Stop).pv
      if ($value -and $value -ne '0.0.0.0') { return $value }
    }
    catch {}
  }
  $roots = @()
  if ($env:ProgramFiles -and (Test-Path -LiteralPath $env:ProgramFiles)) {
    $roots += Join-Path $env:ProgramFiles 'Microsoft\EdgeWebView\Application'
  }
  if (${env:ProgramFiles(x86)} -and (Test-Path -LiteralPath ${env:ProgramFiles(x86)})) {
    $roots += Join-Path ${env:ProgramFiles(x86)} 'Microsoft\EdgeWebView\Application'
  }
  foreach ($root in $roots) {
    if (-not (Test-Path -LiteralPath $root -PathType Container)) { continue }
    $versionDirectory = Get-ChildItem -LiteralPath $root -Directory -ErrorAction SilentlyContinue |
      Where-Object { $_.Name -match '^\d+\.\d+\.\d+\.\d+$' } |
      Sort-Object Name -Descending |
      Select-Object -First 1
    if ($null -ne $versionDirectory) { return $versionDirectory.Name }
  }
  return ''
}

function Get-ManagedRuntimeProcesses {
  $targets = @(
    $anodeTarget,
    (Join-Path $rootPath 'seat-stream\SeatStream.exe'),
    (Join-Path $rootPath 'seat-stream\SeatFloatView.exe'),
    (Join-Path $rootPath 'child-session-startup-guard\ChildSessionStartupGuard.exe')
  )
  $found = New-Object System.Collections.ArrayList
  $daemonScript = Join-Path $rootPath 'seat-stream\seat_daemon.py'
  try {
    $processes = Get-CimInstance Win32_Process -ErrorAction Stop
  }
  catch {
    return [pscustomobject]@{ Inspectable = $false; Processes = @(); Error = $_.Exception.Message }
  }
  foreach ($process in $processes) {
    $exe = [string]$process.ExecutablePath
    $commandLine = [string]$process.CommandLine
    $isTarget = $false
    if ($exe) {
      foreach ($target in $targets) {
        if ($exe.Equals($target, [StringComparison]::OrdinalIgnoreCase)) {
          $isTarget = $true
          break
        }
      }
    }
    if (-not $isTarget -and $commandLine) {
      $isProjectDaemon = $commandLine.IndexOf(
        $daemonScript,
        [StringComparison]::OrdinalIgnoreCase
      ) -ge 0
      if ($isProjectDaemon -and $commandLine -match '(?i)seat_daemon\.py\s+serve\b') {
        $isTarget = $true
      }
    }
    if ($isTarget) {
      [void]$found.Add([pscustomobject]@{
        Name = [string]$process.Name
        Pid = [int]$process.ProcessId
        ExecutablePath = $exe
      })
    }
  }
  return [pscustomobject]@{ Inspectable = $true; Processes = @($found); Error = '' }
}

function New-CheckResult {
  param(
    [string]$Name,
    [string]$State,
    [string]$Detail,
    [string]$Fix = ''
  )
  return [pscustomobject]@{
    name = $Name
    state = $State
    detail = $Detail
    fix = $Fix
  }
}

function Test-SourceNewerThanOutput {
  param([string]$OutputPath, [string[]]$Sources)
  if (-not (Test-Path -LiteralPath $OutputPath -PathType Leaf)) { return $true }
  $outputTime = (Get-Item -LiteralPath $OutputPath).LastWriteTimeUtc
  foreach ($source in $Sources) {
    if ((Test-Path -LiteralPath $source -PathType Leaf) -and ((Get-Item -LiteralPath $source).LastWriteTimeUtc -gt $outputTime)) {
      return $true
    }
  }
  return $false
}

function Get-ComputerUseAssessment {
  param(
    [bool]$AllowIncomplete,
    [bool]$PlanBuilds = $true
  )

  $checks = New-Object System.Collections.ArrayList
  $warnings = 0
  $failures = 0
  $anodeRequestedPath = if ([string]::IsNullOrWhiteSpace($AnodeExe)) {
    $anodeTarget
  }
  else {
    [IO.Path]::GetFullPath($AnodeExe)
  }
  $effectiveForceBuild = [bool]$ForceBuild -and $PlanBuilds
  $python = Resolve-ComputerUsePython -Requested $PythonExe
  $dotnet = Resolve-ComputerUseDotNet -Requested $DotNetExe
  $gitCommand = Get-CommandPath -Name 'git'
  $gitAvailable = -not [string]::IsNullOrWhiteSpace($gitCommand)
  $webViewRuntime = Get-WebView2RuntimeVersion
  $running = Get-ManagedRuntimeProcesses

  try {
    $nt = Get-ItemProperty -LiteralPath 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion' -ErrorAction Stop
    $caption = [string]$nt.ProductName
    $displayVersion = [string]$nt.DisplayVersion
    $build = [int]$nt.CurrentBuildNumber
    $edition = [string]$nt.EditionID
  }
  catch {
    $caption = 'unknown'
    $displayVersion = ''
    $build = 0
    $edition = ''
  }
  $is64 = [Environment]::Is64BitOperatingSystem
  $isHome = $edition -match '^Core'
  $supportedEdition = $edition -match '^(Professional|Enterprise|Education|Server)'
  $windowsFamily = if ($build -ge 22000) { 'Windows 11' } else { 'Windows 10' }
  $editionLabel = $edition
  if ($edition -match '^Professional') { $editionLabel = 'Pro' }
  elseif ($edition -match '^Enterprise') { $editionLabel = 'Enterprise' }
  elseif ($edition -match '^Education') { $editionLabel = 'Education' }
  elseif ($edition -match '^Server') { $windowsFamily = 'Windows Server' }
  $windowsDetail = "$windowsFamily $editionLabel $displayVersion (build $build, edition $edition, x64=$is64)"
  if (-not $is64) {
    [void]$checks.Add((New-CheckResult 'Windows platform' 'fail' $windowsDetail 'Use 64-bit Windows.'))
  }
  elseif ($isHome) {
    [void]$checks.Add((New-CheckResult 'Windows platform' 'fail' $windowsDetail 'Windows Home cannot host the required Remote Desktop child session. Use Windows Pro, Enterprise, Education, or an RDP-capable Windows Server.'))
  }
  elseif (-not $supportedEdition) {
    [void]$checks.Add((New-CheckResult 'Windows platform' 'fail' $windowsDetail 'Use Windows 10/11 Pro, Enterprise, Education, or an RDP-capable Windows Server.'))
  }
  elseif ($edition -match '^Server') {
    [void]$checks.Add((New-CheckResult 'Windows platform' 'warn' $windowsDetail 'Windows Server with RDP is only best-effort for this project; Windows 11 Pro build 26300 is the verified baseline.'))
  }
  elseif ($build -ge 22000) {
    [void]$checks.Add((New-CheckResult 'Windows platform' 'pass' $windowsDetail ''))
  }
  elseif ($build -ge 19041) {
    [void]$checks.Add((New-CheckResult 'Windows platform' 'warn' $windowsDetail 'Windows 10 is best-effort; this project is verified on Windows 11 Pro build 26300.'))
  }
  else {
    [void]$checks.Add((New-CheckResult 'Windows platform' 'fail' $windowsDetail 'Windows 10 build 19041 or newer is required.'))
  }

  $sessionId = [System.Diagnostics.Process]::GetCurrentProcess().SessionId
  if ($sessionId -gt 0 -and [Environment]::UserInteractive) {
    [void]$checks.Add((New-CheckResult 'Interactive desktop session' 'pass' "session=$sessionId userInteractive=true" ''))
  }
  else {
    [void]$checks.Add((New-CheckResult 'Interactive desktop session' 'fail' "session=$sessionId userInteractive=$([Environment]::UserInteractive)" 'Run installation and the desktop host as the signed-in interactive user, not as a service.'))
  }

  $powershellVersion = [string]$PSVersionTable.PSVersion
  if ([version]$PSVersionTable.PSVersion -ge [version]'5.1') {
    [void]$checks.Add((New-CheckResult 'PowerShell' 'pass' "version=$powershellVersion" ''))
  }
  else {
    [void]$checks.Add((New-CheckResult 'PowerShell' 'fail' "version=$powershellVersion" 'Windows PowerShell 5.1 or newer is required.'))
  }

  $windowsDir = if ([string]::IsNullOrWhiteSpace($env:WINDIR)) { 'C:\Windows' } else { $env:WINDIR }
  $cscPaths = @(
    (Join-Path $windowsDir 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'),
    (Join-Path $windowsDir 'Microsoft.NET\Framework\v4.0.30319\csc.exe')
  )
  $cscPath = $cscPaths | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
  if ($cscPath) {
    [void]$checks.Add((New-CheckResult 'C# compiler' 'pass' $cscPath ''))
  }
  else {
    [void]$checks.Add((New-CheckResult 'C# compiler' 'fail' ($cscPaths -join '; ') 'Enable .NET Framework 4.x or install the .NET Framework 4.x developer tools.'))
  }

  $webViewDeps = @(
    (Join-Path $rootPath 'seat-stream\lib\Microsoft.Web.WebView2.Core.dll'),
    (Join-Path $rootPath 'seat-stream\lib\Microsoft.Web.WebView2.WinForms.dll'),
    (Join-Path $rootPath 'seat-stream\lib\WebView2Loader.dll')
  )
  $missingWebViewDeps = @($webViewDeps | Where-Object { -not (Test-Path -LiteralPath $_ -PathType Leaf) })
  if ($missingWebViewDeps.Count -eq 0) {
    [void]$checks.Add((New-CheckResult 'WebView2 managed libraries' 'pass' 'seat-stream\lib is complete' ''))
  }
  else {
    [void]$checks.Add((New-CheckResult 'WebView2 managed libraries' 'fail' ("missing: " + ($missingWebViewDeps -join ', ')) 'Restore the repository seat-stream\lib files.'))
  }
  if ($webViewRuntime) {
    [void]$checks.Add((New-CheckResult 'WebView2 Runtime' 'pass' "version=$webViewRuntime" ''))
  }
  else {
    [void]$checks.Add((New-CheckResult 'WebView2 Runtime' 'fail' 'not detected' 'Install Microsoft Edge WebView2 Evergreen Runtime and retry.'))
  }

  if ($python.Ok) {
    if ($python.ExactSupported) {
      [void]$checks.Add((New-CheckResult 'Python' 'pass' "$($python.Path) (Python $($python.Version), $($python.Source))" ''))
    }
    else {
      [void]$checks.Add((New-CheckResult 'Python' 'warn' "$($python.Path) (Python $($python.Version), $($python.Source))" 'Python 3.12.x is the verified version; newer versions are not regression-tested.'))
    }
  }
  else {
    [void]$checks.Add((New-CheckResult 'Python' 'fail' $python.Error 'Install Python 3.12 through uv or pass -PythonExe with a Python 3.12+ executable.'))
  }

  $needAnodeBuild = $false
  $useExternalAnode = $false
  $anodeExists = Test-Path -LiteralPath $anodeRequestedPath -PathType Leaf
  $anodePatched = $false
  $anodeVersion = ''
  if ($anodeExists) {
    $versionProbe = Invoke-CapturedProcess -FilePath $anodeRequestedPath -Arguments @('version') -TimeoutMs 10000
    $versionText = ($versionProbe.StdOut + ' ' + $versionProbe.StdErr).Trim()
    if ($versionText -match 'anode\s+(\d+\.\d+\.\d+)') { $anodeVersion = $Matches[1] }
    $helpProbe = Invoke-CapturedProcess -FilePath $anodeRequestedPath -Arguments @('up', '--help') -TimeoutMs 15000
    $helpText = $helpProbe.StdOut + "`n" + $helpProbe.StdErr
    $anodePatched = ($helpProbe.ExitCode -eq 0 -and $helpText -match '(?m)--saved-credential\b')
  }

  $explicitAnode = -not [string]::IsNullOrWhiteSpace($AnodeExe)
  if ($explicitAnode) {
    if (-not $anodeExists) {
      [void]$checks.Add((New-CheckResult 'Anode binary' 'fail' $anodeRequestedPath 'Pass an existing patched anode.exe or omit -AnodeExe to build it.'))
    }
    elseif (-not $anodePatched) {
      [void]$checks.Add((New-CheckResult 'Anode binary' 'fail' "$anodeRequestedPath does not expose --saved-credential" 'Use this project''s anode-patch build or omit -AnodeExe.'))
    }
    else {
      [void]$checks.Add((New-CheckResult 'Anode binary' 'pass' "$anodeRequestedPath (version $anodeVersion, saved credential supported)" ''))
      if ($anodeVersion -and $anodeVersion -ne '0.11.5') {
        [void]$checks.Add((New-CheckResult 'Anode version' 'warn' "version=$anodeVersion" 'The patch baseline and verified build are Anode 0.11.5.'))
      }
      $resolvedAnode = (Resolve-Path -LiteralPath $anodeRequestedPath).Path
      $useExternalAnode = -not $resolvedAnode.Equals($anodeTarget, [StringComparison]::OrdinalIgnoreCase)
    }
  }
  elseif ($anodeExists -and $anodePatched) {
    [void]$checks.Add((New-CheckResult 'Anode binary' 'pass' "$anodeRequestedPath (version $anodeVersion, saved credential supported)" ''))
    if ($anodeVersion -and $anodeVersion -ne '0.11.5') {
      [void]$checks.Add((New-CheckResult 'Anode version' 'warn' "version=$anodeVersion" 'The patch baseline and verified build are Anode 0.11.5.'))
    }
    if ($effectiveForceBuild -and -not $SkipAnodeBuild) { $needAnodeBuild = $true }
  }
  else {
    if ($SkipAnodeBuild) {
      $reason = if (-not $anodeExists) { 'missing' } else { 'an existing unpatched binary is present' }
      [void]$checks.Add((New-CheckResult 'Anode binary' 'fail' "$anodeRequestedPath ($reason)" 'Remove -SkipAnodeBuild so the installer can build the patched binary, or pass -AnodeExe.'))
    }
    elseif ($AllowIncomplete) {
      $reason = if (-not $anodeExists) { 'missing' } else { 'unpatched; installer will replace it' }
      [void]$checks.Add((New-CheckResult 'Anode binary' 'info' "$anodeRequestedPath ($reason)" 'The installer will build the pinned saved-credential patch.'))
      $needAnodeBuild = $true
    }
    else {
      $reason = if (-not $anodeExists) { 'missing' } else { 'does not expose --saved-credential' }
      [void]$checks.Add((New-CheckResult 'Anode binary' 'fail' "$anodeRequestedPath ($reason)" 'Run Install-ComputerUse.ps1 to build the patched Anode.'))
    }
  }

  if ($anodeExists -and $anodePatched) {
    if ($SkipAnodeSelfTest) {
      [void]$checks.Add((New-CheckResult 'Anode self-test' 'info' 'skipped by -SkipAnodeSelfTest' ''))
    }
    else {
      $selfTest = Invoke-CapturedProcess -FilePath $anodeRequestedPath -Arguments @('selftest', '--quick') -TimeoutMs 180000
      $selfTestText = $selfTest.StdOut + "`n" + $selfTest.StdErr
      if ($selfTest.ExitCode -eq 0 -and $selfTestText -match 'All local checks passed' -and $selfTestText -match 'saved credential parsing') {
        [void]$checks.Add((New-CheckResult 'Anode self-test' 'pass' 'quick suite passed, including saved credential checks' ''))
      }
      else {
        [void]$checks.Add((New-CheckResult 'Anode self-test' 'fail' "exit=$($selfTest.ExitCode), timedOut=$($selfTest.TimedOut)" 'Use the patched Anode release built by this project; run anode selftest --quick for details.'))
      }
    }

    $doctorProbe = Invoke-CapturedProcess -FilePath $anodeRequestedPath -Arguments @('doctor', '--json') -TimeoutMs 30000
    $doctorText = $doctorProbe.StdOut
    $firstBrace = $doctorText.IndexOf('{')
    $lastBrace = $doctorText.LastIndexOf('}')
    $doctor = $null
    if ($firstBrace -ge 0 -and $lastBrace -gt $firstBrace) {
      try { $doctor = $doctorText.Substring($firstBrace, $lastBrace - $firstBrace + 1) | ConvertFrom-Json } catch {}
    }
    if ($doctorProbe.ExitCode -eq 0 -and $null -ne $doctor -and [bool]$doctor.ready) {
      $doctorWarnings = @($doctor.checks | Where-Object { $_.state -eq 'warn' }).Count
      $detail = "ready=true; optional warnings=$doctorWarnings"
      [void]$checks.Add((New-CheckResult 'Anode machine prerequisites' 'pass' $detail ''))
    }
    else {
      $failedChecks = @()
      $fixes = @()
      if ($null -ne $doctor -and $doctor.checks) {
        $failedChecks = @($doctor.checks | Where-Object { $_.state -eq 'fail' } | ForEach-Object { "$($_.name): $($_.detail)" })
        $fixes = @($doctor.checks | Where-Object { $_.state -eq 'fail' -and $_.fix } | ForEach-Object { [string]$_.fix })
      }
      $detail = if ($failedChecks.Count -gt 0) { $failedChecks -join '; ' } else { "doctor failed or returned unreadable JSON (exit $($doctorProbe.ExitCode))" }
      [void]$checks.Add((New-CheckResult 'Anode machine prerequisites' 'fail' $detail (($fixes | Select-Object -Unique) -join ' ')))
    }
  }

  if ($gitAvailable) {
    [void]$checks.Add((New-CheckResult 'Git (Anode rebuild only)' 'pass' $gitCommand ''))
  }
  else {
    [void]$checks.Add((New-CheckResult 'Git (Anode rebuild only)' 'warn' 'git was not found' 'Install Git only if patched Anode must be rebuilt from upstream; a prebuilt -AnodeExe avoids this requirement.'))
  }
  if ($dotnet.Ok) {
    [void]$checks.Add((New-CheckResult '.NET 10 SDK (Anode rebuild only)' 'pass' "$($dotnet.Path) (SDK $($dotnet.Version))" ''))
  }
  else {
    [void]$checks.Add((New-CheckResult '.NET 10 SDK (Anode rebuild only)' 'warn' $dotnet.Error 'Pass -DotNetExe or install .NET 10 SDK only if patched Anode must be rebuilt.'))
  }
  if ($needAnodeBuild) {
    if ($dotnet.Ok -and $gitAvailable) {
      [void]$checks.Add((New-CheckResult 'Anode build toolchain' 'pass' 'Git and .NET 10 SDK are available' ''))
    }
    else {
      $missing = @()
      if (-not $gitAvailable) { $missing += 'Git' }
      if (-not $dotnet.Ok) { $missing += '.NET 10 SDK' }
      [void]$checks.Add((New-CheckResult 'Anode build toolchain' 'fail' ("missing: " + ($missing -join ', ')) 'Install the missing tools, pass -DotNetExe, or provide a prebuilt patched anode.exe with -AnodeExe.'))
    }
  }

  $seatStreamSources = @(
    'Models.cs', 'AtomicFile.cs', 'CaptureSources.cs', 'EventBus.cs',
    'ViewerHtml.cs', 'HttpStreamServer.cs', 'Program.cs', 'build.ps1'
  ) | ForEach-Object { Join-Path $rootPath "seat-stream\$_" }
  $seatFloatSources = @(
    'SeatFloatView.cs', 'AtomicFile.cs', 'ChannelName.cs', 'SeatTray.cs',
    'DesktopCredential.cs', 'build.ps1',
    'lib\Microsoft.Web.WebView2.Core.dll',
    'lib\Microsoft.Web.WebView2.WinForms.dll',
    'lib\WebView2Loader.dll'
  ) | ForEach-Object { Join-Path $rootPath "seat-stream\$_" }
  $guardSources = @(
    (Join-Path $rootPath 'child-session-startup-guard\ChildSessionStartupGuard.cs'),
    (Join-Path $rootPath 'child-session-startup-guard\build.ps1')
  )

  $seatStreamExe = Join-Path $rootPath 'seat-stream\SeatStream.exe'
  $seatFloatExe = Join-Path $rootPath 'seat-stream\SeatFloatView.exe'
  $guardExe = Join-Path $rootPath 'child-session-startup-guard\ChildSessionStartupGuard.exe'
  $seatStreamStale = Test-SourceNewerThanOutput -OutputPath $seatStreamExe -Sources $seatStreamSources
  $seatFloatStale = Test-SourceNewerThanOutput -OutputPath $seatFloatExe -Sources $seatFloatSources
  $guardStale = Test-SourceNewerThanOutput -OutputPath $guardExe -Sources $guardSources
  $seatBuildNeeded = $effectiveForceBuild -or $seatStreamStale -or $seatFloatStale
  $guardBuildNeeded = $effectiveForceBuild -or $guardStale

  foreach ($artifact in @(
    @{ Name = 'SeatStream binary'; Path = $seatStreamExe; Stale = $seatStreamStale; StaleFix = 'Run Install-ComputerUse.ps1 to rebuild from current sources.' },
    @{ Name = 'SeatFloatView binary'; Path = $seatFloatExe; Stale = $seatFloatStale; StaleFix = 'Run Install-ComputerUse.ps1 to rebuild from current sources.' },
    @{ Name = 'Startup guard binary'; Path = $guardExe; Stale = $guardStale; StaleFix = 'Run child-session-startup-guard\build.ps1 or Install-ComputerUse.ps1.' }
  )) {
    if (-not (Test-Path -LiteralPath $artifact.Path -PathType Leaf)) {
      if ($AllowIncomplete) {
        [void]$checks.Add((New-CheckResult $artifact.Name 'info' "$($artifact.Path) is not built yet" 'The installer will build it.'))
      }
      else {
        [void]$checks.Add((New-CheckResult $artifact.Name 'fail' "missing: $($artifact.Path)" $artifact.StaleFix))
      }
    }
    elseif ($artifact.Stale) {
      [void]$checks.Add((New-CheckResult $artifact.Name 'warn' "source is newer than $($artifact.Path)" $artifact.StaleFix))
    }
    else {
      [void]$checks.Add((New-CheckResult $artifact.Name 'pass' $artifact.Path ''))
    }
  }

  if (-not $running.Inspectable) {
    [void]$checks.Add((New-CheckResult 'Managed runtime processes' 'info' "could not inspect processes: $($running.Error)" ''))
  }
  elseif (@($running.Processes).Count -eq 0) {
    [void]$checks.Add((New-CheckResult 'Managed runtime processes' 'pass' 'none running' ''))
  }
  else {
    $procText = @($running.Processes | ForEach-Object { "$($_.Name):$($_.Pid)" }) -join ', '
    $fix = if ($seatBuildNeeded -or $guardBuildNeeded -or $needAnodeBuild -or $useExternalAnode) {
      'Stop the desktop and daemon before rebuilding: .\seat-stream\Ensure-PersistentSeat.ps1 -StopDesktop -ShutdownDaemon.'
    }
    else { '' }
    [void]$checks.Add((New-CheckResult 'Managed runtime processes' 'info' "running: $procText" $fix))
  }

  $credentialState = ''
  foreach ($statusPath in @(
    (Join-Path $env:LOCALAPPDATA 'Anode\cu-seat-status.json'),
    (Join-Path $env:LOCALAPPDATA 'Anode\seat-floatview-state.json')
  )) {
    if (-not (Test-Path -LiteralPath $statusPath -PathType Leaf)) { continue }
    try {
      $statusJson = Get-Content -LiteralPath $statusPath -Raw -ErrorAction Stop | ConvertFrom-Json
      if ($null -ne $statusJson.credential -and $statusJson.credential.state) {
        $credentialState = [string]$statusJson.credential.state
        break
      }
      if ($statusJson.credentialState) {
        $credentialState = [string]$statusJson.credentialState
        break
      }
    }
    catch {}
  }
  if ($credentialState -match '^(saved|accepted)$') {
    [void]$checks.Add((New-CheckResult 'Saved desktop credential' 'pass' "state=$credentialState (metadata only; secret not read)" ''))
  }
  elseif ($credentialState) {
    [void]$checks.Add((New-CheckResult 'Saved desktop credential' 'warn' "state=$credentialState" 'Update it from the user-operated tray credential dialog before starting the desktop.'))
  }
  else {
    [void]$checks.Add((New-CheckResult 'Saved desktop credential' 'info' 'not observable while the desktop is stopped' 'Start with .\seat-stream\Ensure-PersistentSeat.ps1 -WithStream -WithFloatView -UseSavedCredential; the first start opens the credential dialog and connects only after the user saves.'))
  }

  foreach ($check in $checks) {
    if ($check.state -eq 'warn') { $warnings++ }
    elseif ($check.state -eq 'fail') { $failures++ }
  }
  return [pscustomobject]@{
    ok = ($failures -eq 0)
    checks = @($checks)
    summary = [ordered]@{
      pass = @($checks | Where-Object { $_.state -eq 'pass' }).Count
      warn = $warnings
      fail = $failures
      info = @($checks | Where-Object { $_.state -eq 'info' }).Count
    }
    context = [ordered]@{
      root = $rootPath
      pythonExe = $python.Path
      pythonVersion = $python.Version
      dotnetExe = $dotnet.Path
      dotnetVersion = $dotnet.Version
      anodeExe = $anodeRequestedPath
      anodeTarget = $anodeTarget
      webView2Runtime = $webViewRuntime
      needSeatBuild = $seatBuildNeeded
      needGuardBuild = $guardBuildNeeded
      needAnodeBuild = $needAnodeBuild
      useExternalAnode = $useExternalAnode
      managedProcesses = @($running.Processes)
    }
  }
}

function Show-Assessment {
  param([object]$Assessment, [string]$Title)
  Write-Output ""
  Write-Output "== $Title =="
  foreach ($check in $Assessment.checks) {
    Write-Output ("[{0}] {1}: {2}" -f $check.state.ToUpperInvariant(), $check.name, $check.detail)
    if ($check.fix) { Write-Output ("       fix: " + $check.fix) }
  }
  Write-Output ("SUMMARY pass={0} warn={1} fail={2} info={3} ok={4}" -f $Assessment.summary.pass, $Assessment.summary.warn, $Assessment.summary.fail, $Assessment.summary.info, $Assessment.ok)
}

function Invoke-InstallerScript {
  param([string]$ScriptPath, [string[]]$Arguments = @())
  $all = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $ScriptPath) + $Arguments
  & powershell.exe @all
  if ($LASTEXITCODE -ne 0) {
    throw "$ScriptPath failed with exit code $LASTEXITCODE"
  }
}

# Installation may legitimately start without generated binaries. Treat missing
# build outputs as planned work, while -CheckOnly verifies a completed install.
$assessment = Get-ComputerUseAssessment -AllowIncomplete (-not [bool]$CheckOnly)
if ($checkMode) {
  if ($AsJson) {
    $assessment | ConvertTo-Json -Depth 10
  }
  else {
    $title = if ($Preflight) { 'Computer Use pre-install preflight' } else { 'Computer Use installation check' }
    Show-Assessment -Assessment $assessment -Title $title
  }
  if ($assessment.ok) { exit 0 } else { exit 1 }
}

Show-Assessment -Assessment $assessment -Title 'Computer Use pre-install preflight'
if (-not $assessment.ok) {
  Write-Output 'Installation stopped during preflight. Resolve the [FAIL] checks above.'
  exit 1
}

$context = $assessment.context
$needsMutation = $context.needSeatBuild -or $context.needGuardBuild -or $context.needAnodeBuild -or $context.useExternalAnode
if ($needsMutation -and @($context.managedProcesses).Count -gt 0) {
  $procText = @($context.managedProcesses | ForEach-Object { "$($_.Name):$($_.Pid)" }) -join ', '
  Write-Output ""
  Write-Output "Cannot replace files while managed components are running: $procText"
  Write-Output 'Stop them first, then rerun this installer:'
  Write-Output '  .\seat-stream\Ensure-PersistentSeat.ps1 -StopDesktop -ShutdownDaemon'
  exit 2
}

if ($context.needGuardBuild) {
  Write-Output ""
  Write-Output '== Building startup guard =='
  Invoke-InstallerScript -ScriptPath (Join-Path $rootPath 'child-session-startup-guard\build.ps1')
}

if ($context.needSeatBuild) {
  Write-Output ""
  Write-Output '== Building SeatStream and SeatFloatView =='
  Invoke-InstallerScript -ScriptPath (Join-Path $rootPath 'seat-stream\build.ps1')
}

if ($context.useExternalAnode) {
  Write-Output ""
  Write-Output "== Installing patched Anode from $($context.anodeExe) =="
  $targetDirectory = Split-Path -Parent $context.anodeTarget
  if (-not (Test-Path -LiteralPath $targetDirectory -PathType Container)) {
    New-Item -ItemType Directory -Path $targetDirectory -Force | Out-Null
  }
  Copy-Item -LiteralPath $context.anodeExe -Destination $context.anodeTarget -Force
  Write-Output ("Installed: " + $context.anodeTarget)
}
elseif ($context.needAnodeBuild) {
  Write-Output ""
  Write-Output '== Building patched Anode from the pinned upstream source =='
  $buildArgs = @('-CloneIfMissing', '-Install')
  if (-not [string]::IsNullOrWhiteSpace($context.dotnetExe)) {
    $buildArgs += @('-DotNetExe', $context.dotnetExe)
  }
  if (-not [string]::IsNullOrWhiteSpace($AnodeSourceDir)) {
    $buildArgs += @('-SourceDir', ([IO.Path]::GetFullPath($AnodeSourceDir)))
  }
  Invoke-InstallerScript -ScriptPath (Join-Path $rootPath 'anode-patch\build.ps1') -Arguments $buildArgs
}

if ($RunTests) {
  Write-Output ""
  Write-Output '== Running automated tests =='
  if ([string]::IsNullOrWhiteSpace($context.pythonExe)) {
    throw 'Python is unavailable, so Python tests cannot run.'
  }
  & $context.pythonExe -m unittest discover -s (Join-Path $rootPath 'seat-stream\tests') -p 'test_seat_daemon.py' -v
  if ($LASTEXITCODE -ne 0) { throw "Python test suite failed with exit code $LASTEXITCODE" }
  Invoke-InstallerScript -ScriptPath (Join-Path $rootPath 'seat-stream\tests\test_managed_state.ps1')
  Invoke-InstallerScript -ScriptPath (Join-Path $rootPath 'seat-stream\tests\run_atomic_file_test.ps1')
  Invoke-InstallerScript -ScriptPath (Join-Path $rootPath 'child-session-startup-guard\tests\test_startup_guard.ps1')
}

# Always verify the deployed portable binary, not the source path supplied
# through -AnodeExe.
$AnodeExe = ''
$final = Get-ComputerUseAssessment -AllowIncomplete $false -PlanBuilds $false
Show-Assessment -Assessment $final -Title 'Computer Use post-install verification'
if (-not $final.ok) {
  Write-Output 'Installation verification failed.'
  exit 1
}

Write-Output ""
Write-Output 'Core installation is complete. Use .\cu.ps1 to configure MCP servers and skills for detected harnesses.'
Write-Output 'Next steps:'
Write-Output '  1. Start the background desktop. On first use, if no credential is saved,'
Write-Output '     the credential dialog opens first; no connection is made until the user saves:'
Write-Output '       .\seat-stream\Ensure-PersistentSeat.ps1 -WithStream -WithFloatView -UseSavedCredential'
Write-Output '  2. Verify it is ready:'
Write-Output '       .\seat-stream\Ensure-PersistentSeat.ps1 -StatusOnly'
Write-Output '  3. Optional: separately save or update the credential later:'
Write-Output '       .\seat-stream\SeatFloatView.exe --credential-dialog'
exit 0
