#!/bin/bash
# layer-lab · 最小止血 P0 双夜 cron 安装（幂等，不动其他项目 cron）
# 日线夜 21/22/23 点（THS 日线 + 指数 + stock_basic + 因子校验 + 缓存重建；
#       已补齐同目标日则秒退，baostock 短时故障可在后续小时自动补上）
# 5m 夜   次日 01:00/02:00（baostock 5m 补齐，拆两夜；已补齐则秒退）
set -e
TAG="# layer-lab-p0"
BAK="/root/crontab.bak.$(date '+%Y-%m-%d_%H%M')"
crontab -l > "$BAK" 2>/dev/null || true
echo "备份 crontab -> $BAK"

crontab -l 2>/dev/null | grep -v "$TAG" > /tmp/.ll_p0_crontab.new || true
cat >> /tmp/.ll_p0_crontab.new <<'EOF'
0 21-23 * * 1-5 bash /root/layer-lab/deploy/ths_ingest_daily.sh >> /root/ll-quan/ths_daily_cron.log 2>&1 # layer-lab-p0 daily
0 1,2 * * 2-6 bash /root/layer-lab/deploy/ll_quan_minute5.sh >> /root/ll-quan/minute5_cron.log 2>&1 # layer-lab-p0 minute5
EOF
crontab /tmp/.ll_p0_crontab.new
rm -f /tmp/.ll_p0_crontab.new
echo "安装完成，当前 crontab："
crontab -l
