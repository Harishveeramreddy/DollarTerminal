@echo off
setlocal EnableDelayedExpansion
cd /d C:\HARISH\Bot_v1

echo === VERSIONS ===
echo --- py ---
py --version 2>&1
echo --- python ---
python --version 2>&1
echo --- node ---
node --version 2>&1
echo --- npm ---
npm --version 2>&1
echo --- uv ---
uv --version 2>&1
echo --- py -m uv ---
py -m uv --version 2>&1

echo === PORTS ===
netstat -ano | findstr ":5432 :6379 :8000 :5173 :8765"

echo === DONE CHECK ===
exit /b 0
