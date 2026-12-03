# Authoring & Hardening Workflow Guide (`出题与定向加难工作流`)

This guide covers the sanitized end-to-end **Sourcing -> Batch Authoring (R1) -> Iterative Hardening (R2/R3 & Method-1) -> QC Rework** workflow.

## End-to-End Pipeline

```text
[1. Hard Sourcing & Pre-Screening]
  videoqa-hard-sourcing/ (Skill & difficulty DNA / redlines / taxonomy playbooks)
  videoqa-source-screening/ (Skill & short-target admission SOP)
  videoqa_sourcing_pipeline/ (5-source discovery -> transcript screening -> downloader -> prefilter -> GPU prep)
  authoring/batch_authoring/prescreen_ssim.py (Zero-token 3-stage libx264 SSIM >= 0.93 gate)
        │
        ▼
[2. Batch Authoring (R1) & Byte-Frozen Surgical Hardening (R2/R3)]
  authoring/VideoQA_同事交接_20261127/workflow/ (workflow_cli.py, prompts/, review/, video-qa-hard-temporal skill)
  authoring/batch_authoring/screen_raw.py + preview.py + review_delivery.py
  authoring/batch_authoring/batch_orchestrator.py (R1 Plan C+ Silent-QA + R2/R3 dual-freeze surgical hardening)
  authoring/batch_authoring/dual_model_calibration_guide.md
        │
        ▼
[3. Evaluation-Feedback Hardening (Method-1) & Visual QC Rework]
  authoring/hardening/intake.py + release.py (Local batch intake, strict L3/projection/rubric verify, atomic publish)
  authoring/hardening/codex_rework_pool.py (Parallel Codex CLI pool for Method-1 hardening & QC rework)
  authoring/hardening/codex_rework_queue.py (Sequential 1-pack-per-invocation runner)
  authoring/hardening/verify_and_register_pool.py (Fast /tmp validation/receive.py gate + atomic flock registration)
  authoring/hardening/codex_failover_guard.py (Autonomous failover guard with pre-staging & disk sweep)
  authoring/hardening/remote_eval_sync.py (Verified hardened ZIP upload & result pull sync)
  authoring/hardening/templates/ (Method-1 brief, QC rework brief, failover runbook)
```

## Key Configuration Environment Variables

Never commit `.env.local`, API keys, tokens, or real production datasets. Configure runtime paths via environment variables:

- `VQA_ROOT`: Repository / workspace root directory (auto-inferred relative to script location by default).
- `AUTHORING_WS`: Path to the authoring handoff workspace (`<VQA_ROOT>/authoring/VideoQA_同事交接_20261127`).
- `VAL_WORKFLOW_ROOT`: Path to `VideoQA_Validation_Workflow`.
- `CODEX_BIN` / `CODEX_ACCOUNTS`: Codex CLI executable and comma-separated `CODEX_HOME` directories for load balancing.
- `HTTP_PROXY` / `YTDLP_PROXY`: Optional proxy for sourcing/CLI requests.
- `REMOTE_VQA_URL` / `REMOTE_VQA_UPLOAD_TOKEN`: Remote evaluation server URL and upload token for `remote_eval_sync.py`.

## Quick Verification Commands

```bash
# 1. Sourcing pipeline offline unit tests
(cd videoqa_sourcing_pipeline && python3 -m unittest discover -s tests -p 'test_*.py' -q)

# 2. Remote eval sync offline unit tests
(cd authoring/hardening && python3 -m unittest discover -s . -p 'test_*.py' -q)

# 3. Pre-authoring zero-token SSIM prescreening
python3 authoring/batch_authoring/prescreen_ssim.py --input-dir <raw_videos_dir> --workers 1 --threads 4

# 4. Dry-run batch R1 authoring & R2/R3 surgical hardening orchestrator
python3 authoring/batch_authoring/batch_orchestrator.py \
  --manifest <batch_manifest.json> --work-root <work_dir> --pub-dir <pub_dir> --dry-run

# 5. Discover pending Method-1 hardening / QC rework tasks once
python3 authoring/hardening/codex_rework_pool.py --once
```
