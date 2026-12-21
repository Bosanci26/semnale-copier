# Pune botul si MT5 sa porneasca automat la fiecare logare pe VPS.
$sh = New-Object -ComObject WScript.Shell
$startup = "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Startup"

# botul (cu repornire automata la cadere)
$l = $sh.CreateShortcut("$startup\CopiatorSemnale.lnk")
$l.TargetPath = "$env:USERPROFILE\semnale-copier\rulare_nonstop.bat"
$l.WorkingDirectory = "$env:USERPROFILE\semnale-copier"
$l.Save()
Write-Host "Bot adaugat la pornire." -ForegroundColor Green

# MetaTrader 5
$mt5 = Get-ChildItem "C:\Program Files","C:\Program Files (x86)" -Recurse -Filter terminal64.exe -ErrorAction SilentlyContinue | Select-Object -First 1
if ($mt5) {
  $m = $sh.CreateShortcut("$startup\MT5.lnk")
  $m.TargetPath = $mt5.FullName
  $m.Save()
  Write-Host ("MT5 adaugat la pornire: " + $mt5.FullName) -ForegroundColor Green
} else {
  Write-Host "Nu am gasit terminal64.exe - adauga MT5 manual la pornire (Startup)." -ForegroundColor Yellow
}

Write-Host ""
Write-Host "GATA. La fiecare logare pe VPS pornesc singure MT5 + botul, iar botul se reporneste daca pica." -ForegroundColor Cyan
Write-Host "Ca sa porneasca si dupa un RESTART al VPS-ului fara sa te loghezi tu: activeaza auto-logon (comanda netplwiz)."
