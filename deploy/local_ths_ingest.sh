#!/bin/bash
# layer-lab · 本地 Windows THS 日线增量（对齐服务器 deploy/ths_ingest_daily.sh）
# 服务器 cron 参考：0 21-23 * * 1-5 bash /root/layer-lab/deploy/ths_ingest_daily.sh
# 本地路径不同：--history-dir / --dump / --cache / --append-dir / --state / --cursor 全部显式传。
set -u
REPO="/d/Sanchez/AI/GithubProjects/layer-lab"
LOG="$REPO/.tmp_int_data/local_ths_daily.log"
PY="D:/Sanchez/AI/GithubProjects/layer-lab/backend/.venv/Scripts/python.exe"
D="D:/Sanchez/AI/TraeProjects/quan_quant/data"
Q="D:/Sanchez/AI/TraeProjects/quan_quant"

echo "===== $(date '+%F %T') local ths daily start =====" >> "$LOG"
cd "$REPO" || exit 1
"$PY" deploy/ths_ingest_daily.py --scope all \
  --history-dir "$D" \
  --dump "$D/ths_daily_k_full.parquet" \
  --cache "$D/ths_daily_quan.parquet" \
  --append-dir "$Q/.ths_ingest_append" \
  --state "$Q/.ths_ingest_state.json" \
  --cursor "$Q/.ths_ingest_cursor.json" >> "$LOG" 2>&1
RC=$?
echo "===== $(date '+%F %T') local ths daily done rc=$RC =====" >> "$LOG"
exit "$RC"
