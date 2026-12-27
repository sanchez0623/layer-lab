@echo off
rem layer-lab local backend start (ths source, real local data)
setlocal
set REPO=D:\Sanchez\AI\GithubProjects\layer-lab
set WB_DAILY_SOURCE=ths
set WB_DATA_DIR=%REPO%\backend\data
cd /d "%REPO%\backend"
"%REPO%\backend\.venv\Scripts\python.exe" -m uvicorn app.main:app --host 127.0.0.1 --port 8010 --log-level warning
endlocal
