#!/bin/bash
# layer-lab · 5m baostock 独立夜槽（最小止血 P0）
# 用法：bash /root/layer-lab/deploy/ll_quan_minute5.sh [--resume]
# - 与 THS 日线槽解耦：同样用 /tmp/baostock.lock 防 baostock 并发；拿不到即写 pending 退出
set -u
LOG=/root/ll-quan/minute5.log
LOCK=/tmp/baostock.lock
PENDING=/srv/data/quan/.minute5_pending.json
mkdir -p "$(dirname "$LOG")"

exec 9>"$LOCK"
if ! flock -n 9; then
  echo "$(date '+%F %T') baostock 会话锁被占，5m 槽跳过（写 pending 次日优先补）" >> "$LOG"
  printf '{"reason":"baostock_lock_busy","updated_at":"%s"}\n' "$(date '+%F %T')" > "$PENDING"
  exit 0
fi

if [ -f /root/ll-quan/oom_protect.sh ]; then
  . /root/ll-quan/oom_protect.sh
  protect_oom
fi

echo "===== $(date '+%F %T') minute5 start =====" >> "$LOG"
/usr/bin/python3.11 /root/layer-lab/deploy/ll_quan_minute5.py --resume "$@" >> "$LOG" 2>&1
RC=$?
echo "===== $(date '+%F %T') minute5 done rc=$RC =====" >> "$LOG"
exit "$RC"
