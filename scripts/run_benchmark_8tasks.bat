@echo off
pushd "%~dp0.."
echo ============================================================
echo   Shengban v7.1 Live Desktop Benchmark (T1 - T9)
echo   Tip: Close running run_shengban.bat first to avoid pipe clash.
echo ============================================================
python scripts\benchmark_live_tasks.py %*
echo.
pause
popd
