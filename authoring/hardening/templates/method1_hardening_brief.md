# Method-1 Targeted Hardening Brief Template (`result_fail_too_easy` -> `_v2.zip`)

## Mission
Harden "almost-passed" too-easy VideoQA packages (for example, packages where a frontier model aced one evaluation round `100%` and missed `1–2` questions on another round). Rebuild clean new-version `_v2.zip` packages with 100% genuine silent-visual hard questions, valid bilingual + rubric + hash bindings, independently verify every `_v2.zip` via `validation/receive.py` (`rc=0`), and enqueue them for fresh evaluation (**NEVER reuse old evaluation scores!**).

## Input Manifest Format (`harden_manifest.json`)
```json
{
  "items": [
    {
      "tag": "<batch>_<video_slug>_v2",
      "category": "<Category>",
      "task_id": "<orig_task_id>",
      "video_id": "<video_id>",
      "source_zip": "<VQA_ROOT>/authoring/harden_inbox/<reviewer_zip>",
      "results_zip": "<VQA_ROOT>/authoring/harden_inbox/<orig_results_zip>",
      "out_zip": "<VQA_ROOT>/authoring/harden_inbox/hardened/reviewer_<Category>_<tag>.zip",
      "section": "Target Pack <tag>"
    }
  ]
}
```

## Method-1 Targeted Hardening Rules (CRITICAL)
1. **KEEP already-hard questions intact**:
   - Inspect the original `results.zip` solver outputs and per-question scores to identify questions the frontier model already missed reliably.
   - Verify those kept questions have zero factual, cutoff-leakage, or ambiguity defects; do not weaken or rewrite them unnecessarily.
2. **Upgrade 3–4 easiest questions per pack**:
   - Select 3–4 questions where the frontier model aced both rounds effortlessly.
   - Extract real video frames silently (`ffmpeg`) and genuinely inspect them (`<= 3` images per turn, resized to `<= 1280px` wide) before authoring.
   - Replace/upgrade those easy questions into **genuinely hard, 100% silent-visual Plan-C+ reasoning questions** that frontier models frequently fail at `fps=2`:
     - Cross-timestamp fine-detail state comparison (e.g., exact UI parameter/switch/icon/color/position changes across non-adjacent timestamps, or exact visual object/symbol/layout/count/sequence differences across scenes);
     - Multi-hop visual counting, spatial ordering, occlusion tracking, or exact visual-attribute correspondence across 2–3 distinct moments;
     - Strict `within_cutoff=true` verification if modifying any timed-prefix question (NEVER leak post-cutoff events or rely on narration/audio without clear on-screen visual evidence);
     - Visibility stability: every required visual sub-stage in `answer_rubric.required_claims` should remain clearly legible for `>= 1.5s` (prefer `>= 2.0s`), with `+0.15s` cutoff buffer after evidence end.
   - **Zero QC defects**: Every new/modified question must have a single unambiguous interpretation, 100% frame-verified ground truth, exact evidence timestamps, zero bare timestamps in prompts, and concise objective `answer_rubric.required_claims`.
3. **Bilingual Consistency & Clean Packaging**:
   - Edit BOTH Chinese & English in `questions.bilingual.json`, regenerate the exact English projection `questions.json`, update `audit.production.json` (`answer_rubric`, `quality_check`, and ALL language/rubric SHA-256 bindings checked by `VideoQA_Validation_Workflow/validation/receive.py`), and rebuild `review.html` + `review_manifest.json`.
   - Normalize top-level ZIP directory to `review/` (`review/video.mp4`, `review/questions.bilingual.json`, `review/questions.json`, `review/audit.production.json`, `review/review_manifest.json`, `review/review.html`).
   - NEVER overwrite original source ZIPs. Preserve `video.mp4` bytes unchanged (exact SHA-256 match).
4. **Mandatory Verification Gate**:
   - Run `python3 -X utf8 <VQA_ROOT>/VideoQA_Validation_Workflow/validation/receive.py <out_zip> --output /tmp/chk_<tag>` and confirm **`rc=0`** with zero binding, projection, or rubric errors.
   - Clean up `/tmp/chk_<tag>` and any temporary extracted frames immediately afterwards using Python `shutil.rmtree` (never `rm -rf`).
5. **Atomic Registration**:
   - Do not hand-edit `supply_pool.json` or `eval_queue.json` inside worker sessions; let `codex_rework_pool.py` or `verify_and_register_pool.py` register verified ZIPs atomically under `fcntl.flock`.
