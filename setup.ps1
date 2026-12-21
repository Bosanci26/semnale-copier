# Setup copiator semnale pe VPS Windows - face tot singur.
$ErrorActionPreference = "Stop"
Write-Host "==== 1/4 Instalez Python 3.12 ====" -ForegroundColor Cyan
$py = "$env:TEMP\py.exe"
Invoke-WebRequest "https://www.python.org/ftp/python/3.12.8/python-3.12.8-amd64.exe" -OutFile $py
Unblock-File $py   # scoate blocajul SmartScreen (fisier de pe internet)
Start-Process $py -ArgumentList "/quiet InstallAllUsers=0 PrependPath=1 Include_pip=1 SimpleInstall=1" -Wait
$python = "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe"
if (-not (Test-Path $python)) { $python = "python" }

Write-Host "==== 2/4 Descarc codul copiatorului ====" -ForegroundColor Cyan
$dest = "$env:USERPROFILE\semnale-copier"
Invoke-WebRequest "https://github.com/Bosanci26/semnale-copier/archive/refs/heads/main.zip" -OutFile "$env:TEMP\copier.zip"
if (Test-Path "$env:TEMP\copier_x") { Remove-Item "$env:TEMP\copier_x" -Recurse -Force }
Expand-Archive "$env:TEMP\copier.zip" -DestinationPath "$env:TEMP\copier_x" -Force
New-Item -ItemType Directory -Force -Path $dest | Out-Null
Copy-Item "$env:TEMP\copier_x\semnale-copier-main\*" $dest -Recurse -Force

Write-Host "==== 3/4 Instalez bibliotecile Python ====" -ForegroundColor Cyan
& $python -m pip install --upgrade pip
& $python -m pip install -r "$dest\requirements.txt"

Write-Host "==== 4/4 Descarc MetaTrader 5 (RoboForex) pe Desktop ====" -ForegroundColor Cyan
try {
  Invoke-WebRequest "https://download.mql5.com/cdn/web/roboforex.ltd/mt5/roboforex5setup.exe" -OutFile "$env:USERPROFILE\Desktop\mt5setup.exe"
  Unblock-File "$env:USERPROFILE\Desktop\mt5setup.exe"
  Write-Host "MT5 descarcat pe Desktop: mt5setup.exe"
} catch {
  Write-Host "Nu am putut descarca MT5 automat - il iei de pe site-ul RoboForex (butonul Download terminal)." -ForegroundColor Yellow
}

Write-Host ""
Write-Host "================ GATA SETUP ================" -ForegroundColor Green
Write-Host "Codul e in: $dest"
Write-Host "Urmeaza: ruleaza mt5setup.exe de pe Desktop, logheaza-te pe contul demo RoboForex, apoi spune-i lui Claude."
