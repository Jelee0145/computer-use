param(
  [string]$AnodeExe = (Join-Path $PSScriptRoot '..\work\anode-portable\app\anode.exe'),
  [string]$Channel = 'main',
  [string]$StateDir = "$env:LOCALAPPDATA\Anode",
  [int]$Width = 480,
  [int]$Height = 296,
  [ValidateSet('bottom-right', 'bottom-left', 'top-right', 'top-left')]
  [string]$Corner = 'bottom-right',
  [int]$PollMs = 500,
  [int]$HideDelayMs = 4000,
  [int]$MaxSeconds = 0,
  [switch]$Pin,
  [switch]$NoTray,
  [switch]$ShowPanel,
  [string]$CaptureTrigger = '',
  [string]$CaptureOutput = ''
)

$ErrorActionPreference = 'Stop'
$exe = Join-Path $PSScriptRoot 'SeatFloatView.exe'
if (-not (Test-Path -LiteralPath $exe)) { throw "Missing $exe. Run build.ps1 first." }
if (-not (Test-Path -LiteralPath $StateDir)) { New-Item -ItemType Directory -Path $StateDir -Force | Out-Null }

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
$streamStateFile = Join-Path $StateDir ("seat-stream-state$channelSuffix.json")
$stateFile = Join-Path $StateDir ("seat-floatview-state$channelSuffix.json")
$stopFile = Join-Path $StateDir ("seat-floatview$channelSuffix.stop")
$logFile = Join-Path $StateDir ("seat-floatview$channelSuffix.log")
$udf = Join-Path $StateDir ("seat-floatview-webview2$channelSuffix")

function Test-ManagedMutex {
  param([string]$Name)
  $handle = $null
  try {
    $handle = [Threading.Mutex]::OpenExisting($Name)
    return $true
  } catch [Threading.WaitHandleCannotBeOpenedException] {
    return $false
  } catch [UnauthorizedAccessException] {
    return $true
  } finally {
    if ($null -ne $handle) { $handle.Dispose() }
  }
}

$mutexName = 'Local\CuSeatFloatView_' + $safeChannel
$mutexExists = if ($NoTray) { $false } else { Test-ManagedMutex -Name $mutexName }

$existing = Get-LiveManagedState -Path $stateFile -ExpectedProcessName 'SeatFloatView' -ExpectedExecutablePath $exe
if ($null -eq $existing -and $mutexExists) {
  $stateDeadline = (Get-Date).AddSeconds(3)
  while ((Get-Date) -lt $stateDeadline -and $null -eq $existing) {
    Start-Sleep -Milliseconds 100
    if (-not (Test-ManagedMutex -Name $mutexName)) {
      $mutexExists = $false
      break
    }
    $existing = Get-LiveManagedState -Path $stateFile -ExpectedProcessName 'SeatFloatView' -ExpectedExecutablePath $exe
  }
}
if ($mutexExists -and $null -eq $existing) {
  throw "A live SeatFloatView mutex exists for channel=$Channel, but no verified live state was available at $stateFile"
}
if ($null -ne $existing) {
  $info = $existing.Info
  Write-Output ("PID=" + $info.pid + " HWND=" + $info.hwnd + " VISIBLE=" + $info.visible + " WEBVIEW_READY=" + $info.webviewReady)
  Write-Output ("STATE_FILE=" + $stateFile)
  Write-Output ("STOP_FILE=" + $stopFile)
  Write-Output ("LOG_FILE=" + $logFile)
  Write-Output "REUSED=True"
  exit 0
}

foreach ($f in @($stopFile, $stateFile)) {
  if (Test-Path -LiteralPath $f) { Remove-Item -LiteralPath $f -Force -ErrorAction SilentlyContinue }
}

$argList = @(
  '--anode-exe', $AnodeExe,
  '--channel', $Channel,
  '--stream-state-file', $streamStateFile,
  '--state-file', $stateFile,
  '--stop-file', $stopFile,
  '--log', $logFile,
  '--user-data-dir', $udf,
  '--width', "$Width",
  '--height', "$Height",
  '--corner', $Corner,
  '--poll-ms', "$PollMs",
  '--hide-delay-ms', "$HideDelayMs"
)
if ($MaxSeconds -gt 0) { $argList += @('--max-seconds', "$MaxSeconds") }
if ($Pin) { $argList += '--pin' }
if ($NoTray) { $argList += '--no-tray' }
if ($ShowPanel) { $argList += '--show-panel' }
if ($CaptureTrigger -and $CaptureOutput) {
  $argList += @('--capture-trigger', $CaptureTrigger, '--capture-output', $CaptureOutput)
}

$p = Start-Process -FilePath $exe -ArgumentList $argList -PassThru -WindowStyle Hidden
$deadline = (Get-Date).AddSeconds(10)
$info = $null
$earlyExitAt = $null
while ((Get-Date) -lt $deadline -and $null -eq $info) {
  $live = Get-LiveManagedState -Path $stateFile -ExpectedProcessName 'SeatFloatView' -ExpectedExecutablePath $exe
  if ($null -ne $live) {
    $info = $live.Info
    break
  }
  if ($p.HasExited) {
    if ($null -eq $earlyExitAt) { $earlyExitAt = Get-Date }
    if ($p.ExitCode -ne 0) { throw "SeatFloatView exited early with code $($p.ExitCode)" }
    if (((Get-Date) - $earlyExitAt).TotalSeconds -ge 2) {
      throw "SeatFloatView exited with code 0 before publishing live state; another instance may already own the tray"
    }
  }
  Start-Sleep -Milliseconds 100
}
if ($null -eq $info) { throw "SeatFloatView did not publish live state at $stateFile" }
Write-Output ("PID=" + $info.pid + " HWND=" + $info.hwnd + " VISIBLE=" + $info.visible + " WEBVIEW_READY=" + $info.webviewReady)
Write-Output ("STATE_FILE=" + $stateFile)
Write-Output ("STOP_FILE=" + $stopFile)
Write-Output ("LOG_FILE=" + $logFile)
