@echo off
rem Dupa o repornire VPS-ul intra singur in cont. Dupa 3 minute blocheaza ecranul, iar MT5 si botul merg mai departe.
rem Daca intri tu prin Windows App, nu face nimic.
if /i not "%SESSIONNAME%"=="Console" exit
timeout /t 180 /nobreak >nul
rundll32.exe user32.dll,LockWorkStation
exit
