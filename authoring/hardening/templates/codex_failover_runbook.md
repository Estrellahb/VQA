# Autonomous Codex CLI Production Failover Runbook (Sanitized Template)

> Executed by `codex_failover_guard.py` (`codex exec`) when `<VQA_ROOT>/registry/force_codex_takeover.flag` is active or orchestrator heartbeat is stale (`>= 75m`).

## Absolute Red Lines
1. **Category Allowlist Only**: Process only configured priority categories (`ALLOWED_CATS`). Never touch paused/over-quota/rejected/too-easy records without explicit rework dispatch.
2. **Zero Double-Billing**: Always acquire `fcntl.flock` on `<VQA_ROOT>/registry/supply_pool.lock` before modifying `<VQA_ROOT>/registry/supply_pool.json` (`.tmp` + `os.replace`). Never run the same tag on two local relays or on both local + remote. Never delete records/locks of active jobs.
3. **100% Genuine Silent-Visual QC Review (Never Rubber-Stamp)**:
   - For completed `result_pass` items:
     - Run `scripts/pi_batch_prepare.py` into `<VQA_ROOT>/pi_staging/` to extract contact sheets (`lang_sheets` + `q_sheets`, verifying unique `(question_id, instance_id)` keys).
     - **Genuinely inspect the extracted contact-sheet images** (audio-free / silent visual review), verifying all `within_cutoff=true` timed prefixes, zero non-English leakage, and factual accuracy of reference answers.
     - Run `tapflow.py finalize`:
       - If **`not_passed` / real defect found**: preserve `reports/qc-report.md`, DO NOT pack or upload, and atomically update `supply_pool.json` status to **`pi_rejected_needs_fix`** (routed to `codex_rework_pool.py`).
       - If **`passed`**: complete Stage-2 `scores.xlsx` review, run Gate 1 (`deliver.py audit --manual`) + Gate 2 (`delivery_review compliant=True, pending=0`), package delivery ZIP, upload via `rclone copy` to `<RCLONE_DELIVERY_REMOTE>`, verify exact byte size via `rclone lsl`, and atomically update `supply_pool.json` to `status="delivered_local"`.
   - If a completed result has `state=result_fail` (too easy): DO NOT run visual QC; atomically update `supply_pool.json` to `status="result_fail_too_easy"` (routed to Method-1 hardening via `codex_rework_pool.py`).
4. **Secrets Hygiene**: Never print or expose API keys, tokens, `.env.local`, or auth files.

## Image Inspection Stability Rule
- Before inspecting images, verify every JPG is non-empty (`size > 0`). If any staging sheet is 0 bytes, remove that staging directory with `shutil.rmtree` and re-run `pi_batch_prepare.py`.
- Inspect at most **3–4 images per turn**, resizing wide sheets (`> 1600px`) to `<= 1280px` wide while preserving legibility.

## Per-Cycle Checklist
1. Process finished `results/*_results.zip` items whose pool status is still `assigned_local`.
2. For isolated `partial` jobs caused by transient single-question network errors (confirmed zero active PID and no lock): run lossless `workflow.py resume <job_id>` in a dedicated tmux session.
3. Write compact status JSON to `<VQA_ROOT>/logs/codex_worker_summary.json` and exit cleanly.
