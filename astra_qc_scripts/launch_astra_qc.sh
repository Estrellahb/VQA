#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 1 ]; then
  echo "Usage: $0 <vid> [round=0] [explicit_zip]" >&2
  exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="${VQA_WORKFLOW_ROOT:-$(cd "${SCRIPT_DIR}/.." && pwd)}"
ASTRA_ROOT="${ASTRA_ROOT:-${PROJECT_ROOT}/astra_qc}"

if [ -x "${PROJECT_ROOT}/.venv/bin/python" ]; then
  PYTHON_BIN="${PROJECT_ROOT}/.venv/bin/python"
  export PATH="${PROJECT_ROOT}/.venv/bin:${HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin:${PATH:-}"
else
  PYTHON_BIN="$(command -v python3)"
  export PATH="${HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin:${PATH:-}"
fi

# 本机不使用代理，显式清理环境变量防止误注入
unset HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY http_proxy https_proxy all_proxy no_proxy

VID="$1"
ROUND="${2:-0}"
EXPLICIT_ZIP="${3:-}"
SESSION="astra-qc-${VID}"
LOG_DIR="${ASTRA_ROOT}/${VID}/r${ROUND}/logs"
RUNNER_LOG="${LOG_DIR}/runner.log"
CODEX_HOME="${CODEX_HOME:-${HOME}/.codex}"

PROFILE=$("${PYTHON_BIN}" -c '
import json, pathlib, sys
p = pathlib.Path(sys.argv[1]) / "runtime_config.json"
print(json.loads(p.read_text(encoding="utf-8")).get("codex_profile", "local") if p.is_file() else "local")
' "${ASTRA_ROOT}" 2>/dev/null || echo "local")

umask 002
mkdir -p "${LOG_DIR}"

if tmux has-session -t "${SESSION}" 2>/dev/null; then
  echo "[SKIP] tmux session ${SESSION} already running (${PROFILE})"
  exit 0
fi

# 安全构造传递给 tmux 的命令，不依赖外部代理，可透传超时环境变量
CMD="umask 002; unset HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY http_proxy https_proxy all_proxy no_proxy;"
CMD+=" export HOME=$(printf '%q' "${HOME}") CODEX_HOME=$(printf '%q' "${CODEX_HOME}") PATH=$(printf '%q' "${PATH}") VQA_WORKFLOW_ROOT=$(printf '%q' "${PROJECT_ROOT}") ASTRA_ROOT=$(printf '%q' "${ASTRA_ROOT}");"
if [ -n "${ASTRA_CODEX_TIMEOUT_SEC:-}" ]; then
  CMD+=" export ASTRA_CODEX_TIMEOUT_SEC=$(printf '%q' "${ASTRA_CODEX_TIMEOUT_SEC}");"
fi
if [ -n "${ASTRA_CODEX_IDLE_TIMEOUT_SEC:-}" ]; then
  CMD+=" export ASTRA_CODEX_IDLE_TIMEOUT_SEC=$(printf '%q' "${ASTRA_CODEX_IDLE_TIMEOUT_SEC}");"
fi
CMD+=" $(printf '%q' "${PYTHON_BIN}") -u $(printf '%q' "${SCRIPT_DIR}/astra_qc_runner.py") --vid $(printf '%q' "${VID}") --round $(printf '%q' "${ROUND}") --profile $(printf '%q' "${PROFILE}")"
if [ -n "${EXPLICIT_ZIP}" ]; then
  CMD+=" --zip $(printf '%q' "${EXPLICIT_ZIP}")"
fi
CMD+=" 2>&1 | tee -a $(printf '%q' "${RUNNER_LOG}")"

tmux new-session -d -s "${SESSION}" "bash -lc $(printf '%q' "${CMD}")"
echo "[LAUNCHED] tmux=${SESSION} user=$(id -un) profile=${PROFILE} vid=${VID} round=${ROUND} log=${RUNNER_LOG}"
