#!/usr/bin/env bash
set -euo pipefail

# Upload videoqa-case-delivery (pi) packaged ZIP(s) to Google Drive via rclone,
# generate Google Drive share link(s), and send a Feishu notification.
# Default remote path: gdrive:VQA交付
# Uses `rclone copy` only (non-destructive: never deletes existing delivered files).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RCLONE_BIN="${RCLONE_BIN:-$(command -v rclone || echo "${HOME}/.local/bin/rclone")}"
PYTHON_BIN="${PYTHON_BIN:-${SCRIPT_DIR}/../.venv/bin/python}"
[[ -x "$PYTHON_BIN" ]] || PYTHON_BIN="python3"

GDRIVE_REMOTE="${GDRIVE_REMOTE:-gdrive}"
GDRIVE_DIR="${GDRIVE_DIR:-VQA交付}"
SUBDIR=""
INCLUDE_ALL=0
DRY_RUN=0
VERIFY=1
NOTIFY_FEISHU="${NOTIFY_FEISHU:-1}"
FEISHU_CHAT_ID="${FEISHU_DELIVERY_CHAT_ID:-}"
NOTE=""
TARGETS=()

usage() {
  cat <<'EOF'
Usage:
  upload_delivery_gdrive.sh [OPTIONS] <FILE.zip | DELIVERY_DIR> [...]

Examples:
  # Upload one pi-packaged delivery ZIP to gdrive:VQA交付/ and notify Feishu with Drive link
  ./scripts/upload_delivery_gdrive.sh output/日常生活_测试视频_1130.zip

  # Upload with extra delivery notes in the Feishu message
  ./scripts/upload_delivery_gdrive.sh --note "编号 156 | pi 1.6.8 通过 | Argon/Neon 双达标" output/xxx.zip

  # Upload without sending Feishu notification
  ./scripts/upload_delivery_gdrive.sh --no-notify-feishu output/xxx.zip

Options:
  --folder-name NAME   Top-level Google Drive folder (default: VQA交付)
  --subdir NAME        Optional subfolder under the Drive folder
  --remote NAME        rclone remote name (default: gdrive)
  --all                When uploading a directory, copy all files (default: only top-level *.zip)
  --notify-feishu      Send Feishu notification with Drive link(s) after upload (default: on)
  --no-notify-feishu   Disable Feishu notification
  --chat-id ID         Override Feishu target chat_id (default: FEISHU_DELIVERY_CHAT_ID)
  --note TEXT          Extra note lines included in the Feishu notification
  --no-verify          Skip post-upload remote listing check
  --dry-run            Preview rclone + Feishu actions without uploading or sending
  -h, --help           Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --folder-name)
      GDRIVE_DIR="${2:?--folder-name requires a value}"
      shift 2
      ;;
    --subdir)
      SUBDIR="${2:?--subdir requires a value}"
      shift 2
      ;;
    --remote)
      GDRIVE_REMOTE="${2:?--remote requires a value}"
      shift 2
      ;;
    --all)
      INCLUDE_ALL=1
      shift
      ;;
    --notify-feishu)
      NOTIFY_FEISHU=1
      shift
      ;;
    --no-notify-feishu)
      NOTIFY_FEISHU=0
      shift
      ;;
    --chat-id)
      FEISHU_CHAT_ID="${2:?--chat-id requires a value}"
      shift 2
      ;;
    --note)
      NOTE="${2:?--note requires a value}"
      shift 2
      ;;
    --no-verify)
      VERIFY=0
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    --)
      shift
      while [[ $# -gt 0 ]]; do
        TARGETS+=("$1")
        shift
      done
      ;;
    -*)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
    *)
      TARGETS+=("$1")
      shift
      ;;
  esac
done

if [[ ${#TARGETS[@]} -eq 0 ]]; then
  echo "Error: at least one file or directory path is required." >&2
  usage >&2
  exit 2
fi

if [[ ! -x "$RCLONE_BIN" ]]; then
  echo "Error: rclone binary not found or not executable: $RCLONE_BIN" >&2
  exit 1
fi

REMOTE_DEST="${GDRIVE_REMOTE}:${GDRIVE_DIR}"
DISPLAY_FOLDER="${GDRIVE_DIR}"
if [[ -n "$SUBDIR" ]]; then
  SUBDIR="${SUBDIR#/}"
  SUBDIR="${SUBDIR%/}"
  REMOTE_DEST="${REMOTE_DEST}/${SUBDIR}"
  DISPLAY_FOLDER="${GDRIVE_DIR}/${SUBDIR}"
fi

log() {
  printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"
}

RCLONE_COMMON=(
  --transfers 4
  --checkers 8
  --drive-chunk-size 64M
  --retries 5
  --low-level-retries 10
  --stats-one-line
  --stats 10s
  -v
)
if [[ "$DRY_RUN" -eq 1 ]]; then
  RCLONE_COMMON+=(--dry-run)
fi

if [[ "$DRY_RUN" -eq 0 ]]; then
  log "Ensuring remote directory exists: ${REMOTE_DEST}"
  "$RCLONE_BIN" mkdir "$REMOTE_DEST"
fi

UPLOADED_NAMES=()

for target in "${TARGETS[@]}"; do
  if [[ -f "$target" ]]; then
    log "Uploading file: ${target} -> ${REMOTE_DEST}/"
    "$RCLONE_BIN" copy "$target" "$REMOTE_DEST" "${RCLONE_COMMON[@]}"
    UPLOADED_NAMES+=("$(basename "$target")")
  elif [[ -d "$target" ]]; then
    if [[ "$INCLUDE_ALL" -eq 1 ]]; then
      log "Uploading directory (all files): ${target} -> ${REMOTE_DEST}/"
      "$RCLONE_BIN" copy "$target" "$REMOTE_DEST" "${RCLONE_COMMON[@]}"
      while IFS= read -r fname; do
        [[ -n "$fname" ]] && UPLOADED_NAMES+=("$fname")
      done < <(find "$target" -maxdepth 1 -type f -printf '%f\n' | LC_ALL=C sort)
    else
      shopt -s nullglob
      zips=("$target"/*.zip)
      shopt -u nullglob
      if [[ ${#zips[@]} -eq 0 ]]; then
        echo "Error: no top-level *.zip files found in directory: $target (use --all to upload other files)" >&2
        exit 1
      fi
      log "Uploading ${#zips[@]} top-level ZIP(s) from ${target} -> ${REMOTE_DEST}/"
      "$RCLONE_BIN" copy "$target" "$REMOTE_DEST" --max-depth 1 --include "*.zip" "${RCLONE_COMMON[@]}"
      for z in "${zips[@]}"; do
        UPLOADED_NAMES+=("$(basename "$z")")
      done
    fi
  else
    echo "Error: path not found: $target" >&2
    exit 1
  fi
done

if [[ "$VERIFY" -eq 1 && "$DRY_RUN" -eq 0 ]]; then
  log "Remote contents in ${REMOTE_DEST}:"
  "$RCLONE_BIN" lsl "$REMOTE_DEST"
fi

FOLDER_LINK=""
FILE_LINKS=()
if [[ "$DRY_RUN" -eq 0 ]]; then
  FOLDER_LINK="$("$RCLONE_BIN" link "$REMOTE_DEST" 2>/dev/null | tail -n 1 || true)"
  for fname in "${UPLOADED_NAMES[@]}"; do
    flink="$("$RCLONE_BIN" link "${REMOTE_DEST}/${fname}" 2>/dev/null | tail -n 1 || true)"
    FILE_LINKS+=("$flink")
    if [[ -n "$flink" ]]; then
      log "Drive link (${fname}): ${flink}"
    fi
  done
  if [[ -n "$FOLDER_LINK" ]]; then
    log "Drive folder link (${DISPLAY_FOLDER}): ${FOLDER_LINK}"
  fi
else
  FOLDER_LINK="https://drive.google.com/open?id=<dry-run-folder>"
  for fname in "${UPLOADED_NAMES[@]}"; do
    FILE_LINKS+=("https://drive.google.com/open?id=<dry-run-file>")
  done
fi

if [[ "$NOTIFY_FEISHU" -eq 1 && -f "${SCRIPT_DIR}/notify_feishu.py" ]]; then
  NOTIFY_ARGS=(
    "${SCRIPT_DIR}/notify_feishu.py"
    --folder-name "$DISPLAY_FOLDER"
  )
  if [[ -n "$FOLDER_LINK" ]]; then
    NOTIFY_ARGS+=(--folder-link "$FOLDER_LINK")
  fi
  if [[ -n "$FEISHU_CHAT_ID" ]]; then
    NOTIFY_ARGS+=(--chat-id "$FEISHU_CHAT_ID")
  fi
  if [[ -n "$NOTE" ]]; then
    NOTIFY_ARGS+=(--note "$NOTE")
  fi
  for i in "${!UPLOADED_NAMES[@]}"; do
    NOTIFY_ARGS+=(--file-name "${UPLOADED_NAMES[$i]}")
    NOTIFY_ARGS+=(--drive-link "${FILE_LINKS[$i]:-}")
  done
  if [[ "$DRY_RUN" -eq 1 ]]; then
    NOTIFY_ARGS+=(--dry-run)
  fi
  "$PYTHON_BIN" "${NOTIFY_ARGS[@]}"
fi

log "Done."
