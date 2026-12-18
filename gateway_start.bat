@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动ComfyUI中转网关(使用系统Python)
python app.py
pause