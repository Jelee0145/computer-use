$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$wizard = Join-Path $root 'cu.ps1'
$configPath = Join-Path $root 'config\harnesses.json'

if (-not (Test-Path -LiteralPath $wizard -PathType Leaf)) { throw 'cu.ps1 is missing' }
if (-not (Test-Path -LiteralPath $configPath -PathType Leaf)) { throw 'harnesses.json is missing' }

$config = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
if ($config.schemaVersion -ne 1) { throw 'unexpected harness config schema' }
$ids = @($config.harnesses | ForEach-Object { [string]$_.id })
foreach ($required in @('codex', 'claude-code', 'claude-desktop', 'cursor', 'vscode-copilot')) {
  if ($required -notin $ids) { throw "missing harness adapter: $required" }
}
if ([string]$config.fallback.id -ne 'agents') { throw 'missing .agents fallback adapter' }

$output = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $wizard -Command status 2>&1
if ($LASTEXITCODE -ne 0) { throw "status command failed: $($output -join "`n")" }

$oldPreference = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
$output = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $wizard -Command install -Harness definitely-unknown -Yes 2>&1
$ErrorActionPreference = $oldPreference
if ($LASTEXITCODE -eq 0) { throw 'unknown harness was accepted' }

Write-Output 'cu wizard static tests passed'
