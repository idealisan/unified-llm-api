@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [错误] 未找到 .venv，请先创建虚拟环境并安装依赖：
    echo   python -m venv .venv
    echo   .venv\Scripts\pip install -r requirements.txt
    pause
    exit /b 1
)

echo 正在启动管理界面与网关...
echo 管理界面: http://127.0.0.1:2766/ui/
echo 模仿接口: 由配置决定（默认 vLLM 8000）；即使端口被占用，管理界面仍可使用。
echo.

rem 延迟打开浏览器，等待服务启动
start "" cmd /c "timeout /t 2 /nobreak >nul & start http://127.0.0.1:2766/ui/"

.venv\Scripts\python.exe -m unify_llm_api --admin-port 2766

pause
