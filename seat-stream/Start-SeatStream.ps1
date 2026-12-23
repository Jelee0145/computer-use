param(
  [ValidateSet('anode', 'desktop')]
  [string]$Mode = 'anode',
  [string]$DesktopName = '',
  [string]$AnodeExe = (Join-Path $PSScriptRoot '..\work\anode-portable\app\anode.exe'),
  [int]$Port = 18920,
  [int]$Fps = 8,
  [int]$Quality = 75,
  [int]$MaxWidth = 1280,
  [int]$MaxSeconds = 0,
  [string]$CursorFile = '',
  [string]$StateDir = "$env:LOCALAPPDATA\Anode",
  [string]$Channel = 'main'
)

$ErrorActionPreference = 'Stop'

function Invoke-Anode {
  param([string]$Exe, [string[]]$ArgsList, [int]$TimeoutMs = 15000)
  $psi = New-Object System.Diagnostics.ProcessStartInfo
  $psi.FileName = $Exe
  $escaped = foreach ($a in $ArgsList) {
    if ($a -match '[\s"]') { '"' + ($a -replace '"', '\"') + '"' } else { $a }
  }
  $psi.Arguments = ($escaped -join ' ')
  $psi.UseShellExecute = $false
  $psi.CreateNoWindow = $true
  $psi.RedirectStandardOutput = $true
  $psi.RedirectStandardError = $true
  $psi.StandardOutputEncoding = [Text.Encoding]::UTF8
  $psi.StandardErrorEncoding = [Text.Encoding]::UTF8
  $p = [System.Diagnostics.Process]::Start($psi)
  try {
    if (-not $p.WaitForExit($TimeoutMs)) {
      try { $p.Kill() } catch {}
      throw "Anode command timed out: $($psi.Arguments)"
    }
    return [PSCustomObject]@{
      ExitCode = $p.ExitCode
      Stdout   = $p.StandardOutput.ReadToEnd()
      Stderr   = $p.StandardError.ReadToEnd()
    }
  } finally {
    $p.Dispose()
  }
}

$exe = Join-Path $PSScriptRoot 'SeatStream.exe'
if (-not (Test-Path -LiteralPath $exe)) {
  throw "Missing $exe. Run build.ps1 first."
}
if (-not (Test-Path -LiteralPath $StateDir)) {
  New-Item -ItemType Directory -Path $StateDir -Force | Out-Null
}

function Get-LiveManagedState {
  param(
    [string]$Path,
    [string]$ExpectedProcessName,
    [string]$ExpectedExecutablePath
  )
  if (-not (Test-Path -LiteralPath $Path)) { return $null }
  $candidate = $null
  for ($attempt = 0; $attempt -lt 3 -and $null -eq $candidate; $attempt++) {
    try {
      $candidate = Get-Content -LiteralPath $Path -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
    } catch {
      Start-Sleep -Milliseconds 25
    }
  }
  if ($null -eq $candidate -or $null -eq $candidate.pid) { return $null }
  $pidNumber = 0
  if (-not [int]::TryParse([string]$candidate.pid, [ref]$pidNumber) -or $pidNumber -le 0) { return $null }
  $process = Get-Process -Id $pidNumber -ErrorAction SilentlyContinue
  if ($null -eq $process) { return $null }
  try {
    if ($process.HasExited) { return $null }
  } catch {
    return $null
  }
  if ($process.ProcessName -ine $ExpectedProcessName) { return $null }
  if ($ExpectedExecutablePath) {
    try {
      $actualPath = [IO.Path]::GetFullPath($process.Path)
      $expectedPath = [IO.Path]::GetFullPath($ExpectedExecutablePath)
      if (-not [string]::Equals($actualPath, $expectedPath, [StringComparison]::OrdinalIgnoreCase)) {
        return $null
      }
    } catch {
      return $null
    }
  }
  if ($null -ne $candidate.startedAt -and -not [string]::IsNullOrEmpty([string]$candidate.startedAt)) {
    try {
      $publishedStart = [DateTimeOffset]::Parse(
        [string]$candidate.startedAt,
        [Globalization.CultureInfo]::InvariantCulture
      )
      $processStart = $process.StartTime.ToUniversalTime()
      if ([Math]::Abs(($publishedStart.UtcDateTime - $processStart).TotalSeconds) -gt 10) {
        return $null
      }
    } catch {
      return $null
    }
  }
  return [PSCustomObject]@{
    Info = $candidate
    Process = $process
  }
}

function ConvertTo-SafeChannel {
  param([string]$Channel)
  if ([string]::IsNullOrEmpty($Channel)) { return 'main' }
  if ($Channel -match '^[A-Za-z0-9_.-]+$') { return $Channel }
  $sha = [Security.Cryptography.SHA256]::Create()
  try {
    $digest = (($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($Channel)) | ForEach-Object { $_.ToString('x2') }) -join '').Substring(0, 16)
  } finally { $sha.Dispose() }
  $readable = $Channel -replace '[^A-Za-z0-9_.-]', '_'
  if ([string]::IsNullOrEmpty($readable)) { $readable = 'channel' }
  return ($readable + '--' + $digest)
}

$safeChannel = ConvertTo-SafeChannel -Channel $Channel
$channelSuffix = if ($safeChannel -ieq 'main') { '' } else { '-' + $safeChannel }
$stateFile = Join-Path $StateDir ("seat-stream-state$channelSuffix.json")
$stopFile = Join-Path $StateDir ("seat-stream$channelSuffix.stop")
$logFile = Join-Path $StateDir ("seat-stream$channelSuffix.log")

function Get-SeatStreamReuseError {
  param(
    [object]$Existing,
    [int]$RequestedPort,
    [string]$RequestedMode,
    [AllowNull()]
    [object]$AnodeStatus
  )
  $existingPort = 0
  if ([string]::IsNullOrEmpty([string]$Existing.port) -or -not [int]::TryParse([string]$Existing.port, [ref]$existingPort)) {
    return "existing state does not contain a valid port"
  }
  if ($existingPort -ne $RequestedPort) {
    return "existing port $existingPort does not match requested port $RequestedPort"
  }

  $expectedSource = if ($RequestedMode -eq 'desktop') { 'desktop' } else { 'screen' }
  $actualSource = ([string]$Existing.source).Trim().ToLowerInvariant()
  if ($actualSource -ne $expectedSource) {
    return "existing source '$actualSource' does not match requested source '$expectedSource'"
  }

  if ($RequestedMode -eq 'anode') {
    if ($null -eq $AnodeStatus) {
      return "current Anode status was unavailable"
    }
    $anodeState = ([string]$AnodeStatus.state).Trim().ToLowerInvariant()
    if ($anodeState -ne 'ready') {
      return "current Anode state is '$anodeState' instead of 'ready'"
    }
    $existingSession = 0
    if ([string]::IsNullOrEmpty([string]$Existing.sessionId) -or -not [int]::TryParse([string]$Existing.sessionId, [ref]$existingSession) -or $existingSession -le 0) {
      return "existing state does not contain a valid sessionId"
    }
    $currentSession = 0
    if ([string]::IsNullOrEmpty([string]$AnodeStatus.session) -or -not [int]::TryParse([string]$AnodeStatus.session, [ref]$currentSession) -or $currentSession -le 0) {
      return "current Anode status does not contain a valid session"
    }
    if ($currentSession -ne $existingSession) {
      return "current Anode session $currentSession does not match existing SeatStream session $existingSession"
    }
  }
  return $null
}

function Enter-StartMutex {
  param(
    [string]$Name,
    [int]$TimeoutSeconds = 60
  )
  $mutex = New-Object Threading.Mutex($false, $Name)
  $acquired = $false
  try {
    try {
      $acquired = $mutex.WaitOne([TimeSpan]::FromSeconds($TimeoutSeconds))
    } catch [Threading.AbandonedMutexException] {
      $acquired = $true
    }
    if (-not $acquired) {
      throw "Timed out waiting for the SeatStream start mutex after $TimeoutSeconds seconds."
    }
    return $mutex
  } catch {
    $mutex.Dispose()
    throw
  }
}

$startMutexName = 'Local\CuSeatStreamStart_' + $safeChannel
$startMutex = Enter-StartMutex -Name $startMutexName
try {
  $existing = Get-LiveManagedState -Path $stateFile -ExpectedProcessName 'SeatStream' -ExpectedExecutablePath $exe
  if ($null -ne $existing) {
    $anodeStatus = $null
    if ($Mode -eq 'anode') {
      if (-not (Test-Path -LiteralPath $AnodeExe)) {
        throw "Cannot validate the existing SeatStream: missing Anode executable at $AnodeExe. Stop the existing stream first with Stop-SeatStream.ps1 -StateDir '$StateDir'."
      }
      $statusResult = Invoke-Anode -Exe $AnodeExe -ArgsList @('--channel', $Channel, 'status', '--json')
      if ($statusResult.ExitCode -ne 0 -or -not $statusResult.Stdout.Trim()) {
        throw "Cannot validate the existing SeatStream against current Anode status (exit=$($statusResult.ExitCode), err=$($statusResult.Stderr.Trim())). Stop the existing stream first with Stop-SeatStream.ps1 -StateDir '$StateDir'."
      }
      try {
        $anodeStatus = $statusResult.Stdout | ConvertFrom-Json -ErrorAction Stop
      } catch {
        throw "Cannot parse current Anode status while validating the existing SeatStream: $($_.Exception.Message). Stop the existing stream first with Stop-SeatStream.ps1 -StateDir '$StateDir'."
      }
    }
    $reuseError = Get-SeatStreamReuseError -Existing $existing.Info -RequestedPort $Port -RequestedMode $Mode -AnodeStatus $anodeStatus
    if ($null -ne $reuseError -and $reuseError -ne '') {
      throw "Existing SeatStream cannot be reused: $reuseError. Stop it first with Stop-SeatStream.ps1 -StateDir '$StateDir', then start again."
    }
    $info = $existing.Info
    Write-Output ("PID=" + $info.pid + " SESSION=" + $info.sessionId + " SOURCE=" + $info.source)
    Write-Output ("URL=" + $info.url)
    Write-Output ("COMPACT_URL=" + $info.compactUrl)
    Write-Output ("MJPEG_URL=" + $info.mjpegUrl)
    Write-Output ("STATE_URL=" + $info.stateUrl)
    Write-Output ("STATE_FILE=" + $stateFile)
    Write-Output ("STOP_FILE=" + $stopFile)
    Write-Output "REUSED=True"
    exit 0
  }

  foreach ($f in @($stopFile, $stateFile)) {
    if (Test-Path -LiteralPath $f) { Remove-Item -LiteralPath $f -Force -ErrorAction SilentlyContinue }
  }

  $streamArgs = @(
    '--source', ($(if ($Mode -eq 'desktop') { 'desktop' } else { 'screen' })),
    '--port', "$Port",
    '--fps', "$Fps",
    '--quality', "$Quality",
    '--max-width', "$MaxWidth",
    '--state-file', $stateFile,
    '--stop-file', $stopFile,
    '--log', $logFile
  )
  if ($Mode -eq 'desktop') {
    if (-not $DesktopName) { throw '-DesktopName is required when -Mode desktop' }
    $streamArgs += @('--desktop', $DesktopName)
  }
  if ($MaxSeconds -gt 0) { $streamArgs += @('--max-seconds', "$MaxSeconds") }
  if ($CursorFile) { $streamArgs += @('--cursor-file', $CursorFile) }

  if ($Mode -eq 'anode') {
    if (-not (Test-Path -LiteralPath $AnodeExe)) { throw "Missing $AnodeExe" }
    $stRes = Invoke-Anode -Exe $AnodeExe -ArgsList @('--channel', $Channel, 'status', '--json')
    if ($stRes.ExitCode -ne 0 -or -not $stRes.Stdout.Trim()) {
      throw "Failed to query Anode status (exit=$($stRes.ExitCode), err=$($stRes.Stderr.Trim()))"
    }
    $st = $stRes.Stdout | ConvertFrom-Json
    if ($st.state -ne 'ready' -or -not $st.session) {
      throw "Anode seat is not ready (state=$($st.state), session=$($st.session))."
    }

    $agent = 'seat-stream-launcher'
    $acqRes = Invoke-Anode -Exe $AnodeExe -ArgsList @('--channel', $Channel, '--agent', $agent, 'lease', 'acquire', '--ttl', '30', '--wait', '10')
    if ($acqRes.ExitCode -ne 0 -or -not $acqRes.Stdout.Trim()) {
      throw "Failed to acquire brief Anode lease (exit=$($acqRes.ExitCode), err=$($acqRes.Stderr.Trim()))"
    }
    $tok = ($acqRes.Stdout | ConvertFrom-Json).leaseToken
    try {
      $runArgs = @('--channel', $Channel, '--agent', $agent, '--lease', $tok, 'run', $exe) + $streamArgs
      $runRes = Invoke-Anode -Exe $AnodeExe -ArgsList $runArgs
      if ($runRes.ExitCode -ne 0) { throw "anode run failed (exit=$($runRes.ExitCode)): $($runRes.Stderr.Trim())" }
    } finally {
      [void](Invoke-Anode -Exe $AnodeExe -ArgsList @('--channel', $Channel, '--agent', $agent, '--lease', $tok, 'lease', 'release', '--cancel-jobs'))
    }
  } else {
    Start-Process -FilePath $exe -ArgumentList $streamArgs -WindowStyle Hidden | Out-Null
  }

  $deadline = (Get-Date).AddSeconds(10)
  $info = $null
  while ((Get-Date) -lt $deadline -and $null -eq $info) {
    $live = Get-LiveManagedState -Path $stateFile -ExpectedProcessName 'SeatStream' -ExpectedExecutablePath $exe
    if ($null -ne $live) {
      $info = $live.Info
      break
    }
    Start-Sleep -Milliseconds 100
  }
  if ($null -eq $info) {
    throw "SeatStream did not publish live state at $stateFile"
  }
  Write-Output ("PID=" + $info.pid + " SESSION=" + $info.sessionId + " SOURCE=" + $info.source)
  Write-Output ("URL=" + $info.url)
  Write-Output ("COMPACT_URL=" + $info.compactUrl)
  Write-Output ("MJPEG_URL=" + $info.mjpegUrl)
  Write-Output ("STATE_URL=" + $info.stateUrl)
  Write-Output ("STATE_FILE=" + $stateFile)
  Write-Output ("STOP_FILE=" + $stopFile)
} finally {
  try { $startMutex.ReleaseMutex() } catch {}
  $startMutex.Dispose()
}
