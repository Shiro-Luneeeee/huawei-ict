@echo off
set PYTHONUTF8=1
cd /d "%~dp0"
echo ============================================================
echo   声伴 (Shengban) 本地便携视障电脑助手 - 启动中...
echo ============================================================
if exist "%~dp0.venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" -m app.main %*
) else (
    echo Project Python environment not found. Run: python -m venv .venv
    echo Then run: .venv\Scripts\python.exe -m pip install -r requirements.txt
)
pause
