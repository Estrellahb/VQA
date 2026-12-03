# Visual QC Rejection Surgical Rework Brief Template (`pi_rejected_needs_fix` -> `_v2.zip`)

## Mission
Fix VideoQA packages rejected during silent-visual answer-audit QC (`status="pi_rejected_needs_fix"`), rebuild clean new-version `_v2.zip` packages with 100% consistent Chinese + English question cards and valid hash/rubric bindings, independently verify every `_v2.zip` via `validation/receive.py` (`rc=0`), and enqueue them for fresh evaluation (**NEVER reuse old evaluation scores!**).

## Absolute Rules
1. **Must genuinely visually inspect video frames** (silent / audio-free, extract frames with `ffmpeg` or `visual_frames.py` around every defective timestamp, at most `<= 3` images per turn, resize wide sheets to `<= 1280px`) before finalizing any edit.
2. **Preserve difficulty & avoid `result_fail_too_easy`**:
   - Inspect the original evaluation `results.zip` alongside `qc-report.md`.
   - Do NOT weaken questions into trivial give-aways; make prompts unambiguous, strictly scoped, and visually verifiable so they pass BOTH visual QC AND frontier-model difficulty gates.
   - If the original pack had tight difficulty headroom (e.g., `9/10` on one round) where fixing the defect would push a round to `100%`, also harden 1–2 easiest questions cleanly using verified silent visual evidence.
3. **Strict Bilingual Consistency & Binding Integrity**:
   - Edit BOTH Chinese & English in `review/questions.bilingual.json`, regenerate exact English projection `review/questions.json`, update `review/audit.production.json` (`answer_rubric`, `quality_check`, and all language/rubric SHA-256 bindings required by `VideoQA_Validation_Workflow/validation/receive.py`), and rebuild `review/review.html` + `review/review_manifest.json`.
   - Preserve `video.mp4` bytes unchanged and NEVER overwrite original source archives.
4. **NEVER expose secrets, API keys, tokens, or `.env.local`**.

## Common Visual QC Defect Archetypes & Standard Surgical Fixes

| Defect Archetype | Root Cause | Standard Surgical Fix |
|---|---|---|
| **1. Timed-Prefix Scope Leak (`within_cutoff`)** | Earlier shots inside `[0, cutoff]` already show a visual cue that contradicts a gold answer claiming "not yet visible", because the prompt did not restrict scope to the intended montage/segment. | Visually verify both earlier shots and target segment. Explicitly scope the prompt (ZH & EN) to the specific target sequence (excluding earlier shots), OR accurately update gold & rubric to reflect all visible evidence up to `cutoff` while keeping follow-up `T02` coherent. |
| **2. Multi-Candidate Prompt Ambiguity** | Two on-screen items/blocs/actors satisfy the literal wording of the question, causing downstream dialogue turns to inherit multiple valid interpretations. | Visually verify the exact visual table/display. Add an objective exclusion clause in BOTH ZH & EN prompts (e.g., excluding the self-referential item) so the target is 100% unique, and confirm downstream dialogue turns resolve cleanly. |
| **3. Incomplete / Imprecise Visual Cue or Sequence** | A broad prompt admits two equally prominent visual cues (e.g., both performer grouping changes AND color-coded lighting), or the gold wording misstates counts/order (e.g., plural vs singular). | Visually verify dense frames (`<= 0.1–0.2s`) across the entire window. Either scope the prompt to the exact observable sequence/cue being tested, or update both prompt and rubric so every accurate observable cue and exact sequence count is faithfully represented. |
| **4. Gold Factual Error / Cutoff Transition Overshoot** | Gold misreads a small visual overlay (e.g., missing a curve/highlight on one of three items), or `query_time_sec` sits slightly after a scene transition into a new shot not covered by gold. | Visually verify exact frames around the transition. Correct the factual claim in gold + evidence + rubric, or shift `query_time_sec` earlier (with `>= 0.15s` safety margin before the transition) across `questions.bilingual.json`, `questions.json`, `audit.production.json`, and `review.html`. |

## Mandatory Verification Gate
1. Run `python3 -X utf8 <VQA_ROOT>/VideoQA_Validation_Workflow/validation/receive.py <out_zip> --output /tmp/chk_<tag>` and verify **`rc=0`**.
2. Clean up `/tmp/chk_<tag>` and all temporary frames using Python `shutil.rmtree`.
3. Register verified `_v2.zip` files atomically via `codex_rework_pool.py` or `verify_and_register_pool.py`.
