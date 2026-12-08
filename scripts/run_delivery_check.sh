#!/usr/bin/env bash
# 交付前自检：峰值核查 + 冲突更正端到端测试（临时 SQLite，不影响 data/venue.db），
# 随后起真实多进程服务（gunicorn 2 worker）跑并发语义核查。
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."
PYTHON="${PYTHON:-python3}"
"$PYTHON" tests/delivery_check.py "$@"
"$PYTHON" tests/concurrency_check.py "$@"
