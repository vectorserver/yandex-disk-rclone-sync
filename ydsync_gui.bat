@echo off
chcp 65001 >nul
rem Лаунчер GUI-приложения синхронизации Яндекс Диска.
rem Запускает Python-скрипт без окна консоли (pythonw).

set "PYW=C:\Python315\pythonw.exe"
if not exist "%PYW%" set "PYW=pythonw"

start "" "%PYW%" "%~dp0ydsync_gui.py"
