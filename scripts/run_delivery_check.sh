#!/usr/bin/env bash
# 交付前自检：峰值核查 + 冲突更正端到端测试（使用临时 SQLite，不影响 data/venue.db）。
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."
PYTHON="${PYTHON:-python3}"
exec "$PYTHON" tests/delivery_check.py "$@"
