# VideoQA Workflow & Validation Suite

> **Note**: This repository is a sanitized public export. All API keys, tokens, internal server IPs, relay domains, chat IDs, Google Drive folder IDs, operational databases, logs, media files, and real business datasets have been excluded or replaced with placeholders (`*.example.invalid`, `Supplier`, `<VQA_ROOT>`).

## Repository Structure

- **`dashboard/`**: Web dashboard (`server.py`), decoupled background queue worker (`worker.py`), chunked upload & job store (`remote_api.py`), delivery review & Google Drive upload gate (`delivery_review.py`), question card editor (`question_editor.py`), general file store (`general_uploads.py`), and Vue 3 static UI (`static/`).
- **`VideoQA_Validation_Workflow/`**: Multi-model VideoQA validation engine (`workflow.py`, `api/`, `validation/`, `desktop/`, `production/`, `config/`).
- **`feishu_bridge/`**: Feishu/Lark WebSocket bot bridge for automated ZIP intake, validation queueing, and result replies.
- **`astra_qc_scripts/`**: Local Codex-driven QC runner and tmux queue management scripts (`astra_qc_runner.py`, `qc_manager.py`, `patrol_report.py`).
- **`scripts/`**: CLI utilities for chunked upload (`vqa_upload.py`), Google Drive sync (`gdrive_upload.py`, `upload_delivery_gdrive.sh`, `backup_delivery.sh`), Feishu card notifications (`notify_feishu.py`), daily bundle packaging (`pack_daily_delivery.py`), delivery bundle auditing (`report_delivery_bundles.py`), and batch pre-staging (`pi_batch_prepare.py`).
- **`registry/`**: Master and sub-table ledger synchronization (`server_ledger.py`) and Feishu status reporting (`feishu_ledger_reporter.py`).
- **`videoqa-case-delivery/` & `videoqa-gemini-preflight/`**: VideoQA case formatting, SOP audit, and preflight check skills/scripts (vendored runtime binaries/models/wheels are excluded; see `videoqa-case-delivery/README_使用说明.md` for runtime dependencies).
- **`authoring/`**: Authoring guidelines and sanitized portable handoff workflow docs/scripts (`authoring/VideoQA_同事交接_20261127/workflow/`).

## Local Configuration

1. **Python environment** (Python 3.11+ / 3.12 recommended):
   ```bash
   uv sync
   ```
   Ensure `ffmpeg` and `ffprobe` are available on `PATH`.

2. **Environment & config files** (never commit `.env.local` or tokens):
   - Copy `VideoQA_Validation_Workflow/.env.example` to `VideoQA_Validation_Workflow/.env.local` and configure your API endpoints and keys (`SOLVER_*`, `GEMINI_API_KEY`, `NEON_API_KEY`, `JUDGE_*`).
   - Update `VideoQA_Validation_Workflow/config/routes.json`, `routes.team.json`, and `settings.json` with your authorized gateway URLs.
   - Copy `feishu_bridge/.env.example` to `feishu_bridge/.env.local` and fill `FEISHU_APP_ID` / `FEISHU_APP_SECRET` (and optional `FEISHU_DELIVERY_CHAT_ID`).
   - Optionally copy `dashboard/eval_config.example.json` and `dashboard/worker_runtime.example.json` to `dashboard/eval_config.json` and `dashboard/worker_runtime.json`.
   - Set `VQA_WORKFLOW_ROOT` / `VQA_ROOT` if running from a non-default directory, `VQA_DASHBOARD_TOKEN` (or `.vqa_inbox_upload_token`) for dashboard auth, `VQA_SUPPLIER` for supplier naming prefixes, and `GDRIVE_FOLDER_LINK` for Google Drive folder shortcuts.

## Running Services

```bash
# Dashboard HTTP server (default :34832)
python -m dashboard.server --host 127.0.0.1 --port 34832

# Decoupled workflow queue worker
python -m dashboard.worker

# Feishu bridge foreground / check
python -m feishu_bridge.bot --check
```

## Offline Tests

```bash
python -m unittest discover -s dashboard -p 'test_*.py' -q
python -m unittest discover -s feishu_bridge -p 'test_*.py' -q
(cd VideoQA_Validation_Workflow && python -m unittest discover -s api -p 'test_*.py' -q)
(cd VideoQA_Validation_Workflow && python -m unittest discover -s validation -p 'test_routes.py' -q)
(cd VideoQA_Validation_Workflow && python -m unittest discover -s validation -p 'test_panel.py' -q)
(cd VideoQA_Validation_Workflow && python -m unittest discover -s validation -p 'test_workflow_entry.py' -q)
```
