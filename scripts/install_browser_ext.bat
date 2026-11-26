@echo off
setlocal
set "EXT_DIR=%~dp0..\browser_ext"
for %%I in ("%EXT_DIR%") do set "EXT_DIR=%%~fI"

echo ============================================================
echo   声伴浏览器扩展 - 一键安装到日常 Chrome / Edge
echo ============================================================
echo.
echo 扩展文件夹路径已自动复制到剪贴板：
echo   %EXT_DIR%
echo %EXT_DIR%| clip
echo.
echo 请按以下 3 步完成安装（仅需一次，以后永久生效）：
echo   1. 在刚打开的扩展管理页右上角，打开【开发者模式】开关；
echo   2. 点击左上角【加载已解压的扩展程序 / 加载解压缩的扩展】；
echo   3. 在弹出窗口的地址栏按 Ctrl+V 粘贴路径，点击【选择文件夹】。
echo.
echo 安装完成后，浏览器右上角会出现松石青色声伴图标：
echo   - 显示 ON 代表已自动连上声伴主程序；
echo   - 之后在任何网页按住空格问声伴，都会直接读懂真实网页内容！
echo ============================================================
echo.

if exist "C:\Program Files\Google\Chrome\Application\chrome.exe" (
    start "" "C:\Program Files\Google\Chrome\Application\chrome.exe" "chrome://extensions/"
) else if exist "C:\Program Files (x86)\Google\Chrome\Application\chrome.exe" (
    start "" "C:\Program Files (x86)\Google\Chrome\Application\chrome.exe" "chrome://extensions/"
) else if exist "%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe" (
    start "" "%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe" "chrome://extensions/"
) else if exist "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" (
    start "" "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" "edge://extensions/"
) else if exist "C:\Program Files\Microsoft\Edge\Application\msedge.exe" (
    start "" "C:\Program Files\Microsoft\Edge\Application\msedge.exe" "edge://extensions/"
)

explorer.exe /select,"%EXT_DIR%\manifest.json"
pause
