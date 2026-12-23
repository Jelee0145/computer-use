$ErrorActionPreference = 'Stop'
$windowsDir = if ([string]::IsNullOrWhiteSpace($env:WINDIR)) { 'C:\Windows' } else { $env:WINDIR }
$cscCandidates = @(
  (Join-Path $windowsDir 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'),
  (Join-Path $windowsDir 'Microsoft.NET\Framework\v4.0.30319\csc.exe')
)
$csc = $cscCandidates | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
if ([string]::IsNullOrWhiteSpace($csc)) {
  throw "Missing .NET Framework 4.x csc.exe. Checked: $($cscCandidates -join ', ')"
}
$out = Join-Path $PSScriptRoot 'SeatStream.exe'
$sources = @(
  (Join-Path $PSScriptRoot 'Models.cs'),
  (Join-Path $PSScriptRoot 'AtomicFile.cs'),
  (Join-Path $PSScriptRoot 'CaptureSources.cs'),
  (Join-Path $PSScriptRoot 'EventBus.cs'),
  (Join-Path $PSScriptRoot 'ViewerHtml.cs'),
  (Join-Path $PSScriptRoot 'HttpStreamServer.cs'),
  (Join-Path $PSScriptRoot 'Program.cs')
)
& $csc /nologo /target:winexe /optimize+ /out:$out /r:System.dll /r:System.Drawing.dll /r:System.Core.dll $sources
if ($LASTEXITCODE -ne 0) {
  throw "csc failed with exit code $LASTEXITCODE"
}
Write-Output ("BUILT=" + $out + " BYTES=" + (Get-Item -LiteralPath $out).Length)

$floatSrc = Join-Path $PSScriptRoot 'SeatFloatView.cs'
$traySrc = Join-Path $PSScriptRoot 'SeatTray.cs'
$credentialSrc = Join-Path $PSScriptRoot 'DesktopCredential.cs'
$libDir = Join-Path $PSScriptRoot 'lib'
$wvCore = Join-Path $libDir 'Microsoft.Web.WebView2.Core.dll'
$wvWinForms = Join-Path $libDir 'Microsoft.Web.WebView2.WinForms.dll'
$requiredFloatInputs = @(
  $floatSrc,
  $traySrc,
  $credentialSrc,
  $wvCore,
  $wvWinForms,
  (Join-Path $libDir 'WebView2Loader.dll')
)
$missingFloatInputs = @($requiredFloatInputs | Where-Object { -not (Test-Path -LiteralPath $_ -PathType Leaf) })
if ($missingFloatInputs.Count -gt 0) {
  throw "SeatFloatView build inputs are incomplete: $($missingFloatInputs -join ', ')"
}

$floatOut = Join-Path $PSScriptRoot 'SeatFloatView.exe'
$floatInputs = @(
  $floatSrc,
  $traySrc,
  (Join-Path $PSScriptRoot 'AtomicFile.cs'),
  (Join-Path $PSScriptRoot 'ChannelName.cs'),
  $credentialSrc
)
& $csc /nologo /target:winexe /platform:x64 /optimize+ /out:$floatOut `
  /r:System.dll /r:System.Drawing.dll /r:System.Windows.Forms.dll /r:System.Core.dll `
  /r:$wvCore /r:$wvWinForms `
  $floatInputs
if ($LASTEXITCODE -ne 0) {
  throw "csc failed for SeatFloatView with exit code $LASTEXITCODE"
}
Write-Output ("BUILT=" + $floatOut + " BYTES=" + (Get-Item -LiteralPath $floatOut).Length)
