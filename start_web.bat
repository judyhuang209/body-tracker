@echo off
cd /d "%~dp0"
py web_app.py
if errorlevel 1 pause
