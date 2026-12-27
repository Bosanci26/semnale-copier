# Setup copiator semnale pe VPS Windows - Python portabil (fara instalator, fara elevare).
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"   # fara bare de progres zgomotoase

Write-Host "==== 1/5 Python portabil 3.12 ====" -ForegroundColor Cyan
$pydir = "$env:USERPROFILE\python312"
$python = "$pydir\python.exe"
if (Test-Path $python) {
  Write-Host "Python deja instalat, sar peste descarcare."
} else {
  $zip = "$env:TEMP\pyembed.zip"
  Invoke-WebRequest "https://www.python.org/ftp/python/3.12.8/python-3.12.8-embed-amd64.zip" -OutFile $zip
  Expand-Archive $zip -DestinationPath $pydir -Force
}

Write-Host "==== 2/5 Pregatesc Python pentru pip ====" -ForegroundColor Cyan
# fac Python-ul portabil sa vada pachetele instalate cu pip
$pth = (Get-ChildItem "$pydir\python*._pth" | Select-Object -First 1).FullName
@"
python312.zip
.
Lib\site-packages
import site
"@ | Set-Content -Encoding ASCII $pth
Invoke-WebRequest "https://bootstrap.pypa.io/get-pip.py" -OutFile "$env:TEMP\get-pip.py"
& $python "$env:TEMP\get-pip.py" -q --no-warn-script-location *> $null
& $python -m pip install setuptools wheel -q --no-warn-script-location *> $null

Write-Host "==== 3/5 Descarc codul copiatorului ====" -ForegroundColor Cyan
$dest = "$env:USERPROFILE\semnale-copier"
Invoke-WebRequest "https://github.com/Bosanci26/semnale-copier/archive/refs/heads/main.zip" -OutFile "$env:TEMP\copier.zip"
if (Test-Path "$env:TEMP\copier_x") { Remove-Item "$env:TEMP\copier_x" -Recurse -Force }
Expand-Archive "$env:TEMP\copier.zip" -DestinationPath "$env:TEMP\copier_x" -Force
New-Item -ItemType Directory -Force -Path $dest | Out-Null
Copy-Item "$env:TEMP\copier_x\semnale-copier-main\*" $dest -Recurse -Force

Write-Host "==== 4/5 Instalez bibliotecile Python ====" -ForegroundColor Cyan
& $python -m pip install -r "$dest\requirements.txt" -q --no-warn-script-location

# gpt-5.1 citea gresit graficele -> gpt-5.5 (in .env-ul existent)
if (Test-Path "$dest\.env") {
  $c = [IO.File]::ReadAllText("$dest\.env")
  if ($c.Contains("openai/gpt-5.1")) { [IO.File]::WriteAllText("$dest\.env", $c.Replace("openai/gpt-5.1", "openai/gpt-5.5")); Write-Host "Model schimbat: gpt-5.5" }
}

# risc 8% pe trade, cerut de Lucian 23 dec (schimba doar valorile vechi 3/5)
if (Test-Path "$dest\.env") {
  $c = [IO.File]::ReadAllText("$dest\.env")
  $n = $c -replace '(?m)^MAX_LOT=1(\.0)?(\r?)$','MAX_LOT=50$2' -replace '(?m)^RISC_CA_EL=(nu|da)(\r?)$','RISC_CA_EL=live$2' -replace '(?m)^RISK_ALT=3(\r?)$','RISK_ALT=2$1' -replace '(?m)^RISK_MIN=3(\r?)$','RISK_MIN=8$1' -replace '(?m)^RISK_MAX=5(\r?)$','RISK_MAX=8$1' -replace '(?m)^RISK_VIDEO=3(\r?)$','RISK_VIDEO=8$1'
  if ($n -ne $c) { [IO.File]::WriteAllText("$dest\.env", $n); Write-Host "Setarile de risc au fost aduse la zi" }
}

# cheia Groq (transcrierea video-urilor) - o cere o singura data
$envf = "$dest\.env"
if ((Test-Path $envf) -and -not (Select-String -Path $envf -Pattern '^GROQ_API_KEY=\S' -Quiet)) {
  $g = (Read-Host "Lipeste cheia Groq (gsk_...) si apasa Enter").Trim()
  if ($g) { Add-Content -Path $envf -Value "`r`nGROQ_API_KEY=$g" -Encoding ASCII; Write-Host "Cheia Groq salvata." -ForegroundColor Green }
}

Write-Host "==== 5/5 MetaTrader 5 ====" -ForegroundColor Cyan
$ok = Test-Path "$env:USERPROFILE\Desktop\mt5setup.exe"
if ($ok) { Write-Host "MT5 deja descarcat, sar peste." }
if (-not $ok) { foreach ($u in @(
  "https://download.mql5.com/cdn/web/roboforex.ltd/mt5/roboforex5setup.exe",
  "https://download.mql5.com/cdn/web/metaquotes.software.corp/mt5/mt5setup.exe"
)) {
  try { Invoke-WebRequest $u -OutFile "$env:USERPROFILE\Desktop\mt5setup.exe"; Unblock-File "$env:USERPROFILE\Desktop\mt5setup.exe"; $ok = $true; break } catch {}
} }
if (-not $ok) { Write-Host "MT5 nu s-a descarcat - il iei de pe site-ul RoboForex." -ForegroundColor Yellow }

Write-Host ""
Write-Host "================ GATA SETUP ================" -ForegroundColor Green
Write-Host "Cod: $dest"
Write-Host "Python portabil: $python"
Write-Host "Gata. Poti rula verificare.bat sau rulare_nonstop.bat."
