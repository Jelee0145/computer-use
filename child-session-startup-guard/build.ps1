$ErrorActionPreference = 'Stop'

$source = Join-Path $PSScriptRoot 'ChildSessionStartupGuard.cs'
$output = Join-Path $PSScriptRoot 'ChildSessionStartupGuard.exe'
if (-not (Test-Path -LiteralPath $source -PathType Leaf)) {
  throw "Missing source file: $source"
}

$windowsDir = if ([string]::IsNullOrWhiteSpace($env:WINDIR)) { 'C:\Windows' } else { $env:WINDIR }
$candidatePaths = @(
  (Join-Path $windowsDir 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'),
  (Join-Path $windowsDir 'Microsoft.NET\Framework\v4.0.30319\csc.exe')
)
$csc = $candidatePaths | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
if ([string]::IsNullOrWhiteSpace($csc)) {
  throw "Missing .NET Framework 4.x csc.exe. Checked: $($candidatePaths -join ', ')"
}

& $csc /nologo /target:exe /optimize+ /out:$output $source
if ($LASTEXITCODE -ne 0) {
  throw "csc failed for ChildSessionStartupGuard with exit code $LASTEXITCODE"
}

$artifact = Get-Item -LiteralPath $output
if ($artifact.Length -le 0) {
  throw "Build produced an empty executable: $output"
}

$check = & $output --check 2>&1
$checkExit = $LASTEXITCODE
if ($checkExit -ne 0) {
  throw "ChildSessionStartupGuard self-check failed with exit code $checkExit`: $($check -join ' ')"
}

Write-Output ("BUILT=" + $output + " BYTES=" + $artifact.Length)
