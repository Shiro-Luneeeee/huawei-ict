@echo off
set "ROOT=%~dp0.."
set "EXT=%ROOT%\browser_ext"
set "PROFILE=%ROOT%\data\_edge_ext_profile"
echo 正在启动已预载「声伴网页去噪插件」的浏览器演示窗口...
if exist "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" (
  start "" "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" ^
    --user-data-dir="%PROFILE%" ^
    --load-extension="%EXT%" ^
    --no-first-run ^
    --no-default-browser-check ^
    "http://127.0.0.1:18766/demo_shop.html"
) else (
  start "" "C:\Program Files\Google\Chrome\Application\chrome.exe" ^
    --user-data-dir="%PROFILE%" ^
    --load-extension="%EXT%" ^
    --no-first-run ^
    --no-default-browser-check ^
    "http://127.0.0.1:18766/demo_shop.html"
)
