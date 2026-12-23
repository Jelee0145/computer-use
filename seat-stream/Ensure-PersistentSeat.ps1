param(
  [string]$AnodeExe = (Join-Path $PSScriptRoot '..\work\anode-portable\app\anode.exe'),
  [string]$CleanAnodeScript = (Join-Path $PSScriptRoot '..\child-session-startup-guard\Start-CleanAnode.ps1'),
  [string]$Channel = 'main',
  [string]$StateDir = "$env:LOCALAPPDATA\Anode",
  [int]$Port = 18920,
  [int]$Fps = 8,
  [switch]$WithStream,
  [switch]$WithFloatView,
  [switch]$StatusOnly,
  [switch]$AllowSignInPrompt,
  [switch]$UseSavedCredential,
  [switch]$StopDesktop,
  [switch]$ShutdownDaemon,
  [string]$PythonExe = ''
)

$ErrorActionPreference = 'Stop'
if ($AllowSignInPrompt -and $UseSavedCredential) {
  throw '-AllowSignInPrompt and -UseSavedCredential are mutually exclusive.'
}
$daemonScript = Join-Path $PSScriptRoot 'seat_daemon.py'
if (-not (Test-Path -LiteralPath $daemonScript)) { throw "Missing $daemonScript" }

function Resolve-PythonForDaemon {
  param([string]$Requested)
  if (-not [string]::IsNullOrWhiteSpace($Requested)) {
    if (Test-Path -LiteralPath $Requested -PathType Leaf) {
      return (Resolve-Path -LiteralPath $Requested).Path
    }
    $command = Get-Command $Requested -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $command) { throw "Python executable not found: $Requested" }
    return [string]$command.Source
  }

  $candidates = New-Object System.Collections.ArrayList
  if (-not [string]::IsNullOrWhiteSpace($env:COMPUTER_USE_PYTHON)) {
    [void]$candidates.Add($env:COMPUTER_USE_PYTHON)
  }
  $pathPython = Get-Command python -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($null -ne $pathPython) { [void]$candidates.Add([string]$pathPython.Source) }
  [void]$candidates.Add((Join-Path $env:USERPROFILE '.local\bin\python.exe'))
  $uv = Get-Command uv -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($null -ne $uv) {
    $uvPath = (& $uv.Source python find 3.12 2>$null | Select-Object -First 1)
    if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace([string]$uvPath)) {
      [void]$candidates.Add(([string]$uvPath).Trim())
    }
  }

  $seen = @{}
  foreach ($candidate in $candidates) {
    if ([string]::IsNullOrWhiteSpace($candidate) -or -not (Test-Path -LiteralPath $candidate -PathType Leaf)) { continue }
    $resolved = (Resolve-Path -LiteralPath $candidate).Path
    $key = $resolved.ToLowerInvariant()
    if ($seen.ContainsKey($key)) { continue }
    $seen[$key] = $true
    $versionOutput = (& $resolved --version 2>&1 | Out-String)
    if ($LASTEXITCODE -eq 0 -and $versionOutput -match 'Python\s+(\d+)\.(\d+)\.(\d+)') {
      $version = [version]("$($Matches[1]).$($Matches[2]).$($Matches[3])")
      if ($version -ge [version]'3.12.0') { return $resolved }
    }
  }
  throw 'Python 3.12 or newer was not found. Pass -PythonExe, set COMPUTER_USE_PYTHON, or make the uv-managed Python available.'
}

$resolvedPython = Resolve-PythonForDaemon -Requested $PythonExe
if (-not ($StatusOnly -or $StopDesktop -or $ShutdownDaemon)) {
  if (-not (Test-Path -LiteralPath $AnodeExe -PathType Leaf)) {
    throw "Anode executable not found: $AnodeExe. Run Install-ComputerUse.ps1 or pass -AnodeExe."
  }
  if (-not (Test-Path -LiteralPath $CleanAnodeScript -PathType Leaf)) {
    throw "Startup guard script not found: $CleanAnodeScript"
  }
}

function Invoke-DaemonCtl {
  param([string[]]$CtlArgs)
  $all = @($daemonScript, 'ctl') + $CtlArgs + @(
    '--channel', $Channel,
    '--state-dir', $StateDir,
    '--anode-exe', $AnodeExe
  )
  $out = & $resolvedPython @all 2>&1
  $code = $LASTEXITCODE
  $text = ($out | Out-String).Trim()
  $json = $null
  try { $json = $text | ConvertFrom-Json } catch {}
  return [PSCustomObject]@{ Code = $code; Text = $text; Json = $json }
}

if ($StatusOnly) {
  $r = Invoke-DaemonCtl -CtlArgs @('status')
  if (-not $r.Json) {
    Write-Output $r.Text
    exit $r.Code
  }
  $j = $r.Json
  $seatState = if ($j.anode -and $j.anode.state) { $j.anode.state } else { 'unknown' }
  $session = if ($null -ne $j.sessionId) { $j.sessionId } else { '' }
  $uptime = if ($j.anode -and $null -ne $j.anode.uptimeSeconds) { $j.anode.uptimeSeconds } else { 0 }
  $lease = if ($j.anode -and $j.anode.lease -and $j.anode.lease.ownerAgentId) { $j.anode.lease.ownerAgentId } else { 'none' }
  Write-Output ("SEAT_STATE=$seatState SESSION=$session UPTIME_S=$uptime LEASE=$lease")
  $retry = $j.credentialRetry
  $retryActive = if ($retry) { [bool]$retry.active } else { $false }
  $retryAttempts = if ($retry) { $retry.attempts } else { 0 }
  $credState = if ($j.anode) { $j.anode.credentialState } else { '' }
  Write-Output ("CREDENTIAL_STATE=$credState RETRY_ACTIVE=$retryActive ATTEMPTS=$retryAttempts")
  $streamAlive = [bool]($j.seatStream -and $j.seatStream.alive)
  $streamPid = if ($streamAlive) { $j.seatStream.pid } else { '' }
  $streamPort = if ($streamAlive) { $j.seatStream.port } else { '' }
  Write-Output ("STREAM_ALIVE=$streamAlive PID=$streamPid PORT=$streamPort")
  $floatAlive = [bool]($j.seatFloatView -and $j.seatFloatView.alive)
  $floatPid = if ($floatAlive) { $j.seatFloatView.pid } else { '' }
  $floatVisible = if ($floatAlive) { $j.seatFloatView.visible } else { '' }
  Write-Output ("FLOATVIEW_ALIVE=$floatAlive PID=$floatPid VISIBLE=$floatVisible")
  Write-Output ("DAEMON_RUNNING=" + [bool]($j.daemon -and $j.daemon.running) + " STATE=" + $j.state)
  exit 0
}

if ($StopDesktop) {
  $r = Invoke-DaemonCtl -CtlArgs @('stop-desktop')
  Write-Output $r.Text
  if (-not $ShutdownDaemon -or $r.Code -ne 0) {
    exit $r.Code
  }
}

if ($ShutdownDaemon) {
  $r = Invoke-DaemonCtl -CtlArgs @('shutdown')
  Write-Output $r.Text
  exit $r.Code
}

if ($UseSavedCredential) {
  $floatViewExe = Join-Path $PSScriptRoot 'SeatFloatView.exe'
  if (-not (Test-Path -LiteralPath $floatViewExe -PathType Leaf)) {
    throw "SeatFloatView executable not found: $floatViewExe. Run Install-ComputerUse.ps1 first."
  }
  $credentialPrompt = Start-Process -FilePath $floatViewExe -ArgumentList '--credential-ensure' -Wait -PassThru
  if ($credentialPrompt.ExitCode -ne 0) {
    Write-Output ("CREDENTIAL_SETUP_CANCELLED exit=" + $credentialPrompt.ExitCode)
    exit 2
  }
}

$ctl = @('ensure')
if ($WithStream) { $ctl += '--stream' }
if ($WithFloatView) { $ctl += '--float-view' }
if ($AllowSignInPrompt) { $ctl += '--allow-sign-in' }
if ($UseSavedCredential) { $ctl += '--use-saved-credential' }
$r = Invoke-DaemonCtl -CtlArgs $ctl
Write-Output $r.Text
exit $r.Code
