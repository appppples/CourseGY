@echo off
chcp 65001 >nul
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"

set "REPO_URL=https://github.com/appppples/CourseGY.git"
set "BRANCH=main"

echo ========================================================
echo   CourseGY 一键配置 Git 并同步最新版
echo ========================================================
echo.

REM 1. 检查当前目录是否为选课项目目录（防止误放到桌面运行）
if not exist "workbench_server.py" if not exist "web\app.js" (
    echo [错误] 当前文件夹似乎不是 CourseGY 选课项目目录！
    echo        请把本脚本放到包含 workbench_server.py 的文件夹里再双击运行。
    echo.
    pause
    exit /b 1
)

REM 2. 提醒关闭正在运行的工作台
echo [提示] 如果选课工作台正在运行，请先关闭工作台窗口，避免文件占用。
echo.

REM 3. 备份个人选课数据（绝对不会丢失）
for /f %%i in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd_HHmmss"') do set "TS=%%i"
set "BAK_DIR=.backup_before_sync\%TS%"
set "HAS_BAK=0"
for %%F in (workbench_state.json courses_catalog.json curl_input.txt courses_config.py) do (
    if exist "%%F" (
        if "!HAS_BAK!"=="0" (
            mkdir "%BAK_DIR%" >nul 2>&1
            set "HAS_BAK=1"
        )
        copy /y "%%F" "%BAK_DIR%\%%F" >nul
    )
)
if "!HAS_BAK!"=="1" (
    echo [1/4] 已备份你的个人数据到: %BAK_DIR%
    echo       ^(workbench_state.json / courses_catalog.json / curl_input.txt 等均会完整保留^)
) else (
    echo [1/4] 未检测到旧的本地数据文件，跳过备份。
)
echo.

REM 4. 检查或自动安装 Git
call :find_git
if not defined GIT_EXE (
    echo [2/4] 未检测到 Git，正在尝试通过 Windows winget 自动安装 Git...
    where winget >nul 2>&1
    if errorlevel 1 (
        echo [失败] 当前系统未安装 winget，无法自动安装 Git。
        echo        请手动下载安装 Git: https://git-scm.com/download/win
        echo        安装完成后重新双击本脚本即可。
        echo.
        pause
        exit /b 1
    )
    winget install --id Git.Git -e --source winget --accept-package-agreements --accept-source-agreements
    call :find_git
    if not defined GIT_EXE (
        echo [失败] Git 安装似乎未完成，或需要重开终端生效。
        echo        请稍等几秒后重新双击本脚本；若仍失败，请手动安装 Git: https://git-scm.com/download/win
        echo.
        pause
        exit /b 1
    )
    echo [成功] Git 自动安装完成！
) else (
    echo [2/4] 已检测到 Git: !GIT_EXE!
)
echo.

REM 5. 初始化并关联 Git 仓库，拉取最新版代码
echo [3/4] 正在从 GitHub 拉取最新版代码 ^(%REPO_URL%^)...
if not exist ".git" (
    "!GIT_EXE!" init
    if errorlevel 1 goto :git_error
    "!GIT_EXE!" branch -M %BRANCH%
    "!GIT_EXE!" remote add origin %REPO_URL%
    "!GIT_EXE!" config core.autocrlf true
) else (
    "!GIT_EXE!" remote get-url origin >nul 2>&1
    if errorlevel 1 (
        "!GIT_EXE!" remote add origin %REPO_URL%
    )
)

"!GIT_EXE!" fetch origin %BRANCH%
if errorlevel 1 (
    echo.
    echo [失败] 无法连接 GitHub 拉取更新！
    echo        请检查网络，或开启代理后重新双击本脚本。
    echo        你的个人选课数据未被改动，安全无损。
    echo.
    pause
    exit /b 1
)

"!GIT_EXE!" checkout -f -B %BRANCH% origin/%BRANCH%
if errorlevel 1 goto :git_error
"!GIT_EXE!" branch --set-upstream-to=origin/%BRANCH% %BRANCH% >nul 2>&1

echo [成功] 代码已同步到最新版！
"!GIT_EXE!" log -1 --oneline
echo.

REM 6. 检查 Python 依赖是否齐全
echo [4/4] 正在检查 Python 依赖...
set "PY_EXE=python"
if exist "C:\ProgramData\miniconda3\python.exe" set "PY_EXE=C:\ProgramData\miniconda3\python.exe"

"%PY_EXE%" -c "import aiohttp, requests, websockets, rich" >nul 2>&1
if errorlevel 1 (
    echo       检测到缺少依赖，正在自动安装 requirements.txt...
    "%PY_EXE%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [警告] 依赖自动安装失败，请手动执行: %PY_EXE% -m pip install -r requirements.txt
    ) else (
        echo [成功] Python 依赖安装完成！
    )
) else (
    echo       Python 依赖齐全，无需重新安装。
)

echo.
echo ========================================================
echo   全部完成！你的选课方案与课程目录均已保留。
echo   以后每次更新，直接双击本脚本即可一键同步最新版！
echo ========================================================
echo.
pause
exit /b 0

:find_git
set "GIT_EXE="
for /f "delims=" %%G in ('where git 2^>nul') do (
    if not defined GIT_EXE set "GIT_EXE=%%G"
)
if not defined GIT_EXE if exist "C:\Program Files\Git\cmd\git.exe" set "GIT_EXE=C:\Program Files\Git\cmd\git.exe"
if not defined GIT_EXE if exist "%LOCALAPPDATA%\Programs\Git\cmd\git.exe" set "GIT_EXE=%LOCALAPPDATA%\Programs\Git\cmd\git.exe"
if not defined GIT_EXE if exist "C:\Program Files (x86)\Git\cmd\git.exe" set "GIT_EXE=C:\Program Files (x86)\Git\cmd\git.exe"
exit /b 0

:git_error
echo.
echo [失败] Git 同步过程出错，请确认工作台已关闭后重试。
echo        你的个人数据已备份在 %BAK_DIR%（如有）。
echo.
pause
exit /b 1
