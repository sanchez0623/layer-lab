#!/bin/bash
# layer-lab · 5m baostock 独立夜槽（最小止血 P0）
# 用法：bash /root/layer-lab/deploy/ll_quan_minute5.sh [--resume]
# - 与 THS 日线槽解耦：同样用 /tmp/baostock.lock 防 baostock 并发；拿不到即写 pending 退出
set -u
LOG=/root/ll-quan/minute5.log
LOCK=/tmp/baostock.lock
PENDING=/srv/data/quan/.minute5_pending.json
mkdir -p "$(dirname "$LOG")"
# 整轮兜底超时（秒，默认 50 分钟）：2026-12-31 事故——单只票 baostock 查询永久挂起，
# 进程占住 /tmp/baostock.lock 数天，日线与 5m 槽全部被挡。timeout 保证进程必然退出 →
# flock 随进程退出释放 → 下一个整点槽可正常接续（不可能再占锁数天）。
RUN_TIMEOUT=${WB_QUAN5_TIMEOUT:-3000}

exec 9>"$LOCK"
if ! flock -n 9; then
  AGE=""
  if [ -f "$LOCK" ]; then
    AGE=$(( $(date +%s) - $(stat -c %Y "$LOCK") ))
  fi
  echo "$(date '+%F %T') baostock 会话锁被占，5m 槽跳过（写 pending 次日优先补）[锁已占用 ${AGE}s]" >> "$LOG"
  printf '{"reason":"baostock_lock_busy","updated_at":"%s"}\n' "$(date '+%F %T')" > "$PENDING"
  exit 0
fi

if [ -f /root/ll-quan/oom_protect.sh ]; then
  . /root/ll-quan/oom_protect.sh
  protect_oom
fi

echo "===== $(date '+%F %T') minute5 start =====" >> "$LOG"
/usr/bin/timeout --signal=TERM --kill-after=60 "$RUN_TIMEOUT" \
  /usr/bin/python3.11 /root/layer-lab/deploy/ll_quan_minute5.py --resume "$@" >> "$LOG" 2>&1
RC=$?
if [ "$RC" -eq 124 ]; then
  echo "===== $(date '+%F %T') minute5 TIMEOUT（${RUN_TIMEOUT}s，已强制杀死防占锁） =====" >> "$LOG"
fi
echo "===== $(date '+%F %T') minute5 done rc=$RC =====" >> "$LOG"
exit "$RC"
