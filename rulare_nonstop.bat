@echo off
cd /d "%USERPROFILE%\semnale-copier"
:loop
"%USERPROFILE%\python312\python.exe" main.py
echo.
echo Botul s-a oprit - repornesc in 10 secunde... (inchide fereastra ca sa-l opresti de tot)
timeout /t 10 /nobreak ^>nul
goto loop
