param(
  [string]$SourceDir = (Join-Path $PSScriptRoot '..\work\anode-src'),
  [string]$OutputDir = (Join-Path $PSScriptRoot '..\work\anode-saved\app'),
  [string]$PortableDir = (Join-Path $PSScriptRoot '..\work\anode-portable\app'),
  [string]$DotNetExe = '',
  [switch]$Install,
  [switch]$CloneIfMissing
)

$ErrorActionPreference = 'Stop'
$upstream = 'https://github.com/skulitom/Anode.git'
$baseCommit = 'a73f5e108fc2c27d148fbfdabda0f2b0d9119be6'
$patch = Join-Path $PSScriptRoot 'anode-saved-credential.patch'

if (-not (Test-Path -LiteralPath $patch -PathType Leaf)) {
  throw "Patch not found: $patch"
}
$gitCommand = Get-Command git -ErrorAction SilentlyContinue | Select-Object -First 1
if ($null -eq $gitCommand) {
  throw 'Git is required to clone or patch upstream Anode. Install Git or pass a prebuilt patched anode.exe to Install-ComputerUse.ps1 with -AnodeExe.'
}

$source = [IO.Path]::GetFullPath($SourceDir)
if (-not (Test-Path -LiteralPath (Join-Path $source '.git'))) {
  if (-not $CloneIfMissing) {
    throw "Anode source checkout not found at '$source'. Re-run with -CloneIfMissing or pass -SourceDir."
  }
  $parent = Split-Path -Parent $source
  if (-not (Test-Path -LiteralPath $parent)) {
    New-Item -ItemType Directory -Path $parent -Force | Out-Null
  }
  & git clone $upstream $source
  if ($LASTEXITCODE -ne 0) { throw 'Could not clone skulitom/Anode.' }
  & git -C $source checkout --detach $baseCommit
  if ($LASTEXITCODE -ne 0) { throw "Could not check out Anode $baseCommit." }
}

$head = (& git -C $source rev-parse HEAD).Trim()
if ($LASTEXITCODE -ne 0 -or $head -ne $baseCommit) {
  throw "Anode source must be at $baseCommit, but is '$head'. Check out that commit before applying the patch."
}

& git -C $source apply --check --reverse $patch 2>$null
if ($LASTEXITCODE -ne 0) {
  & git -C $source apply --check $patch
  if ($LASTEXITCODE -ne 0) { throw 'The saved-credential patch does not apply cleanly to this checkout.' }
  & git -C $source apply $patch
  if ($LASTEXITCODE -ne 0) { throw 'The saved-credential patch failed to apply.' }
}

function Get-DotNetVersion {
  param([string]$Path)
  $output = & $Path --version 2>&1
  if ($LASTEXITCODE -ne 0) { return '' }
  return ([string]($output | Select-Object -First 1)).Trim()
}

$selectedDotNet = ''
$selectedVersion = ''
$seenDotNetVersions = @()
if (-not [string]::IsNullOrWhiteSpace($DotNetExe)) {
  if (-not (Test-Path -LiteralPath $DotNetExe -PathType Leaf)) {
    $dotnetCommand = Get-Command $DotNetExe -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -ne $dotnetCommand) { $DotNetExe = $dotnetCommand.Source }
  }
  if (-not (Test-Path -LiteralPath $DotNetExe -PathType Leaf)) {
    throw "The selected dotnet executable was not found: $DotNetExe"
  }
  $selectedDotNet = (Resolve-Path -LiteralPath $DotNetExe).Path
  $selectedVersion = Get-DotNetVersion -Path $selectedDotNet
  if ($selectedVersion -notmatch '^(\d+)\.' -or [int]$Matches[1] -lt 10) {
    throw "Anode targets .NET 10, but '$selectedDotNet' reports SDK '$selectedVersion'. Pass a .NET 10 SDK with -DotNetExe."
  }
}
else {
  $dotnetCandidates = New-Object System.Collections.ArrayList
  if (-not [string]::IsNullOrWhiteSpace($env:COMPUTER_USE_DOTNET)) {
    [void]$dotnetCandidates.Add($env:COMPUTER_USE_DOTNET)
  }
  [void]$dotnetCandidates.Add((Join-Path $PSScriptRoot '..\work\dotnet-sdk\dotnet.exe'))
  $pathCommand = Get-Command dotnet -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($null -ne $pathCommand) { [void]$dotnetCandidates.Add($pathCommand.Source) }
  [void]$dotnetCandidates.Add((Join-Path $env:ProgramFiles 'dotnet\dotnet.exe'))

  $seen = @{}
  foreach ($candidate in $dotnetCandidates) {
    if ([string]::IsNullOrWhiteSpace($candidate) -or -not (Test-Path -LiteralPath $candidate -PathType Leaf)) { continue }
    $resolved = (Resolve-Path -LiteralPath $candidate).Path
    $key = $resolved.ToLowerInvariant()
    if ($seen.ContainsKey($key)) { continue }
    $seen[$key] = $true
    $version = Get-DotNetVersion -Path $resolved
    if ($version) { $seenDotNetVersions += $version }
    if ($version -match '^(\d+)\.' -and [int]$Matches[1] -ge 10) {
      $selectedDotNet = $resolved
      $selectedVersion = $version
      break
    }
  }
}
if ([string]::IsNullOrWhiteSpace($selectedDotNet)) {
  $foundText = if ($seenDotNetVersions.Count -gt 0) { 'found: ' + ($seenDotNetVersions -join ', ') } else { 'none found' }
  throw ".NET 10 SDK is required to rebuild Anode ($foundText). Pass its executable with -DotNetExe or provide a prebuilt patched anode.exe."
}
$DotNetExe = $selectedDotNet
Write-Output "Using .NET SDK: $selectedVersion at $DotNetExe"

$output = [IO.Path]::GetFullPath($OutputDir)
New-Item -ItemType Directory -Path $output -Force | Out-Null
$project = Join-Path $source 'src\Anode\Anode.csproj'
& $DotNetExe publish $project -c Release -r win-x64 --self-contained true -p:PublishSingleFile=true -o $output --nologo
if ($LASTEXITCODE -ne 0) { throw 'Anode publish failed.' }

$published = Join-Path $output 'anode.exe'
if (-not (Test-Path -LiteralPath $published -PathType Leaf)) {
  throw "Publish succeeded without producing $published"
}

$selfTestCommand = '"{0}" selftest --quick' -f $published
& cmd.exe /d /c $selfTestCommand
if ($LASTEXITCODE -ne 0) { throw 'Anode self-test failed.' }

$hash = (Get-FileHash -LiteralPath $published -Algorithm SHA256).Hash
Write-Output "Published: $published"
Write-Output "SHA256:    $hash"

if ($Install) {
  $portable = [IO.Path]::GetFullPath($PortableDir)
  New-Item -ItemType Directory -Path $portable -Force | Out-Null
  $target = Join-Path $portable 'anode.exe'
  $running = @(Get-CimInstance Win32_Process |
    Where-Object { $_.Name -eq 'anode.exe' -and $_.ExecutablePath -eq $target })
  if ($running.Count -gt 0) {
    throw "Anode is still running from $target. Stop the seat and daemon before using -Install."
  }
  Copy-Item -LiteralPath $published -Destination $target -Force
  $installedHash = (Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash
  if ($installedHash -ne $hash) { throw 'Installed anode.exe does not match the published file.' }
  Write-Output "Installed: $target"
}
