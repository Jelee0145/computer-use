[CmdletBinding()]
param(
  [ValidateSet('menu', 'install', 'update', 'uninstall', 'status')]
  [string]$Command = 'menu',
  [string[]]$Harness = @(),
  [switch]$All,
  [switch]$Yes,
  [switch]$RunTests,
  [string]$Root = ''
)

$ErrorActionPreference = 'Stop'
$script:PackageId = 'computer-use'
$script:RootPath = [IO.Path]::GetFullPath($(if ([string]::IsNullOrWhiteSpace($Root)) { $PSScriptRoot } else { $Root }))
$script:LocalRoot = Join-Path $env:LOCALAPPDATA 'ComputerUse'
$script:InstallRoot = Join-Path $script:LocalRoot 'current'
$script:ManifestPath = Join-Path $script:LocalRoot 'installation.json'
$script:HarnessConfigPath = Join-Path $script:RootPath 'config\harnesses.json'
$script:RuntimePython = Join-Path $script:InstallRoot 'seat-stream\seat_mcp_server.py'
$script:RuntimeAnode = Join-Path $script:InstallRoot 'work\anode-portable\app\anode.exe'
$script:RuntimeSyncedFromFallback = $false

function Resolve-UserPath {
  param([Parameter(Mandatory)][string]$Value)
  $expanded = [Environment]::ExpandEnvironmentVariables($Value.Replace('/', '\'))
  return [IO.Path]::GetFullPath($expanded)
}

function Read-JsonFile {
  param([Parameter(Mandatory)][string]$Path, [object]$Default = $null)
  if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $Default }
  try { return Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json }
  catch { throw "无法读取 JSON 文件：$Path`n$($_.Exception.Message)" }
}

function Write-JsonAtomic {
  param([Parameter(Mandatory)][string]$Path, [Parameter(Mandatory)][object]$Value)
  $dir = Split-Path -Parent $Path
  New-Item -ItemType Directory -Path $dir -Force | Out-Null
  $tmp = "$Path.$PID.tmp"
  $Value | ConvertTo-Json -Depth 30 | Set-Content -LiteralPath $tmp -Encoding UTF8
  Move-Item -LiteralPath $tmp -Destination $Path -Force
}

function Backup-FileOnce {
  param([Parameter(Mandatory)][string]$Path)
  if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
  $backup = "$Path.computer-use.backup"
  if (-not (Test-Path -LiteralPath $backup -PathType Leaf)) { Copy-Item -LiteralPath $Path -Destination $backup -Force }
  return $backup
}

function Read-HarnessConfig {
  if (-not (Test-Path -LiteralPath $script:HarnessConfigPath -PathType Leaf)) {
    throw "缺少 harness 配置：$script:HarnessConfigPath"
  }
  return Read-JsonFile -Path $script:HarnessConfigPath
}

function Test-DetectedHarness {
  param([Parameter(Mandatory)][object]$Definition)
  foreach ($candidate in @($Definition.detect)) {
    if (Test-Path -LiteralPath (Resolve-UserPath ([string]$candidate))) { return $true }
  }
  return $false
}

function Get-HarnessTable {
  $config = Read-HarnessConfig
  $items = @()
  foreach ($definition in @($config.harnesses)) {
    $items += [pscustomobject]@{
      Id = [string]$definition.id
      Name = [string]$definition.displayName
      Definition = $definition
      Detected = Test-DetectedHarness $definition
    }
  }
  return $items
}

function Select-Harnesses {
  param([string[]]$Requested, [switch]$SelectAll)
  $table = @(Get-HarnessTable)
  if ($SelectAll) { return $table }
  $requestedIds = @($Requested | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })
  if ($requestedIds.Count -gt 0) {
    $fallbackRequested = $requestedIds -contains 'agents'
    $selected = @($table | Where-Object { $requestedIds -contains $_.Id })
    if ($fallbackRequested) { $selected += Get-AgentsFallbackDefinition }
    $unknown = @($requestedIds | Where-Object { $_ -ne 'agents' -and $_ -notin @($table.Id) })
    if ($unknown.Count -gt 0) { throw "未知 harness：$($unknown -join ', ')" }
    return $selected
  }

  Write-Output ''
  Write-Output '可安装的 harness：'
  for ($i = 0; $i -lt $table.Count; $i++) {
    $mark = if ($table[$i].Detected) { '已检测到' } else { '未检测到，可手动选择' }
    Write-Output ("  {0}. {1} [{2}]" -f ($i + 1), $table[$i].Name, $mark)
  }
  Write-Output ("  {0}. 仅安装到 .agents 通用目录" -f ($table.Count + 1))
  $answer = Read-Host '输入编号，可用逗号分隔'
  $indexes = @($answer -split '[,， ]+' | Where-Object { $_ })
  $selected = @()
  $fallbackSelected = $false
  foreach ($index in $indexes) {
    $number = 0
    if (-not [int]::TryParse($index, [ref]$number)) { throw "无效选择：$index" }
    if ($number -eq ($table.Count + 1)) { $fallbackSelected = $true; continue }
    if ($number -lt 1 -or $number -gt $table.Count) { throw "无效选择：$index" }
    $selected += $table[$number - 1]
  }
  if ($fallbackSelected) { $selected += Get-AgentsFallbackDefinition }
  return @($selected | Sort-Object Id -Unique)
}

function Get-AgentsFallbackDefinition {
  $config = Read-HarnessConfig
  return [pscustomobject]@{
    Id = [string]$config.fallback.id
    Name = [string]$config.fallback.displayName
    Definition = [pscustomobject]@{ mcp = $config.fallback.mcp; skill = $config.fallback.skill }
    Detected = $true
  }
}

function Get-ExecutablePath {
  param([Parameter(Mandatory)][string]$Name)
  $command = Get-Command $Name -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($null -eq $command) { return '' }
  return [string]$command.Source
}

function Get-DependencyState {
  $python = Get-ExecutablePath 'python'
  if (-not $python) { $python = Get-ExecutablePath 'py' }
  $winget = Get-ExecutablePath 'winget'
  $webView = Test-Path -LiteralPath (Join-Path ${env:ProgramFiles(x86)} 'Microsoft\EdgeWebView\Application')
  $csc = Test-Path -LiteralPath (Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe')
  [pscustomobject]@{
    Python = $python
    Git = Get-ExecutablePath 'git'
    Uv = Get-ExecutablePath 'uv'
    DotNet = Get-ExecutablePath 'dotnet'
    Winget = $winget
    WebView2 = $webView
    Csc = $csc
    Windows = [Environment]::OSVersion.Version.ToString()
  }
}

function Install-UserDependency {
  param([Parameter(Mandatory)][string]$Id, [Parameter(Mandatory)][string]$Name)
  $state = Get-DependencyState
  if (-not $state.Winget) {
    Write-Warning "找不到 winget，无法自动安装 $Name。请手动安装后重新运行。"
    return $false
  }
  Write-Output "正在以当前用户范围安装 $Name ..."
  & $state.Winget install --id $Id --scope user --silent --accept-source-agreements --accept-package-agreements
  if ($LASTEXITCODE -ne 0) {
    Write-Warning "$Name 安装失败，退出码 $LASTEXITCODE"
    return $false
  }
  return $true
}

function Ensure-Dependencies {
  $state = Get-DependencyState
  if (-not $state.Python) {
    if (-not (Install-UserDependency -Id 'Python.Python.3.12' -Name 'Python 3.12')) { throw '缺少 Python，安装无法继续。' }
  }
  $state = Get-DependencyState
  if (-not $state.Git) {
    if (-not (Install-UserDependency -Id 'Git.Git' -Name 'Git')) {
      Write-Warning 'Git 未检测到。只有从源码构建 Anode 时才需要 Git。'
    }
  }
  $state = Get-DependencyState
  if (-not $state.DotNet) {
    if (-not (Install-UserDependency -Id ('Micro' + 'soft.DotNet.SDK.10') -Name '.NET SDK 10')) {
      Write-Warning '.NET SDK 10 未检测到。只有从源码构建 Anode 时才需要它。'
    }
  }
  if (-not $state.WebView2) {
    Write-Warning '未检测到 WebView2 Runtime。SeatFloatView 需要它，请按微软安装提示完成安装后重新运行。'
  }
  if (-not $state.Csc) {
    Write-Warning '未检测到 .NET Framework csc.exe。SeatStream 无法编译。'
  }
  Write-Output ("依赖检查：Python={0}; Git={1}; uv={2}; .NET={3}; WebView2={4}; csc={5}" -f `
    [bool]$state.Python, [bool]$state.Git, [bool]$state.Uv, [bool]$state.DotNet, [bool]$state.WebView2, [bool]$state.Csc)
}

function Invoke-CoreInstall {
  param([switch]$Tests)
  $args = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', (Join-Path $script:RootPath 'Install-ComputerUse.ps1'))
  if ($Tests) { $args += '-RunTests' }
  & powershell.exe @args
  if ($LASTEXITCODE -ne 0) {
    $sourceMissing = @(
      (Join-Path $script:RootPath 'seat-stream\SeatStream.exe'),
      (Join-Path $script:RootPath 'seat-stream\SeatFloatView.exe'),
      (Join-Path $script:RootPath 'child-session-startup-guard\ChildSessionStartupGuard.exe')
    ) | Where-Object { -not (Test-Path -LiteralPath $_ -PathType Leaf) }
    if ($sourceMissing.Count -gt 0) {
      Write-Warning '核心安装器完成构建后源目录产物被清理，立即重建并复制到用户安装目录。'
      foreach ($relative in @('child-session-startup-guard\build.ps1', 'seat-stream\build.ps1')) {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $script:RootPath $relative)
        if ($LASTEXITCODE -ne 0) { throw "运行时构建失败：$relative" }
      }
      Sync-RuntimeFiles
      $script:RuntimeSyncedFromFallback = $true
      return
    }
    throw "核心安装器失败，退出码 $LASTEXITCODE"
  }
}

function Sync-RuntimeFiles {
  New-Item -ItemType Directory -Path $script:InstallRoot -Force | Out-Null
  foreach ($relative in @('seat-stream', 'child-session-startup-guard', 'work')) {
    $source = Join-Path $script:RootPath $relative
    if (Test-Path -LiteralPath $source) {
      $target = Join-Path $script:InstallRoot $relative
      if (Test-Path -LiteralPath $target) { Remove-Item -LiteralPath $target -Recurse -Force }
      New-Item -ItemType Directory -Path $target -Force | Out-Null
      Copy-Item -Path (Join-Path $source '*') -Destination $target -Recurse -Force
    }
  }
  if (-not (Test-Path -LiteralPath $script:RuntimePython -PathType Leaf)) {
    throw "MCP 运行入口复制失败：$script:RuntimePython"
  }
}

function Get-McpEntry {
  return [ordered]@{
    command = (Get-ExecutablePath 'python')
    args = @($script:RuntimePython, '--agent-name', 'Computer Use')
  }
}

function Merge-JsonMcp {
  param([Parameter(Mandatory)][string]$Path, [Parameter(Mandatory)][string]$Section)
  $existing = Read-JsonFile -Path $Path -Default ([pscustomobject]@{})
  if ($null -eq $existing) { $existing = [pscustomobject]@{} }
  $map = @{}
  if ($existing.PSObject.Properties.Name -contains $Section -and $existing.$Section) {
    foreach ($property in $existing.$Section.PSObject.Properties) { $map[$property.Name] = $property.Value }
  }
  $map['cu-seat'] = Get-McpEntry
  $result = [ordered]@{}
  foreach ($property in $existing.PSObject.Properties) { if ($property.Name -ne $Section) { $result[$property.Name] = $property.Value } }
  $result[$Section] = $map
  Backup-FileOnce -Path $Path | Out-Null
  Write-JsonAtomic -Path $Path -Value ([pscustomobject]$result)
}

function Merge-CodexToml {
  $path = Resolve-UserPath '%USERPROFILE%/.codex/config.toml'
  New-Item -ItemType Directory -Path (Split-Path -Parent $path) -Force | Out-Null
  $text = if (Test-Path -LiteralPath $path -PathType Leaf) { Get-Content -LiteralPath $path -Raw -Encoding UTF8 } else { '' }
  $begin = '# >>> computer-use: cu-seat >>>'
  $end = '# <<< computer-use: cu-seat <<<'
  $block = @"
$begin
[mcp_servers.cu-seat]
command = '$((Get-McpEntry).command.Replace("'", "''"))'
args = ['$($script:RuntimePython.Replace("'", "''"))', '--agent-name', 'Computer Use']
$end
"@
  $escapedBegin = [regex]::Escape($begin)
  $escapedEnd = [regex]::Escape($end)
  $pattern = '(?ms)^' + $escapedBegin + '.*?^' + $escapedEnd + '\r?\n?'
  if ($text -match $pattern) { $text = [regex]::Replace($text, $pattern, $block + "`r`n") } else { $text = $text.TrimEnd() + "`r`n`r`n" + $block + "`r`n" }
  Backup-FileOnce -Path $path | Out-Null
  Set-Content -LiteralPath $path -Value $text -Encoding UTF8
}

function Invoke-ClaudeMcpAdd {
  $claude = Get-ExecutablePath 'claude'
  if (-not $claude) { Write-Warning '未找到 claude 命令，Claude Code MCP 配置将写入 .agents 回退目录。'; return $false }
  $oldPreference = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try {
    & $claude mcp remove --scope user cu-seat 2>$null | Out-Null
    & $claude mcp add --scope user --transport stdio cu-seat -- ((Get-McpEntry).command) $script:RuntimePython '--agent-name' 'Computer Use'
    return ($LASTEXITCODE -eq 0)
  }
  finally {
    $ErrorActionPreference = $oldPreference
  }
}

function Install-Skill {
  param([Parameter(Mandatory)][string]$Destination)
  $source = Join-Path $script:RootPath 'skills\cu-seat-mcp'
  if (-not (Test-Path -LiteralPath $source -PathType Container)) { throw "Skill 源目录不存在：$source" }
  $target = Join-Path (Resolve-UserPath $Destination) 'cu-seat-mcp'
  if (Test-Path -LiteralPath $target) { Remove-Item -LiteralPath $target -Recurse -Force }
  New-Item -ItemType Directory -Path (Split-Path -Parent $target) -Force | Out-Null
  New-Item -ItemType Directory -Path $target -Force | Out-Null
  Copy-Item -Path (Join-Path $source '*') -Destination $target -Recurse -Force
  return $target
}

function Install-AgentsFallback {
  $root = Resolve-UserPath '%USERPROFILE%/.agents'
  $skill = Install-Skill -Destination (Join-Path $root 'skills')
  $mcpDir = Join-Path $root 'mcp\cu-seat-mcp'
  New-Item -ItemType Directory -Path $mcpDir -Force | Out-Null
  Copy-Item -LiteralPath (Join-Path $script:RootPath 'seat-stream\seat_mcp_server.py') -Destination $mcpDir -Force
  Copy-Item -LiteralPath (Join-Path $script:RootPath 'seat-stream\seat_daemon.py') -Destination $mcpDir -Force
  $manifest = [ordered]@{
    packageId = $script:PackageId
    mcp = Get-McpEntry
    skill = $skill
    installedAt = [DateTime]::UtcNow.ToString('o')
  }
  Write-JsonAtomic -Path (Join-Path $root 'computer-use\installation.json') -Value $manifest
  return [pscustomobject]@{ Skill = $skill; Mcp = $mcpDir }
}

function Install-Harness {
  param([Parameter(Mandatory)][object]$Item)
  $definition = $Item.Definition
  $mcp = $definition.mcp
  if ($mcp.kind -eq 'codex-toml') { Merge-CodexToml }
  elseif ($mcp.kind -eq 'claude-cli') {
    if (-not (Invoke-ClaudeMcpAdd)) { Install-AgentsFallback | Out-Null }
  }
  elseif ($mcp.kind -eq 'json') { Merge-JsonMcp -Path (Resolve-UserPath $mcp.path) -Section ([string]$mcp.section) }
  elseif ($mcp.kind -eq 'agents-manifest') { Install-AgentsFallback | Out-Null }
  else { throw "未实现的 MCP 配置类型：$($mcp.kind)" }

  if ($definition.skill.kind -eq 'directory') { $skillPath = Install-Skill -Destination $definition.skill.path }
  else { $skillPath = (Install-AgentsFallback).Skill }
  return [pscustomobject]@{ Id = $Item.Id; Name = $Item.Name; Skill = $skillPath; Mcp = $mcp.path; InstalledAt = [DateTime]::UtcNow.ToString('o') }
}

function Read-Manifest {
  return Read-JsonFile -Path $script:ManifestPath -Default $null
}

function Save-Manifest {
  param([Parameter(Mandatory)][object[]]$Harnesses)
  $manifest = [ordered]@{
    schemaVersion = 1
    packageId = $script:PackageId
    installRoot = $script:InstallRoot
    sourceRoot = $script:RootPath
    updatedAt = [DateTime]::UtcNow.ToString('o')
    harnesses = @($Harnesses)
  }
  Write-JsonAtomic -Path $script:ManifestPath -Value $manifest
}

function Confirm-Action {
  param([Parameter(Mandatory)][string]$Message)
  if ($Yes) { return $true }
  return ((Read-Host "$Message [y/N]") -match '^(y|yes|是)$')
}

function Invoke-Install {
  param([switch]$Update)
  if (-not (Confirm-Action $(if ($Update) { '开始更新 Computer Use？' } else { '开始安装 Computer Use？' }))) { return }
  if ($Update -and $Harness.Count -eq 0 -and -not $All) {
    $previous = Read-Manifest
    if ($previous -and $previous.harnesses) { $Harness = @($previous.harnesses | ForEach-Object { [string]$_.Id }) }
  }
  $selected = @(Select-Harnesses -Requested $Harness -SelectAll:$All)
  if ($selected.Count -eq 0) { $selected = @(Get-AgentsFallbackDefinition) }
  Ensure-Dependencies
  Invoke-CoreInstall -Tests:$RunTests
  if (-not $script:RuntimeSyncedFromFallback) { Sync-RuntimeFiles }
  $installed = @()
  foreach ($item in $selected) {
    Write-Output "配置 $($item.Name) ..."
    $installed += Install-Harness -Item $item
  }
  Save-Manifest -Harnesses $installed
  Write-Output "安装完成。安装根目录：$script:InstallRoot"
}

function Remove-JsonMcp {
  param([Parameter(Mandatory)][string]$Path, [Parameter(Mandatory)][string]$Section)
  if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return }
  $existing = Read-JsonFile -Path $Path -Default $null
  if ($null -eq $existing -or -not ($existing.PSObject.Properties.Name -contains $Section)) { return }
  $map = @{}
  foreach ($property in $existing.$Section.PSObject.Properties) { if ($property.Name -ne 'cu-seat') { $map[$property.Name] = $property.Value } }
  $result = [ordered]@{}
  foreach ($property in $existing.PSObject.Properties) { if ($property.Name -ne $Section) { $result[$property.Name] = $property.Value } }
  if ($map.Count -gt 0) { $result[$Section] = $map }
  Backup-FileOnce -Path $Path | Out-Null
  Write-JsonAtomic -Path $Path -Value ([pscustomobject]$result)
}

function Remove-CodexToml {
  $path = Resolve-UserPath '%USERPROFILE%/.codex/config.toml'
  if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return }
  $text = Get-Content -LiteralPath $path -Raw -Encoding UTF8
  $pattern = '(?ms)^# >>> computer-use: cu-seat >>>.*?^# <<< computer-use: cu-seat <<<' + '\r?\n?'
  if ($text -match $pattern) {
    Backup-FileOnce -Path $path | Out-Null
    Set-Content -LiteralPath $path -Value ([regex]::Replace($text, $pattern, '')) -Encoding UTF8
  }
}

function Invoke-Uninstall {
  $manifest = Read-Manifest
  if ($null -eq $manifest) { Write-Output '没有找到 Computer Use 安装清单。'; return }
  if (-not (Confirm-Action '删除 Computer Use 的用户级文件和 harness 配置？')) { return }
  foreach ($item in @($manifest.harnesses)) {
    switch -Regex ([string]$item.Id) {
      '^codex$' { Remove-CodexToml; break }
      '^claude-code$' { $claude = Get-ExecutablePath 'claude'; if ($claude) { & $claude mcp remove --scope user cu-seat 2>$null | Out-Null }; break }
      '^claude-desktop$' { Remove-JsonMcp -Path (Resolve-UserPath '%APPDATA%/Claude/claude_desktop_config.json') -Section 'mcpServers'; break }
      '^cursor$' { Remove-JsonMcp -Path (Resolve-UserPath '%USERPROFILE%/.cursor/mcp.json') -Section 'mcpServers'; break }
      '^vscode-copilot$' { Remove-JsonMcp -Path (Resolve-UserPath '%APPDATA%/Code/User/mcp.json') -Section 'servers'; break }
    }
    if ($item.Skill -and (Test-Path -LiteralPath $item.Skill -PathType Container)) { Remove-Item -LiteralPath $item.Skill -Recurse -Force }
  }
  $fallback = Resolve-UserPath '%USERPROFILE%/.agents'
  foreach ($path in @((Join-Path $fallback 'skills\cu-seat-mcp'), (Join-Path $fallback 'mcp\cu-seat-mcp'), (Join-Path $fallback 'computer-use\installation.json'))) {
    if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Recurse -Force }
  }
  if (Test-Path -LiteralPath $script:InstallRoot) { Remove-Item -LiteralPath $script:InstallRoot -Recurse -Force }
  Remove-Item -LiteralPath $script:ManifestPath -Force -ErrorAction SilentlyContinue
  Write-Output '卸载完成。系统级依赖和 Windows 凭据未自动删除。'
}

function Show-Status {
  $manifest = Read-Manifest
  if ($null -eq $manifest) { Write-Output 'Computer Use 尚未安装。'; return }
  Write-Output ("安装根目录：{0}" -f $manifest.installRoot)
  Write-Output ("更新时间：{0}" -f $manifest.updatedAt)
  foreach ($item in @($manifest.harnesses)) { Write-Output ("- {0}: Skill={1}" -f $item.Id, $item.Skill) }
  Write-Output ("MCP 入口存在：{0}" -f (Test-Path -LiteralPath $script:RuntimePython -PathType Leaf))
}

function Show-Menu {
  Write-Output ''
  Write-Output 'Computer Use 安装向导'
  Write-Output '1. 安装'
  Write-Output '2. 更新'
  Write-Output '3. 卸载'
  Write-Output '4. 查看状态'
  Write-Output '5. 退出'
  switch (Read-Host '请选择') {
    '1' { Invoke-Install }
    '2' { Invoke-Install -Update }
    '3' { Invoke-Uninstall }
    '4' { Show-Status }
    default { return }
  }
}

switch ($Command) {
  'menu' { Show-Menu }
  'install' { Invoke-Install }
  'update' { Invoke-Install -Update }
  'uninstall' { Invoke-Uninstall }
  'status' { Show-Status }
}
