$ErrorActionPreference = 'Stop'
$rdpKey = 'HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server\WinStations\RDP-Tcp'
$backup = Join-Path $PSScriptRoot 'rdp-tcp-before-fix.reg'
reg.exe export 'HKLM\SYSTEM\CurrentControlSet\Control\Terminal Server\WinStations\RDP-Tcp' $backup /y
Remove-ItemProperty -Path $rdpKey -Name 'SSLCertificateSHA1Hash' -Force -ErrorAction SilentlyContinue
Restart-Service -Name TermService -Force
Start-Sleep -Seconds 3
Get-Service TermService
if (Get-ItemProperty $rdpKey -Name SSLCertificateSHA1Hash -ErrorAction SilentlyContinue) { throw 'RDP certificate binding still exists' }
Write-Host 'RDP certificate binding fixed.' -ForegroundColor Green
