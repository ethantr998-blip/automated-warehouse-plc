@echo off
title Automated Warehouse Web WMS (S7-1500)
echo Open http://127.0.0.1:8080 in your browser
python "%~dp0server.py" --host 127.0.0.1 --port 8080 --plc-ip 192.168.0.1 --db 1
pause
