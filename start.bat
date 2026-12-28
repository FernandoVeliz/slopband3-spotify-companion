@echo off
title slopband3 Spotify Companion
cd /d "%~dp0"

where python >nul 2>&1
if %errorlevel%==0 (
    python server.py
    goto :end
)

where py >nul 2>&1
if %errorlevel%==0 (
    py -3 server.py
    goto :end
)

echo Python 3 was not found in PATH.
echo Please install Python 3 from the Microsoft Store or python.org.
pause

:end
