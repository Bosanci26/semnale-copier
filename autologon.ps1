# VPS-ul intra singur in cont dupa o repornire, ca MT5 si botul sa porneasca fara nimeni.
# Parola o scrie Lucian in fereastra Windows; scriptul nu o vede si nu o salveaza.
$ErrorActionPreference = "Stop"
$k = "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\PasswordLess\Device"
if (-not (Test-Path $k)) { New-Item -Path $k -Force | Out-Null }
Set-ItemProperty -Path $k -Name DevicePasswordLessBuildVersion -Value 0 -Type DWord   # arata casuta in netplwiz
$sh = New-Object -ComObject WScript.Shell
$l = $sh.CreateShortcut("$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Startup\Blocare.lnk")
$l.TargetPath = "$env:USERPROFILE\semnale-copier\blocare.bat"
$l.WindowStyle = 7
$l.Save()
Write-Host "Gata. In fereastra care se deschide: alege Administrator, scoate bifa de sus, apasa Apply si scrie parola de doua ori." -ForegroundColor Green
Start-Process netplwiz
