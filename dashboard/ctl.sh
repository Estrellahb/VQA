#!/usr/bin/env bash
set -euo pipefail

DASHBOARD_SERVICE="vqa-dashboard.service"
WORKER_SERVICE="vqa-worker.service"

usage() {
  cat >&2 <<EOF
Usage:
  $0 status                                       # 查看上传/看板与自动跑执行器双服务状态
  $0 dashboard {start|stop|restart|status|logs|follow}  # 仅控制上传/看板 HTTP 服务 (:34832)
  $0 worker    {start|stop|restart|status|logs|follow}  # 仅控制队列自动跑执行器 (workflow.py)

兼容旧用法（仅作用于 ${DASHBOARD_SERVICE}，不会影响 ${WORKER_SERVICE}）:
  $0 {start|stop|restart|logs|follow}
EOF
  exit 2
}

run_action() {
  local svc="$1"
  local act="$2"
  shift 2 || true
  case "${act}" in
    start)
      systemctl --user start "${svc}"
      systemctl --user status "${svc}" --no-pager -l
      ;;
    stop)
      systemctl --user stop "${svc}"
      echo "Stopped ${svc}"
      ;;
    restart)
      systemctl --user restart "${svc}"
      systemctl --user status "${svc}" --no-pager -l
      ;;
    status)
      systemctl --user status "${svc}" --no-pager -l || true
      ;;
    logs)
      journalctl --user -u "${svc}" -n 80 --no-pager "$@"
      ;;
    follow)
      journalctl --user -u "${svc}" -f
      ;;
    *)
      usage
      ;;
  esac
}

case "${1:-status}" in
  status)
    echo "=== [1] 上传与看板 HTTP 服务 (${DASHBOARD_SERVICE}) ==="
    systemctl --user status "${DASHBOARD_SERVICE}" --no-pager -l || true
    echo ""
    echo "=== [2] 队列自动跑执行器 (${WORKER_SERVICE}) ==="
    systemctl --user status "${WORKER_SERVICE}" --no-pager -l || true
    ;;
  dashboard)
    shift
    run_action "${DASHBOARD_SERVICE}" "${1:-status}" "${@:2}"
    ;;
  worker)
    shift
    run_action "${WORKER_SERVICE}" "${1:-status}" "${@:2}"
    ;;
  start|stop|restart|logs|follow)
    echo "[提示] 该命令仅操作 ${DASHBOARD_SERVICE}（上传/看板）；自动跑执行器请使用: $0 worker $1" >&2
    run_action "${DASHBOARD_SERVICE}" "$1" "${@:2}"
    ;;
  *)
    usage
    ;;
esac
