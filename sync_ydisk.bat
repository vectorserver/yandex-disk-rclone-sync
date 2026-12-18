@echo off
chcp 65001 >nul
title Yandex Disk - СИНХРОНИЗАЦИЯ D:\YD\YandexDisk -> ydisk:

rem ============================================================
rem  Зеркальная синхронизация (sync) локальной папки с Яндекс Диском.
rem  ВНИМАНИЕ: режим sync удаляет в облаке файлы, удалённые на ПК!
rem  Перед первым запуском рекомендуется выполнить dry_run_ydisk.bat
rem ============================================================

set "SRC=D:\YD\YandexDisk"
set "DST=ydisk:"
set "LOG=D:\YD\rclone\sync.log"

echo ============================================================
echo  СИНХРОНИЗАЦИЯ (sync)
echo  Источник : %SRC%
echo  Назнач.  : %DST%
echo  Лог      : %LOG%
echo ============================================================
echo.

rclone sync "%SRC%" "%DST%" --progress --tpslimit 5 --log-file "%LOG%" --log-level INFO --exclude "desktop.ini" --exclude "Thumbs.db" --exclude "~$*"

echo.
echo ============================================================
echo  Синхронизация завершена. Код возврата rclone: %ERRORLEVEL%
echo  Подробный лог: %LOG%
echo ============================================================
pause
