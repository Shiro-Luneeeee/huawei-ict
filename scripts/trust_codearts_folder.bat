@echo off
set PYTHONUTF8=1
pushd "%~dp0.."
echo ============================================================
echo   首次使用华为云 CodeArts CLI 目录信任向导
echo   当前待信任目录：%CD%
echo   弹出界面后请选择「信任文件夹 / Trust」并回车，完成后按 Ctrl+C 关闭即可
echo ============================================================
for /f "usebackq eol=# tokens=1,* delims==" %%A in (".env") do (
  if not "%%B"=="" set "%%A=%%B"
)
if exist "%CD%\.local-tools\codearts\bin\codearts.exe" (
  "%CD%\.local-tools\codearts\bin\codearts.exe" "%CD%"
) else (
  "%USERPROFILE%\.codeartsdoer\installers\bin\codearts.exe" "%CD%"
)
popd
pause
