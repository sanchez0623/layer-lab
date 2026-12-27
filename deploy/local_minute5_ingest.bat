@echo off
rem layer-lab local Windows 5m baostock ingest (mirrors server deploy/ll_quan_minute5.sh)
rem server cron: 0 1,2 * * 2-6 bash /root/layer-lab/deploy/ll_quan_minute5.sh
setlocal
set REPO=D:\Sanchez\AI\GithubProjects\layer-lab
set PY=%REPO%\backend\.venv\Scripts\python.exe
set D=D:\Sanchez\AI\TraeProjects\quan_quant\data
set LOG=%REPO%\.tmp_int_data\local_minute5.log
cd /d "%REPO%"
echo ===== %date% %time% local minute5 start ===== >> "%LOG%"
"%PY%" deploy\ll_quan_minute5.py --history-dir "%D%" --resume >> "%LOG%" 2>&1
set RC=%errorlevel%
echo ===== %date% %time% local minute5 done rc=%RC% ===== >> "%LOG%"
endlocal & exit /b %RC%
