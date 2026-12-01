#!/usr/bin/env bash
set -euo pipefail

# Package a directory (or upload an already-packaged file) and upload to Google Drive.
# Default backend: rclone (remote gdrive:VQA交付).
# Optional fallback backend: UPLOAD_METHOD=api (uses scripts/gdrive_upload.py).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

UPLOAD_METHOD="${UPLOAD_METHOD:-rclone}" # rclone (default) or api
SOURCE_DIR="${SOURCE_DIR:-${REPO_ROOT}/delivery}"
OUTPUT_DIR="${OUTPUT_DIR:-${SCRIPT_DIR}}"
ARCHIVE_PREFIX="${ARCHIVE_PREFIX:-vqa-deliver-}"
GDRIVE_DIR="${GDRIVE_DIR:-VQA交付}"
SUBDIR="${SUBDIR:-}"
KEEP_COUNT="${KEEP_COUNT:-0}"          # 0 disables pruning (safe default for delivery)
ARCHIVE_FORMAT="${ARCHIVE_FORMAT:-zip}" # zip (default), gz, or zst
INPUT_FILE=""
DRY_RUN=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --file)
      INPUT_FILE="${2:?--file requires a path}"
      shift 2
      ;;
    --source-dir)
      SOURCE_DIR="${2:?--source-dir requires a path}"
      shift 2
      ;;
    --folder-name)
      GDRIVE_DIR="${2:?--folder-name requires a name}"
      shift 2
      ;;
    --subdir)
      SUBDIR="${2:?--subdir requires a name}"
      shift 2
      ;;
    --method)
      UPLOAD_METHOD="${2:?--method requires rclone or api}"
      shift 2
      ;;
    --keep)
      KEEP_COUNT="${2:?--keep requires an integer}"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      cat <<'EOF'
Usage:
  backup_delivery.sh [--file PATH] [--source-dir DIR] [--folder-name NAME] [--subdir NAME] [--method rclone|api] [--keep N] [--dry-run]

Modes:
  1) Upload an already-packaged file directly (recommended for pi-packaged ZIPs):
       backup_delivery.sh --file /path/to/delivery.zip
  2) Package SOURCE_DIR and upload:
       backup_delivery.sh --source-dir /path/to/dir

Environment overrides:
  UPLOAD_METHOD     rclone (default) or api (gdrive_upload.py)
  SOURCE_DIR        directory to package when --file is not provided (default: <repo>/delivery)
  OUTPUT_DIR        local archive output directory (default: scripts/)
  ARCHIVE_PREFIX    filename prefix when packaging/pruning (default: vqa-deliver-)
  GDRIVE_DIR        target folder name on Google Drive (default: VQA交付)
  SUBDIR            optional subfolder under GDRIVE_DIR (rclone mode)
  GDRIVE_FOLDER_ID  optional explicit Google Drive folder ID (api mode)
  GDRIVE_TOKEN_FILE optional path to OAuth token JSON (api mode)
  KEEP_COUNT        number of newest archives to keep; 0 disables pruning (default: 0)
  ARCHIVE_FORMAT    zip (default), gz, or zst
EOF
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

log() {
  printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"
}

if [[ -n "$INPUT_FILE" ]]; then
  if [[ "$DRY_RUN" -eq 0 && ! -f "$INPUT_FILE" ]]; then
    echo "Error: input file not found: $INPUT_FILE" >&2
    exit 1
  fi
  ARCHIVE_PATH="$INPUT_FILE"
  PACKAGED_BY_SCRIPT=0
else
  if [[ ! -d "$SOURCE_DIR" ]]; then
    echo "Error: source directory not found: $SOURCE_DIR" >&2
    exit 1
  fi

  TIMESTAMP="$(date +%Y%m%d-%H%M%S)"
  case "$ARCHIVE_FORMAT" in
    zst)
      if ! command -v zstd >/dev/null 2>&1; then
        echo "Error: zstd not found; set ARCHIVE_FORMAT=zip or gz." >&2
        exit 1
      fi
      ARCHIVE_NAME="${ARCHIVE_PREFIX}${TIMESTAMP}.tar.zst"
      ;;
    gz)
      ARCHIVE_NAME="${ARCHIVE_PREFIX}${TIMESTAMP}.tar.gz"
      ;;
    zip)
      if ! command -v zip >/dev/null 2>&1; then
        echo "Error: zip not found; set ARCHIVE_FORMAT=gz or install zip." >&2
        exit 1
      fi
      ARCHIVE_NAME="${ARCHIVE_PREFIX}${TIMESTAMP}.zip"
      ;;
    *)
      echo "Error: unsupported ARCHIVE_FORMAT='$ARCHIVE_FORMAT' (use 'zip', 'gz', or 'zst')" >&2
      exit 1
      ;;
  esac

  mkdir -p "$OUTPUT_DIR"
  ARCHIVE_PATH="${OUTPUT_DIR}/${ARCHIVE_NAME}"
  TMP_PATH="${OUTPUT_DIR}/.${ARCHIVE_NAME}.tmp"
  SRC_PARENT="$(cd "$(dirname "$SOURCE_DIR")" && pwd)"
  SRC_BASE="$(basename "$SOURCE_DIR")"
  PACKAGED_BY_SCRIPT=1

  log "Preparing archive ${ARCHIVE_NAME} from ${SOURCE_DIR}"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "[DRY-RUN] Would create ${ARCHIVE_PATH}"
  else
    trap 'rm -f "$TMP_PATH"' EXIT
    if [[ "$ARCHIVE_FORMAT" == "zst" ]]; then
      tar -C "$SRC_PARENT" -I 'zstd -T0' -cf "$TMP_PATH" "$SRC_BASE"
    elif [[ "$ARCHIVE_FORMAT" == "zip" ]]; then
      (cd "$SRC_PARENT" && zip -qr "$TMP_PATH" "$SRC_BASE")
    else
      tar -C "$SRC_PARENT" -czf "$TMP_PATH" "$SRC_BASE"
    fi
    mv "$TMP_PATH" "$ARCHIVE_PATH"
    trap - EXIT
    log "Created ${ARCHIVE_PATH} ($(du -h "$ARCHIVE_PATH" | cut -f1))"
  fi
fi

case "$UPLOAD_METHOD" in
  rclone)
    UPLOAD_ARGS=("${SCRIPT_DIR}/upload_delivery_gdrive.sh" --folder-name "$GDRIVE_DIR")
    if [[ -n "$SUBDIR" ]]; then
      UPLOAD_ARGS+=(--subdir "$SUBDIR")
    fi
    if [[ "$DRY_RUN" -eq 1 ]]; then
      UPLOAD_ARGS+=(--dry-run)
    fi
    UPLOAD_ARGS+=("$ARCHIVE_PATH")
    "${UPLOAD_ARGS[@]}"
    ;;
  api)
    log "Uploading ${ARCHIVE_PATH} to Google Drive '${GDRIVE_DIR}' via API v3 (keep=${KEEP_COUNT})"
    UPLOAD_ARGS=(
      "${SCRIPT_DIR}/gdrive_upload.py"
      --file "$ARCHIVE_PATH"
      --folder-name "$GDRIVE_DIR"
      --keep "$KEEP_COUNT"
    )
    if (( KEEP_COUNT > 0 )); then
      UPLOAD_ARGS+=(--prefix "$ARCHIVE_PREFIX")
    fi
    if [[ "$DRY_RUN" -eq 1 ]]; then
      UPLOAD_ARGS+=(--dry-run)
    fi
    python3 "${UPLOAD_ARGS[@]}"
    ;;
  *)
    echo "Error: unsupported UPLOAD_METHOD='$UPLOAD_METHOD' (use 'rclone' or 'api')" >&2
    exit 2
    ;;
esac

if [[ "$PACKAGED_BY_SCRIPT" -eq 1 && "$KEEP_COUNT" -gt 0 ]]; then
  log "Applying local retention policy (keep newest ${KEEP_COUNT} in ${OUTPUT_DIR})"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "[DRY-RUN] Would prune local files matching ${ARCHIVE_PREFIX}* beyond newest ${KEEP_COUNT}"
  else
    mapfile -t LOCAL_FILES < <(
      find "$OUTPUT_DIR" -maxdepth 1 -type f -name "${ARCHIVE_PREFIX}*" -printf '%f\n' | LC_ALL=C sort -r
    )
    if (( ${#LOCAL_FILES[@]} > KEEP_COUNT )); then
      for old_file in "${LOCAL_FILES[@]:KEEP_COUNT}"; do
        [[ -n "$old_file" ]] || continue
        log "Deleting old local archive: ${OUTPUT_DIR}/${old_file}"
        rm -f "${OUTPUT_DIR}/${old_file}"
      done
    fi
  fi
fi

log "Done."
