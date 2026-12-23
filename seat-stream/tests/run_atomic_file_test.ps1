$ErrorActionPreference = 'Stop'

$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (-not (Test-Path -LiteralPath $csc)) {
  throw "Missing csc.exe at $csc"
}
$out = Join-Path $env:TEMP ('cu-atomic-file-test-' + [guid]::NewGuid().ToString('N') + '.exe')
try {
  & $csc /nologo /target:exe /optimize+ /out:$out /r:System.dll /r:System.Core.dll `
    (Join-Path $PSScriptRoot '..\AtomicFile.cs') `
    (Join-Path $PSScriptRoot '..\ChannelName.cs') `
    (Join-Path $PSScriptRoot 'AtomicFileConcurrencyTest.cs')
  if ($LASTEXITCODE -ne 0) {
    throw "csc failed with exit code $LASTEXITCODE"
  }
  & $out
  if ($LASTEXITCODE -ne 0) {
    throw "AtomicFileConcurrencyTest failed with exit code $LASTEXITCODE"
  }
}
finally {
  if (Test-Path -LiteralPath $out) {
    Remove-Item -LiteralPath $out -Force -ErrorAction SilentlyContinue
  }
}
