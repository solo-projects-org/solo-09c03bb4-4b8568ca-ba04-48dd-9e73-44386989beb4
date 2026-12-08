#!/bin/sh
# 容器入口：确保数据目录存在 -> 幂等播种样例并完成首次核查 -> 启动 Gunicorn。
set -e

export VENUE_DB="${VENUE_DB:-/data/venue.db}"
PORT="${PORT:-8000}"
WORKERS="${GUNICORN_WORKERS:-2}"

mkdir -p "$(dirname "$VENUE_DB")"

# 已有数据库（含持久卷）时 seed 会跳过；全新卷则载入 sample/ 并写入核查结论。
python -m app.seed

exec python -m gunicorn \
  --bind "0.0.0.0:${PORT}" \
  --workers "${WORKERS}" \
  --timeout 60 \
  --access-logfile - \
  --error-logfile - \
  wsgi:app
