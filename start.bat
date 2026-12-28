@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  echo 未找到虚拟环境，请先执行：
  echo   python -m venv .venv
  echo   .venv\Scripts\python.exe -m pip install -r requirements.txt
  pause
  exit /b 1
)

rem 已在运行则静默退出，避免重复启动占用端口
".venv\Scripts\python.exe" -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:18901/admin/api/state',timeout=1.5); sys.exit(0)" >nul 2>&1
if not errorlevel 1 exit /b 0

rem 后台无窗口启动（DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW）
".venv\Scripts\python.exe" -c "import subprocess; f=open('data/start.out.log','ab'); subprocess.Popen([r'.venv\Scripts\pythonw.exe','-u','app.py'],stdin=subprocess.DEVNULL,stdout=f,stderr=subprocess.STDOUT,creationflags=0x00000008|0x00000200|0x08000000,close_fds=True)"
