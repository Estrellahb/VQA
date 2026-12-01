@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PATH=%~dp0runtime\ffmpeg;%PATH%"
if exist "%~dp0runtime\python\python.exe" goto bundled
py -3 -X utf8 "%~dp0desktop\windows_media.py" || goto failed
py -3 -X utf8 "%~dp0desktop\panel.py" || goto failed
exit /b 0
:bundled
"%~dp0runtime\python\python.exe" -X utf8 "%~dp0desktop\windows_media.py" || goto failed
"%~dp0runtime\python\python.exe" -X utf8 "%~dp0desktop\panel.py" || goto failed
exit /b 0
:failed
pause
exit /b 1
