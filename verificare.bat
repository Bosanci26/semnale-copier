@echo off
cd /d "%USERPROFILE%\semnale-copier"
"%USERPROFILE%\python312\python.exe" verificare.py
start notepad verificare.txt
pause
