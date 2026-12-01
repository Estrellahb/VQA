#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
PYTHON_BIN="${PROJECT_ROOT}/.venv/bin/python"
SERVICE_NAME="vqa-feishu-bridge.service"

cmd="${1:-status}"
case "$cmd" in
  start)
    systemctl --user start "${SERVICE_NAME}"
    systemctl --user status "${SERVICE_NAME}" --no-pager -l
    ;;
  stop)
    systemctl --user stop "${SERVICE_NAME}"
    ;;
  restart)
    systemctl --user restart "${SERVICE_NAME}"
    systemctl --user status "${SERVICE_NAME}" --no-pager -l
    ;;
  status)
    systemctl --user status "${SERVICE_NAME}" --no-pager -l || true
    ;;
  logs)
    shift || true
    journalctl --user -u "${SERVICE_NAME}" -n 80 --no-pager "$@"
    ;;
  follow)
    journalctl --user -u "${SERVICE_NAME}" -f
    ;;
  check)
    cd "${PROJECT_ROOT}"
    "${PYTHON_BIN}" -X utf8 -m feishu_bridge.bot --check
    ;;
  foreground)
    cd "${PROJECT_ROOT}"
    exec "${PYTHON_BIN}" -X utf8 -u -m feishu_bridge.bot
    ;;
  test)
    cd "${PROJECT_ROOT}"
    "${PYTHON_BIN}" -X utf8 -m unittest discover -s feishu_bridge -p 'test_*.py' -v
    ;;
  *)
    echo "Usage: $0 {start|stop|restart|status|logs|follow|check|foreground|test}" >&2
    exit 2
    ;;
esac
