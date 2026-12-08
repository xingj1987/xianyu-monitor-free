@echo off
chcp 65001 >nul
title 闲鱼监控免费版
set "ROOT=%~dp0"
set "XMP_DATA_DIR=%ROOT%data"
echo ============================================
echo   闲鱼监控免费版 正在启动...
echo   后台地址: http://127.0.0.1:8000
echo   首次启动会在本窗口显示管理员密码，
echo   同时写入 data\admin_password.txt
echo   监控期间请保持本窗口打开，关闭即停止。
echo ============================================
start "" http://127.0.0.1:8000
cd /d "%ROOT%"
"%ROOT%python\python.exe" -m app.main
pause
