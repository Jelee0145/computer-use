param(
  [switch]$SkipAnodeSelfTest,
  [switch]$AsJson,
  [string]$Root = $PSScriptRoot,
  [string]$AnodeExe = '',
  [string]$PythonExe = '',
  [string]$DotNetExe = ''
)

$installer = Join-Path $PSScriptRoot 'Install-ComputerUse.ps1'
if (-not (Test-Path -LiteralPath $installer -PathType Leaf)) {
  throw "Missing installer script: $installer"
}
$arguments = @{
  CheckOnly = $true
  Root = $Root
  AnodeExe = $AnodeExe
  PythonExe = $PythonExe
  DotNetExe = $DotNetExe
  SkipAnodeSelfTest = $SkipAnodeSelfTest
  AsJson = $AsJson
}
& $installer @arguments
exit $LASTEXITCODE
