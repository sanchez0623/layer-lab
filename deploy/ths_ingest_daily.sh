#!/bin/bash
# layer-lab · THS 日线权威主链夜间增量（最小止血 P0）
# 用法：bash /root/layer-lab/deploy/ths_ingest_daily.sh
# - 会话锁 /tmp/baostock.lock 与 5m 夜共用：baostock 禁并发，拿不到锁即写 pending 并退出（不饿死）
# - WB_THS_DAILY_CACHE 由 docker volume Mountpoint 显式解析，绝不靠同目录推导
set -u
LOG=/root/ll-quan/ths_daily.log
LOCK=/tmp/baostock.lock
PENDING=/srv/data/quan/.ths_ingest_pending.json
MOUNT=$(docker volume inspect -f '{{.Mountpoint}}' deploy_layerlab-data) || exit 1
export WB_THS_DAILY_CACHE="${MOUNT}/ths_daily_quan.parquet"

exec 9>"$LOCK"
if ! flock -n 9; then
  echo "$(date '+%F %T') baostock 会话锁被占，THS 日线槽跳过（写 pending 次日优先补）" >> "$LOG"
  printf '{"reason":"baostock_lock_busy","updated_at":"%s"}\n' "$(date '+%F %T')" > "$PENDING"
  exit 0
fi

if [ -f /root/ll-quan/oom_protect.sh ]; then
  . /root/ll-quan/oom_protect.sh
  protect_oom
fi

echo "===== $(date '+%F %T') ths daily start =====" >> "$LOG"
/usr/bin/python3.11 /root/layer-lab/deploy/ths_ingest_daily.py --scope all "$@" >> "$LOG" 2>&1
RC=$?
echo "===== $(date '+%F %T') ths daily done rc=$RC =====" >> "$LOG"
rm -f "$PENDING"
exit "$RC"
