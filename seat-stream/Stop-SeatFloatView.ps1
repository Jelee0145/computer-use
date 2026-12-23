param(
  [string]$StateDir = "$env:LOCALAPPDATA\Anode",
  [string]$Channel = 'main',
  [int]$WaitSeconds = 5
)

$ErrorActionPreference = 'Stop'
$safeChannel = if ([string]::IsNullOrEmpty($Channel)) { 'main' } elseif ($Channel -match '^[A-Za-z0-9_.-]+$') { $Channel } else {
  $sha = [Security.Cryptography.SHA256]::Create()
  try { $digest = (($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($Channel)) | ForEach-Object { $_.ToString('x2') }) -join '').Substring(0, 16) } finally { $sha.Dispose() }
  $readable = $Channel -replace '[^A-Za-z0-9_.-]', '_'
  if ([string]::IsNullOrEmpty($readable)) { $readable = 'channel' }
  $readable + '--' + $digest
}
$suffix = if ($safeChannel -ieq 'main') { '' } else { '-' + $safeChannel }
$stateFile = Join-Path $StateDir ("seat-floatview-state$suffix.json")
$stopFile = Join-Path $StateDir ("seat-floatview$suffix.stop")
$targetPid = 0

if (Test-Path -LiteralPath $stateFile) {
  try {
    $info = Get-Content -LiteralPath $stateFile -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($info.pid) { $targetPid = [int]$info.pid }
  } catch {}
}

[IO.File]::WriteAllText($stopFile, 'stop', (New-Object Text.UTF8Encoding($false)))

$deadline = (Get-Date).AddSeconds($WaitSeconds)
while ((Get-Date) -lt $deadline) {
  if ($targetPid -gt 0) {
    if (-not (Get-Process -Id $targetPid -ErrorAction SilentlyContinue)) { break }
  } elseif (-not (Test-Path -LiteralPath $stateFile)) {
    break
  }
  Start-Sleep -Milliseconds 150
}

$alive = $false
if ($targetPid -gt 0 -and (Get-Process -Id $targetPid -ErrorAction SilentlyContinue)) { $alive = $true }
if (-not $alive) {
  foreach ($f in @($stopFile, $stateFile)) {
    if (Test-Path -LiteralPath $f) { Remove-Item -LiteralPath $f -Force -ErrorAction SilentlyContinue }
  }
  Write-Output 'STOPPED_OK'
} else {
  Write-Warning "SeatFloatView PID=$targetPid is still running."
  exit 1
}
