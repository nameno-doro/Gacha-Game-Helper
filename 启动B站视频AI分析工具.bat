@echo off
setlocal
cd /d "%~dp0"
python "%~dp0bilibili_video_analyzer_tool.py"
if errorlevel 1 pause
