@echo off
chcp 65001 >nul
setlocal EnableExtensions

title NeoTTS 白屏一键修复工具 (JS MIME 修复)

echo ============================================================
echo   NeoTTS 0.2.5 首次启动白屏 - 一键修复脚本
echo ============================================================
echo.
echo [说明] 部分 Windows 系统中 .js 的 MIME 类型被第三方软件改成了
echo        text/plain，导致 NeoTTS 界面脚本被拦截而白屏。
echo        本脚本将把 .js / .mjs / .css 的 MIME 类型恢复为标准值，
echo        不会修改 NeoTTS 程序文件，也不会影响其他软件使用。
echo.

echo [1/3] 正在检查当前系统配置...
reg query "HKCR\.js" /v "Content Type" 2>nul
if errorlevel 1 (
    echo   HKCR\.js 当前未设置 Content Type
)
echo.

echo [2/3] 正在为当前用户写入标准 MIME 类型...
reg add "HKCU\Software\Classes\.js" /v "Content Type" /t REG_SZ /d "text/javascript" /f >nul
if errorlevel 1 (
    echo [错误] 写入 HKCU\Software\Classes\.js 失败。
    goto :failed
)
reg add "HKCU\Software\Classes\.mjs" /v "Content Type" /t REG_SZ /d "text/javascript" /f >nul
reg add "HKCU\Software\Classes\.css" /v "Content Type" /t REG_SZ /d "text/css" /f >nul

:: 若当前以管理员身份运行，同步修复全局注册表项，避免部分环境回退到 HKLM
net session >nul 2>&1
if not errorlevel 1 (
    echo   检测到管理员权限，同步修复全局 HKLM 配置...
    reg add "HKLM\SOFTWARE\Classes\.js" /v "Content Type" /t REG_SZ /d "text/javascript" /f >nul
    reg add "HKLM\SOFTWARE\Classes\.mjs" /v "Content Type" /t REG_SZ /d "text/javascript" /f >nul
    reg add "HKLM\SOFTWARE\Classes\.css" /v "Content Type" /t REG_SZ /d "text/css" /f >nul
)
echo.

echo [3/3] 正在验证修复结果...
reg query "HKCR\.js" /v "Content Type" 2>nul | findstr /I "text/javascript application/javascript" >nul
if errorlevel 1 (
    echo [警告] 修复后读取 HKCR\.js 仍未生效，当前值如下：
    reg query "HKCR\.js" /v "Content Type" 2>nul
    echo.
    echo 请尝试：右键点击本脚本，选择「以管理员身份运行」。
    goto :failed
)

echo.
echo ============================================================
echo   修复成功！
echo   请先完全关闭正在运行的 NeoTTS，然后重新启动即可正常显示。
echo ============================================================
echo.
pause
exit /b 0

:failed
echo.
echo ============================================================
echo   修复未完成，请将本窗口截图发给开发者排查。
echo ============================================================
echo.
pause
exit /b 1
