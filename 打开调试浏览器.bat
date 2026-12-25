@echo off
chcp 65001 >nul
set "PROFILE_DIR=%~dp0.browser_profile"
set "TARGET_URL=https://jwxk.jnu.edu.cn"

set "BROWSER="
if exist "D:\Cent Browser\CentBrowser\Application\chrome.exe" set "BROWSER=D:\Cent Browser\CentBrowser\Application\chrome.exe"
if not defined BROWSER if exist "C:\Program Files\Google\Chrome\Application\chrome.exe" set "BROWSER=C:\Program Files\Google\Chrome\Application\chrome.exe"
if not defined BROWSER if exist "C:\Program Files (x86)\Google\Chrome\Application\chrome.exe" set "BROWSER=C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"
if not defined BROWSER if exist "%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe" set "BROWSER=%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"
if not defined BROWSER if exist "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" set "BROWSER=C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
if not defined BROWSER if exist "C:\Program Files\Microsoft\Edge\Application\msedge.exe" set "BROWSER=C:\Program Files\Microsoft\Edge\Application\msedge.exe"

if not defined BROWSER (
    echo [错误] 未找到 Chrome / Cent Browser / Edge，请手动修改脚本中的浏览器路径。
    pause
    exit /b 1
)

echo [*] 启动调试浏览器 (CDP 端口 9222):
echo     %BROWSER%
echo     数据目录: %PROFILE_DIR%
echo [*] 打开后正常登录暨大教务系统即可，脚本会自动获取 Cookie 和 Token！

start "" "%BROWSER%" --remote-debugging-port=9222 --user-data-dir="%PROFILE_DIR%" --no-first-run --no-default-browser-check "%TARGET_URL%"
