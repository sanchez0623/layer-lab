@echo off
rem layer-lab local Windows THS daily incremental (mirrors server deploy/ths_ingest_daily.sh)
rem server cron: 0 21-23 * * 1-5 bash /root/layer-lab/deploy/ths_ingest_daily.sh
setlocal
set REPO=D:\Sanchez\AI\GithubProjects\layer-lab
set PY=%REPO%\backend\.venv\Scripts\python.exe
set D=D:\Sanchez\AI\TraeProjects\quan_quant\data
set Q=D:\Sanchez\AI\TraeProjects\quan_quant
set LOG=%REPO%\.tmp_int_data\local_ths_daily.log
cd /d "%REPO%"
echo ===== %date% %time% local ths daily start ===== >> "%LOG%"
"%PY%" deploy\ths_ingest_daily.py --scope all --history-dir "%D%" --dump "%D%\ths_daily_k_full.parquet" --cache "%D%\ths_daily_quan.parquet" --append-dir "%Q%\.ths_ingest_append" --state "%Q%\.ths_ingest_state.json" --cursor "%Q%\.ths_ingest_cursor.json" >> "%LOG%" 2>&1
set RC=%errorlevel%
echo ===== %date% %time% local ths daily done rc=%RC% ===== >> "%LOG%"
endlocal & exit /b %RC%
