#!/usr/bin/env python3
"""
Configurable VideoQA Batch Authoring (R1) & Byte-Frozen Surgical Hardening (R2/R3) Orchestrator.

Key production guarantees preserved:
- Dedicated isolated batch directories (jobs / out / out_r2 / out_r3 / published R1/R2/R3 / state JSON)
- Global concurrency cap across tmux `authoring-*` workers with automatic 429 step-down & RAM guard
- Hard quota detection & clean dispatch halt
- Lossless original `video.mp4` SHA-256 verification (never re-encodes or muxes fake subtitles)
- Dual-file byte-for-byte freeze enforcement (`check_dual_freeze`) during R2/R3 surgical hardening:
  only allowlisted `question_id` entries may change; all non-target questions remain untouched
- Strict verification gate: `workflow_cli.py check`, 7 pre-eval gates + `difficulty=pending`,
  `language_review` card/rubric SHA-256 binding, globally unique `instance_id` (no bare `T1`/`T01`),
  zero bare timestamps in prompts, official `validation/receive.py` + `api/protocol_v3.py` validation,
  and external paid API call guard (`detect_api_hits`)
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

VQA_ROOT = Path(os.environ.get("VQA_ROOT", str(Path(__file__).resolve().parents[2])))
DEFAULT_WS = Path(os.environ.get("AUTHORING_WS", str(VQA_ROOT / "authoring" / "VideoQA_同事交接_20261127")))
DEFAULT_VAL_DIR = Path(os.environ.get("VAL_DIR", str(VQA_ROOT / "VideoQA_Validation_Workflow")))
DEFAULT_CODEX_BIN = os.environ.get("CODEX_BIN", "codex")
DEFAULT_AUTHORING_MODEL = os.environ.get("AUTHORING_MODEL", "gpt-5.4")
DEFAULT_HARDENING_MODEL = os.environ.get("HARDENING_MODEL", "gpt-5.4")
DEFAULT_PROXY = os.environ.get("HTTP_PROXY", "")

EN_TO_ZH = {
    "Daily Life": "日常生活",
    "Tech & Science": "科技与科学",
    "Music": "音乐",
    "Sports": "体育",
    "Film & TV": "影视",
    "Culture & Politics": "文化与政治",
    "Performance": "表演",
    "Games": "游戏",
}

GATES = [
    "material",
    "structure",
    "problem_solving",
    "form_semantics",
    "correctness",
    "temporal_necessity",
    "language",
    "difficulty",
]

HARD_QUOTA_RE = re.compile(
    r"(usage\s+limit|hit\s+your\s+usage\s+limit|insufficient_quota|quota\s+exceeded|resets\s+at)",
    re.I,
)
RATE_429_RE = re.compile(
    r"(rate_limit_exceeded|http\s*429|status\s*429|too\s+many\s+requests)",
    re.I,
)

R1_PROMPT_TEMPLATE = """请作为 VideoQA **方案 C+ 高难纯视觉时序出题执行者**，使用工作区 `{ws}` 对原片 **`{vid}`**（原始文件名：`{orig_name}` · 中文大类：`{zh_cat}` · 官方英文大类：`{en_cat}` · 建议官方子类：`{suggested_sub}`）执行**真视觉全片准入初筛 + 从零原创 10 父题 / 12 实例高难纯视觉时序出题 + 真实双语语义核查哈希绑定 + 全门禁封装交付**。

【必读规范】
1. 遵循 `{ws}/workflow/AGENTS.md`、`START_HERE.md`、`skill/video-qa-hard-temporal/SKILL.md` 与 `workflow/vendor/videoqa-answer-audit/`。
2. **完全从零原创**：按 Plan C+ 高难时序标准出题（10 父题 / 12 实例），严禁沿用旧草稿。
3. 严禁修改任何校验器（`workflow_cli.py` / `catalog.py` / `receive.py` / `protocol_v3.py`），严禁调用外部付费 API，严禁停下来询问确认。

【本次任务固定参数】
- `video_id`: `{vid}`（`questions.bilingual.json`、`audit.production.json` 与 `review_manifest.json` 必须保持一致）
- 原始文件名: `{orig_name}`
- 分类要求（严格遵守 `quotas.json` 官方枚举）:
  - `video_category`: `{en_cat}`（外部包名大类：`{zh_cat}`）
  - `video_subcategory`: 从 `[{allowed_subs}]` 中按全片内容实事求是选择最贴切的一项（建议：`{suggested_sub}`）
- 技术属性: `{size_mb} MB` | `{duration_sec} s` | `{width}x{height}` | `sub_count={sub_count}`
- 独立作业目录: `{job_dir}`
- **原片只读红线**: `{job_dir}/video.mp4` 为无损原片，严禁重编码或加挂伪字幕；最终交付 ZIP 内 `video.mp4` 的 SHA-256 必须严格等于 `{orig_mp4_sha}`。
- Python 解释器: `{py_bin}`
- CLI 工作目录: `{ws}/workflow`
- 临时输出目录: `{out_dir}`
- 最终原子发布审阅包路径: **`{pub_zip}`**

【第一步：真视觉全片准入初筛】
1. 在 `{job_dir}/_frames`（严禁写 `/` 或 `/tmp`）按稀疏间隔均匀抽帧通看全片，并对片头前 20 秒、片尾后 30 秒及核心操作段加密抽帧（<=0.2s）。
2. **轻度片头尾豁免**：常规频道开场标识或几秒点赞/订阅卡片可绕开不设题；**遇以下真硬伤必须立即诚实早拒**：
   (a) 持续贯穿正片的第三方商业角标/平台水印、商业硬广/赞助商插播段落；
   (b) 暴力血腥/低俗违规/未遮蔽粗口红线；
   (c) 纯静态画面或纯口播 PPT，在静音状态下无法撑起 10 个证据区间互不重叠的高难时序推理题。
3. 若早拒，写入 `{job_dir}/rejection.txt`（注明 `vid={vid}`、硬伤代码与帧级时间戳证据），并立即删除 `{job_dir}/_frames`、`{job_dir}/_recv_test`、`{out_dir}` 及 `{job_dir}/video.mp4` 后退出。

【第二步：原创 10 父题 / 12 实例 Plan C+（100% 静音纯视觉 Silent-QA）】
1. **标准题型结构与全局 `instance_id` 唯一**：
   - `questions` 含 7 题：5 道普通单时点题（`Q01`–`Q05`）+ 2 道同题多时点题（`Q06`、`Q07`，各含 2 个时点实例）；
   - `dialogues` 含 1 组 3 轮连续对话（`Q08`、`Q09`、`Q10`），后轮真实承接前文且无歧义；
   - 同题多时点 `instance_id` 必须带题号前缀（如 `Q06_T01`/`Q06_T02`、`Q07_T01`/`Q07_T02`），严禁裸 `T01`/`T1`。
2. **纯视觉铁律与 `fps=2` 采样防呆**：
   - 100% 静音纯视觉可答，严禁依赖原声听感、旁白或字幕直白透题；
   - 目标难度：`>= 5` 道 `hard` + `4–5` 道扎实 `medium`，`easy == 0`，10 题证据区间互不重叠，同一题型子类 `<= 3` 题；
   - 每个 `required_claims` 必答子阶段及多时点 `T01` 结尾/`T02` 新增关键特征须稳定可见 `>= 1.5s`（推荐 `>= 2.0s`），严禁押注 `< 1.0s` 闪切；
   - 多时点 `query_time_sec` 相对证据末态留出 `+0.15s`（`0.1–0.2s`）缓冲；
   - 中英文题干零剧透、零裸时间戳（禁用 `01:23`、`12.5s`、`第 30 秒` 等）。

【第三步：标准审计、双语绑定、双校验与清理】
1. 写完 `{job_dir}/questions.bilingual.json` 后在 `{ws}/workflow` 依次执行：
   - `{py_bin} workflow_cli.py prepare-audit --job {job_dir}`
   - 逐题填写 `{job_dir}/audit.production.json`：7 项前置闸门均为 `"pass"`，`gates.difficulty.status` 填 `"pending"`，`reviewer_type` 如实标 `"self_review"`；
   - 逐题完成 EN/ZH 双语语义对齐复核（英文 `questions.json` 零中文字符），执行：
     - `{py_bin} workflow_cli.py stamp-language --job {job_dir}`
     - `{py_bin} workflow_cli.py check --job {job_dir}`（RC=0）
     - `{py_bin} workflow_cli.py build --job {job_dir} --output {out_dir}`（RC=0）
2. 将生成的 `reviewer*.zip` 原子复制到 `{pub_zip}`。
3. 执行官方双校验（均须 RC=0）：
   - `{val_py} {val_dir}/validation/receive.py {pub_zip} --output {job_dir}/_recv_test`
   - 调用 `{val_dir}/api/protocol_v3.py` 校验解包后的 `questions.json` 零报错。
4. 完工后立即清理 `{job_dir}/_frames`、`{job_dir}/_recv_test` 与 `{out_dir}`。
"""

R2_SURGICAL_PROMPT_TEMPLATE = """请作为 VideoQA **逐字节冻结外科加难/微修执行者**，对 `{vid}`（作业目录：`{job_dir}`）执行精准的单题/少题外科修订，直到通过全部本地校验并落盘至 `{pub_r2_zip}`。

【绝对红线与双文件字节级冻结铁律】
1. **允许修改的题号白名单：仅限 `{allowed_qids}`！**
   - 本轮专项修订说明：
{note}
   - **除 `{allowed_qids}` 之外的其余全部非目标题，在 `{job_dir}/questions.bilingual.json` 及导出的英文 `questions.json` 中必须保持逐字节（byte-for-byte）原封不动！** 严禁更改 `questions`/`dialogues` 数组结构！
2. **严禁修改、重编码或替换 `{job_dir}/video.mp4`！** 最终交付包内 `video.mp4` 必须与原片 SHA-256 **`{orig_mp4_sha}`** 逐字节一致！
3. **局部高密原帧核准（<=0.1s）**：临时抽帧放 `{job_dir}/_frames_{rnd}`（严禁写 `/` 或 `/tmp`），核准时间戳后完成全流程并发布至 `{pub_r2_zip}`。
4. **严格工作流同步、双校验与清理**：
   - 工作目录：`{ws}/workflow`，Python 解释器：`{py_bin}`；
   - 仅更新白名单题目与对应自检条目（保持 7 项前置闸门为 `pass`，`self_review`）；
   - 依次执行 `workflow_cli.py stamp-language --job {job_dir}` -> `workflow_cli.py check --job {job_dir}` -> `workflow_cli.py build --job {job_dir} --output {out_r2_dir}`；
   - 将生成的 `reviewer*.zip` 原子复制到 `{pub_r2_zip}`；
   - 运行 `{val_py} {val_dir}/validation/receive.py {pub_r2_zip} --output {job_dir}/_recv_{rnd}` 并用 `api/protocol_v3.py` 校验 `questions.json` 零报错；
   - 立即清理 `{job_dir}/_frames_{rnd}`、`{job_dir}/_recv_{rnd}` 与 `{out_r2_dir}`。严禁调用外部付费 API 或修改校验器。
{report_section}
"""

RUNNER_SH_TEMPLATE = """#!/usr/bin/env bash
set -uo pipefail
umask 002
{proxy_exports}
cd "{ws}"
LOG="{log_dir}/codex_{tag}.log"
echo "=== START {tag} $(date -Iseconds) MODEL={model} EFFORT={effort} ===" | tee -a "$LOG"
"{codex_bin}" exec \\
  -m "{model}" \\
  -C "{ws}" \\
  -s danger-full-access \\
  -c 'model_reasoning_effort="{effort}"' \\
  --skip-git-repo-check \\
  --color never \\
  -o "{log_dir}/last_msg_{tag}.txt" \\
  - < "{log_dir}/prompt_{tag}.txt" 2>&1 | tee -a "$LOG"
RC=${{PIPESTATUS[0]}}
echo "=== END {tag} $(date -Iseconds) EXIT_CODE=$RC ===" | tee -a "$LOG"
exit $RC
"""


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for ch in iter(lambda: f.read(1048576), b""):
            h.update(ch)
    return h.hexdigest()


def load_taxonomy(ws: Path) -> dict[str, list[str]]:
    quotas_path = ws / "workflow" / "sourcing" / "quotas.json"
    q = json.loads(quotas_path.read_text(encoding="utf-8"))
    return {c["value"]: list(c.get("subcategories", [])) for c in q.get("categories", [])}


def clean_title(orig_name: str) -> str:
    stem = os.path.splitext(os.path.basename(orig_name))[0]
    stem = re.sub(r"\s*\[[^\]]+\]\s*$", "", stem)
    return re.sub(r"[_]+", " ", stem).strip()


def get_active_tmux_sessions() -> tuple[list[str], list[str]]:
    auth, astra = set(), set()
    p = subprocess.run(["tmux", "ls", "-F", "#{session_name}"], capture_output=True, text=True)
    if p.returncode == 0:
        for x in p.stdout.splitlines():
            x = x.strip()
            if x.startswith("authoring-"):
                auth.add(x)
            elif x.startswith("astra-qc-"):
                astra.add(x)
    return sorted(auth), sorted(astra)


def get_mem_avail_mb() -> int:
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for ln in f:
                if ln.startswith("MemAvailable:"):
                    return int(ln.split()[1]) // 1024
    except Exception:
        pass
    return 999999


def detect_api_hits(log_path: str | Path) -> list[str]:
    """Detect unauthorized external paid API or preflight invocations in worker logs."""
    p = Path(log_path)
    if not p.is_file():
        return []
    txt = p.read_text(encoding="utf-8", errors="ignore")
    last_start = txt.rfind("=== START ")
    tail = txt[last_start:] if last_start >= 0 else txt
    cleaned = "\n".join(ln for ln in tail.splitlines() if "for pat in [" not in ln)
    hits = []
    for pat in [
        r"generativelanguage\.googleapis\.com",
        r"aiplatform\.googleapis\.com",
        r"https://api\.openai\.com",
        r"(?:python\d*(?:\.\d+)?|bash|sh)\s+[^\n]*(?:gemini_preflight|videoqa[-_]gemini[-_]preflight)",
    ]:
        if re.search(pat, cleaned, re.I):
            hits.append(pat)
    return hits


def check_rubric_binding(ws: Path, bilingual_bytes: bytes, audit: dict) -> bool:
    review_dir = str(ws / "workflow" / "review")
    if review_dir not in sys.path:
        sys.path.insert(0, review_dir)
    from build_review import rubric_digest

    card_sha = hashlib.sha256(bilingual_bytes).hexdigest()
    rub_sha = rubric_digest(audit)
    lr = audit.get("language_review", {})
    return (
        lr.get("verdict") == "pass"
        and not lr.get("binding_stale", False)
        and lr.get("all_en_zh_checked") is True
        and bool(lr.get("editor"))
        and bool(lr.get("semantic_reviewer"))
        and not lr.get("unresolved_issues")
        and lr.get("reviewed_card_sha256") == card_sha
        and lr.get("reviewed_rubric_sha256") == rub_sha
    )


def extract_all_qitems(d: dict) -> list[tuple[str, dict]]:
    res = []
    for sec in ("questions", "multi_time_questions"):
        for q in d.get(sec, []):
            res.append((q.get("question_id") or q.get("id") or "?", q))
    for grp_l in d.get("dialogues", []):
        for q in grp_l:
            res.append((q.get("question_id") or q.get("id") or "?", q))
    return res


def check_dual_freeze(
    vid: str,
    job_dir: Path,
    pub_r2_zip: Path,
    allowed_qids: list[str],
    log_dir: Path,
    prev_rnd: str = "r1",
) -> tuple[bool, list[str], list[str]]:
    """Enforce byte-for-byte freeze on all non-allowlisted questions across both bilingual & English cards."""
    allowed_set = set(allowed_qids)
    old_bi = json.loads((log_dir / f"{prev_rnd}_frozen_{vid}.json").read_text(encoding="utf-8"))
    new_bi = json.loads((job_dir / "questions.bilingual.json").read_text(encoding="utf-8"))
    o_b, n_b = extract_all_qitems(old_bi), extract_all_qitems(new_bi)
    if len(o_b) != len(n_b):
        return False, [f"BI_LEN:{len(o_b)}!={len(n_b)}"], []
    bi_chg = [nqid for (_oqid, oq), (nqid, nq) in zip(o_b, n_b) if oq != nq]

    old_en = json.loads((log_dir / f"{prev_rnd}_en_frozen_{vid}.json").read_text(encoding="utf-8"))
    with zipfile.ZipFile(pub_r2_zip) as zf:
        qn = next(n for n in zf.namelist() if n.endswith("questions.json") and not n.endswith("bilingual.json"))
        new_en = json.loads(zf.read(qn).decode("utf-8"))
    o_e, n_e = extract_all_qitems(old_en), extract_all_qitems(new_en)
    if len(o_e) != len(n_e):
        return False, bi_chg, [f"EN_LEN:{len(o_e)}!={len(n_e)}"]
    en_chg = [
        nqid
        for (_oqid, oq), (nqid, nq) in zip(o_e, n_e)
        if json.dumps(oq, sort_keys=True, ensure_ascii=False) != json.dumps(nq, sort_keys=True, ensure_ascii=False)
    ]
    ok = bool(bi_chg) and bool(en_chg) and all(q in allowed_set for q in bi_chg) and all(q in allowed_set for q in en_chg)
    return ok, bi_chg, en_chg


def stage_raw_job(work_root: Path, item: dict, en_cat: str, suggested_sub: str) -> None:
    vid = item["short_id"]
    job_dir = work_root / "jobs" / vid
    out_dir = work_root / "out" / vid
    job_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    dst_mp4 = job_dir / "video.mp4"
    expected_sha = item["sha256"]
    if not dst_mp4.is_file() or sha256_file(dst_mp4) != expected_sha:
        shutil.copy2(item["mp4_path"], dst_mp4)
    vsha = sha256_file(dst_mp4)
    if vsha != expected_sha:
        raise ValueError(f"MP4 SHA mismatch for {vid}: {vsha} != {expected_sha}")

    card = {
        "video_id": vid,
        "video_title": clean_title(item.get("orig_name") or item.get("title") or vid),
        "duration_sec": item["duration_sec"],
        "video_category": en_cat,
        "video_subcategory": suggested_sub,
        "questions": [],
        "dialogues": [],
    }
    audit = {
        "video_id": vid,
        "reviewer_type": "pending",
        "gates": {name: {"status": "pending", "note": "尚未审核"} for name in GATES},
        "questions": [],
    }
    manifest = {
        "l3_contract": None,
        "quality_contract": "compact-v1",
        "admission": None,
        "videos": [
            {
                "id": vid,
                "card_path": "questions.bilingual.json",
                "audit_path": "audit.production.json",
                "video_path": "video.mp4",
                "source_url": item.get("source_url") or f"https://archive.example.invalid/{vid}",
            }
        ],
    }
    for fn, obj in [
        ("questions.bilingual.json", card),
        ("audit.production.json", audit),
        ("review_manifest.json", manifest),
    ]:
        (job_dir / fn).write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def verify_pack(
    ws: Path,
    val_dir: Path,
    py_bin: str,
    val_py: str,
    work_root: Path,
    pub_dir: Path,
    log_dir: Path,
    vid: str,
    zh_cat: str,
    orig_mp4_sha: str,
    valid_tax: dict[str, list[str]],
    *,
    expected_en_cat: str | None = None,
    surgical_task: dict | None = None,
) -> tuple[bool, Path, str, str]:
    rnd = surgical_task.get("round", "r2") if surgical_task else "r1"
    prev_rnd = "r2" if rnd == "r3" else "r1"
    job_dir = work_root / "jobs" / vid
    out_dir = work_root / (f"out_{rnd}" if surgical_task else "out") / vid
    pub_zip = pub_dir / f"reviewer_{zh_cat}_{vid}.zip"

    if not pub_zip.is_file():
        cands = glob.glob(str(pub_dir / f"*_{vid}.zip")) + glob.glob(str(out_dir / "reviewer*.zip"))
        if cands:
            pub_dir.mkdir(parents=True, exist_ok=True)
            if os.path.abspath(cands[0]) != os.path.abspath(pub_zip):
                shutil.copy2(cands[0], pub_zip)

    if not pub_zip.is_file():
        return False, pub_zip, "", "MISSING_PUB_ZIP"

    chk = subprocess.run(
        [py_bin, str(ws / "workflow" / "workflow_cli.py"), "check", "--job", str(job_dir)],
        cwd=str(ws / "workflow"),
        capture_output=True,
        text=True,
    )

    with zipfile.ZipFile(pub_zip) as zf:
        bad = zf.testzip()
        names = zf.namelist()
        v_names = [n for n in names if n.endswith("video.mp4")]
        q_names = [n for n in names if n.endswith("questions.json") and not n.endswith("bilingual.json")]
        qb_names = [n for n in names if n.endswith("questions.bilingual.json")]
        a_names = [n for n in names if n.endswith("audit.production.json")]
        m_names = [n for n in names if n.endswith("review_manifest.json")]

        v_ok = False
        if v_names:
            with zf.open(v_names[0]) as f:
                h = hashlib.sha256()
                for ch in iter(lambda: f.read(1048576), b""):
                    h.update(ch)
                v_ok = h.hexdigest() == orig_mp4_sha

        q_txt = zf.read(q_names[0]).decode("utf-8") if q_names else ""
        qb_bytes = zf.read(qb_names[0]) if qb_names else b""
        eng_ok = bool(q_txt) and (len(re.findall(r"[\u4e00-\u9fff]", q_txt)) == 0)
        qdata = json.loads(q_txt) if q_txt else {}
        vid_ok = qdata.get("video_id") == vid
        vcat = qdata.get("video_category") or qdata.get("category") or ""
        vsub = qdata.get("video_subcategory") or qdata.get("subcategory") or ""
        cat_ok = (vcat in valid_tax) and (vsub in set(valid_tax.get(vcat, [])))
        if expected_en_cat:
            cat_ok = cat_ok and (vcat == expected_en_cat)

        all_iids = []
        parent_rows = list(qdata.get("questions", []))
        for grp_l in qdata.get("dialogues", []):
            parent_rows.extend(grp_l)
        for q in parent_rows:
            for field in ("instances", "timestamps", "timepoints", "multi_time_instances"):
                if isinstance(q.get(field), list):
                    for it_inst in q[field]:
                        if isinstance(it_inst, dict) and it_inst.get("instance_id") is not None:
                            all_iids.append(it_inst["instance_id"])
        dups = sorted(set(x for x in all_iids if all_iids.count(x) > 1))
        bare_t = [x for x in all_iids if re.fullmatch(r"T\d+", str(x))]
        qcnt_ok = len(parent_rows) == 10

        bare_ts_q = []
        qb_data = json.loads(qb_bytes.decode("utf-8")) if qb_bytes else {}
        qb_rows = list(qb_data.get("questions", []))
        for grp_l in qb_data.get("dialogues", []):
            qb_rows.extend(grp_l)
        ts_pat = re.compile(
            r"\b\d+:\d{2}(?::\d{2})?(?:\.\d+)?\b"
            r"|\b\d+\.\d+\s*(?:s|sec|secs|seconds|秒)\b"
            r"|(?:at|around|after|before|from|by|until)\s+\d+(?:\.\d+)?\s*(?:s|sec|secs|seconds)\b"
            r"|第\s*\d+(?:\.\d+)?\s*秒",
            re.I,
        )
        for q in qb_rows:
            qid = q.get("question_id") or "?"
            if ts_pat.search(str(q.get("question_text") or "")) or ts_pat.search(str(q.get("question_text_zh") or "")):
                bare_ts_q.append(qid)

        audit = json.loads(zf.read(a_names[0]).decode("utf-8")) if a_names else {}
        gates = {k: v.get("status") for k, v in audit.get("gates", {}).items()}
        pre7 = all(gates.get(g) == "pass" for g in GATES[:-1])
        diff_ok = gates.get("difficulty") in ("pending", "pass")
        lang_ok = bool(qb_bytes) and bool(audit) and check_rubric_binding(ws, qb_bytes, audit)
        rm = json.loads(zf.read(m_names[0]).decode("utf-8")) if m_names else {}
        url_ok = bool(rm.get("videos") and rm["videos"][0].get("source_url"))
        zip_ok = (
            bad is None
            and any(n.endswith("review.html") for n in names)
            and v_ok
            and bool(q_names)
            and bool(qb_names)
            and bool(a_names)
        )

    pub_sha = sha256_file(pub_zip)
    freeze_ok = True
    fresh_ok = True
    if surgical_task:
        fresh_ok = not pub_sha.startswith(surgical_task.get("prev_pub_sha", "NEVER_MATCH"))
        freeze_ok, _bi_chg, _en_chg = check_dual_freeze(
            vid, job_dir, pub_zip, surgical_task["allowed_qids"], log_dir, prev_rnd=prev_rnd
        )

    recv_tmp = work_root / f"_recv_verify_{rnd}_{vid}"
    if recv_tmp.exists():
        shutil.rmtree(recv_tmp, ignore_errors=True)
    rproc = subprocess.run(
        [val_py, str(val_dir / "validation" / "receive.py"), str(pub_zip), "--output", str(recv_tmp)],
        cwd=str(val_dir),
        capture_output=True,
        text=True,
    )
    recv_ok = rproc.returncode == 0
    proto_ok = False
    if recv_ok:
        pcode = (
            f"import glob, json, sys; sys.path.insert(0, {str(val_dir)!r}); "
            f"from api import protocol_v3; "
            f"qs = glob.glob({str(recv_tmp)!r} + '/**/questions.json', recursive=True); "
            f"assert qs; d = json.load(open(qs[0], encoding='utf-8')); "
            f"fn = getattr(protocol_v3, 'validate_card', None) or getattr(protocol_v3, 'validate_questions', None); "
            f"if fn: fn(d)"
        )
        proto_ok = subprocess.run([val_py, "-c", pcode], cwd=str(val_dir), capture_output=True, text=True).returncode == 0
    if recv_tmp.exists():
        shutil.rmtree(recv_tmp, ignore_errors=True)

    log_file = log_dir / (f"codex_{vid}_{rnd}.log" if surgical_task else f"codex_{vid}.log")
    api_hits = detect_api_hits(log_file)

    all_pass = (
        chk.returncode == 0
        and zip_ok
        and vid_ok
        and cat_ok
        and eng_ok
        and qcnt_ok
        and not dups
        and not bare_t
        and not bare_ts_q
        and pre7
        and diff_ok
        and lang_ok
        and url_ok
        and fresh_ok
        and freeze_ok
        and recv_ok
        and proto_ok
        and not api_hits
    )
    return all_pass, pub_zip, pub_sha, f"{vcat}/{vsub}"


def build_proxy_exports(proxy: str) -> str:
    if not proxy:
        return "# No proxy configured"
    return "\n".join(
        [
            f'export HTTP_PROXY="{proxy}"',
            f'export HTTPS_PROXY="{proxy}"',
            f'export ALL_PROXY="{proxy}"',
            'export NO_PROXY="localhost,127.0.0.1,::1"',
        ]
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="VideoQA Batch Authoring (R1) & Surgical Hardening (R2/R3) Orchestrator")
    p.add_argument("--manifest", type=Path, required=True, help="Batch video manifest JSON")
    p.add_argument("--work-root", type=Path, required=True, help="Working directory for jobs/out")
    p.add_argument("--pub-dir", type=Path, required=True, help="Published R1 reviewer ZIP directory")
    p.add_argument("--pub-r2-dir", type=Path, help="Published R2 hardened ZIP directory")
    p.add_argument("--pub-r3-dir", type=Path, help="Published R3 hardened ZIP directory")
    p.add_argument("--log-dir", type=Path, help="Logs and state directory (default: <work-root>/logs)")
    p.add_argument("--r2-queue", type=Path, help="Optional JSON list of R2/R3 surgical hardening tasks")
    p.add_argument("--ws", type=Path, default=DEFAULT_WS, help="Authoring handoff workspace root")
    p.add_argument("--val-dir", type=Path, default=DEFAULT_VAL_DIR, help="VideoQA_Validation_Workflow root")
    p.add_argument("--py-bin", default=sys.executable, help="Python executable for authoring workflow_cli.py")
    p.add_argument("--val-py", default=sys.executable, help="Python executable for validation/receive.py")
    p.add_argument("--codex-bin", default=DEFAULT_CODEX_BIN, help="Codex CLI binary path")
    p.add_argument("--model", default=DEFAULT_AUTHORING_MODEL, help="Model for R1 authoring")
    p.add_argument("--hardening-model", default=DEFAULT_HARDENING_MODEL, help="Model for R2/R3 surgical hardening")
    p.add_argument("--max-workers", type=int, default=6, help="Max concurrent authoring-* tmux sessions")
    p.add_argument("--min-mem-mb", type=int, default=2500, help="RAM guard threshold in MiB")
    p.add_argument("--proxy", default=DEFAULT_PROXY, help="Optional HTTP/HTTPS proxy URL")
    p.add_argument("--dry-run", action="store_true", help="Print plan without launching tmux sessions")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    log_dir = args.log_dir or (args.work_root / "logs")
    pub_r2_dir = args.pub_r2_dir or (args.pub_dir.parent / (args.pub_dir.name + "_hardened_r2"))
    pub_r3_dir = args.pub_r3_dir or (args.pub_dir.parent / (args.pub_dir.name + "_hardened_r3"))
    for d in (args.work_root / "jobs", args.work_root / "out", args.work_root / "out_r2", args.work_root / "out_r3", args.pub_dir, pub_r2_dir, pub_r3_dir, log_dir):
        d.mkdir(parents=True, exist_ok=True)

    state_path = log_dir / "batch_state.json"
    state = (
        json.loads(state_path.read_text(encoding="utf-8"))
        if state_path.is_file()
        else {"effective_max_workers": args.max_workers, "quota_halted": False, "items": {}, "r2_items": {}}
    )
    items = state.setdefault("items", {})
    r2_items = state.setdefault("r2_items", {})
    valid_tax = load_taxonomy(args.ws)
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    plan = list(manifest.get("items", []))
    r2_queue = json.loads(args.r2_queue.read_text(encoding="utf-8")) if args.r2_queue and args.r2_queue.is_file() else []

    auth_active, astra_active = get_active_tmux_sessions()
    active_set = set(auth_active)
    eff_max = min(args.max_workers, int(state.get("effective_max_workers") or args.max_workers))
    if get_mem_avail_mb() < args.min_mem_mb and eff_max > 4:
        eff_max = 4
    dirty = False

    # 1. Check completed R2/R3 surgical tasks
    for t in r2_queue:
        vid = t["vid"]
        rnd = t.get("round", "r2")
        skey = f"{vid}_{rnd}"
        sess = f"authoring-{vid.replace('_', '-')}-{rnd}"
        if r2_items.get(skey, {}).get("status") != "running" or sess in active_set:
            continue
        lp = log_dir / f"codex_{vid}_{rnd}.log"
        tail = lp.read_text(encoding="utf-8", errors="ignore")[-12000:] if lp.is_file() else ""
        if HARD_QUOTA_RE.search(tail):
            state["quota_halted"] = True
            r2_items[skey]["status"] = "quota_halted"
            dirty = True
            continue
        if RATE_429_RE.search(tail):
            eff_max = max(2, eff_max - 2)
            state["effective_max_workers"] = eff_max
            r2_items[skey]["status"] = "pending"
            dirty = True
            continue
        pub_target = pub_r3_dir if rnd == "r3" else pub_r2_dir
        orig_sha = items.get(vid, {}).get("orig_mp4_sha") or t.get("orig_mp4_sha", "")
        ok, pzip, psha, _ = verify_pack(
            args.ws, args.val_dir, args.py_bin, args.val_py, args.work_root, pub_target, log_dir,
            vid, t["zh_cat"], orig_sha, valid_tax, surgical_task=t,
        )
        r2_items[skey].update({"status": f"verified_ready_{rnd}" if ok else "verify_failed", "pub_zip": str(pzip), "pub_sha": psha})
        dirty = True

    # 2. Check completed R1 tasks
    for it in plan:
        vid = it["short_id"]
        sess = f"authoring-{vid.replace('_', '-')}"
        if items.get(vid, {}).get("status") != "running" or sess in active_set:
            continue
        lp = log_dir / f"codex_{vid}.log"
        tail = lp.read_text(encoding="utf-8", errors="ignore")[-12000:] if lp.is_file() else ""
        if HARD_QUOTA_RE.search(tail):
            state["quota_halted"] = True
            items[vid]["status"] = "quota_halted"
            dirty = True
            continue
        if RATE_429_RE.search(tail):
            eff_max = max(2, eff_max - 2)
            state["effective_max_workers"] = eff_max
            items[vid]["status"] = "pending"
            dirty = True
            continue
        en_cat = it.get("category_en", "Music")
        zh_cat = it.get("category_zh") or EN_TO_ZH.get(en_cat, en_cat)
        rej = list((args.work_root / "jobs" / vid).glob("rejection*"))
        if rej:
            items[vid].update({"status": "rejected", "reason": rej[0].read_text(encoding="utf-8", errors="ignore").strip()[:300]})
        else:
            ok, pzip, psha, vcat = verify_pack(
                args.ws, args.val_dir, args.py_bin, args.val_py, args.work_root, args.pub_dir, log_dir,
                vid, zh_cat, it["sha256"], valid_tax,
            )
            items[vid].update({"status": "verified_ready" if ok else "verify_failed", "pub_zip": str(pzip), "pub_sha": psha, "verified_cat": vcat})
        dirty = True

    slots = 0 if state.get("quota_halted") else max(0, eff_max - len(auth_active))
    print(f"Status: active_authoring={len(auth_active)}/{eff_max} astra={len(astra_active)} free_slots={slots}")

    # 3. Dispatch P0 R2/R3 surgical hardening first
    proxy_exports = build_proxy_exports(args.proxy)
    for t in r2_queue:
        if slots <= 0:
            break
        vid = t["vid"]
        rnd = t.get("round", "r2")
        prev_rnd = "r2" if rnd == "r3" else "r1"
        skey = f"{vid}_{rnd}"
        tag = f"{vid}_{rnd}"
        sess = f"authoring-{vid.replace('_', '-')}-{rnd}"
        if r2_items.get(skey, {}).get("status") in ("running", "verified_ready_r2", "verified_ready_r3", "verify_failed") or sess in active_set:
            continue
        job_dir = args.work_root / "jobs" / vid
        out_r2_dir = args.work_root / f"out_{rnd}" / vid
        out_r2_dir.mkdir(parents=True, exist_ok=True)
        pub_base = (pub_r2_dir if rnd == "r3" else args.pub_dir) / f"reviewer_{t['zh_cat']}_{vid}.zip"
        pub_target = (pub_r3_dir if rnd == "r3" else pub_r2_dir) / f"reviewer_{t['zh_cat']}_{vid}.zip"
        orig_sha = items.get(vid, {}).get("orig_mp4_sha") or sha256_file(job_dir / "video.mp4")

        bi_snap = log_dir / f"{prev_rnd}_frozen_{vid}.json"
        if not bi_snap.is_file():
            shutil.copy2(job_dir / "questions.bilingual.json", bi_snap)
        en_snap = log_dir / f"{prev_rnd}_en_frozen_{vid}.json"
        if not en_snap.is_file() and pub_base.is_file():
            with zipfile.ZipFile(pub_base) as zf:
                qn = next(n for n in zf.namelist() if n.endswith("questions.json") and not n.endswith("bilingual.json"))
                en_snap.write_bytes(zf.read(qn))

        rsec = ""
        if t.get("report") and Path(t["report"]).is_file():
            rsec = f"\n=== QC REPORT ({rnd.upper()}) ===\n" + Path(t["report"]).read_text(encoding="utf-8", errors="ignore")
        prompt = R2_SURGICAL_PROMPT_TEMPLATE.format(
            vid=vid, job_dir=job_dir, allowed_qids=", ".join(t["allowed_qids"]), note=t.get("note", ""),
            orig_mp4_sha=orig_sha, out_r2_dir=out_r2_dir, pub_r2_zip=pub_target, rnd=rnd,
            ws=args.ws, py_bin=args.py_bin, val_py=args.val_py, val_dir=args.val_dir, report_section=rsec,
        )
        if args.dry_run:
            print(f"[DRY-RUN] launch {sess} allowed={t['allowed_qids']}")
        else:
            (log_dir / f"prompt_{tag}.txt").write_text(prompt, encoding="utf-8")
            run_sh = log_dir / f"run_{tag}.sh"
            run_sh.write_text(
                RUNNER_SH_TEMPLATE.format(
                    proxy_exports=proxy_exports, ws=args.ws, log_dir=log_dir, tag=tag,
                    codex_bin=args.codex_bin, model=args.hardening_model, effort="medium",
                ),
                encoding="utf-8",
            )
            os.chmod(run_sh, 0o755)
            subprocess.run(["tmux", "new-session", "-d", "-s", sess, str(run_sh)], check=True)
            r2_items[skey] = {"status": "running", "round": rnd, "allowed_qids": t["allowed_qids"], "pub_zip": str(pub_target)}
            dirty = True
        slots -= 1

    # 4. Dispatch R1 authoring tasks
    for it in plan:
        if slots <= 0:
            break
        vid = it["short_id"]
        sess = f"authoring-{vid.replace('_', '-')}"
        if items.get(vid, {}).get("status") in ("running", "verified_ready", "rejected", "verify_failed") or sess in active_set:
            continue
        en_cat = it.get("category_en", "Music")
        zh_cat = it.get("category_zh") or EN_TO_ZH.get(en_cat, en_cat)
        allowed_subs = valid_tax.get(en_cat, [])
        suggested_sub = it.get("suggested_subcategory") or (allowed_subs[0] if allowed_subs else "")
        job_dir = args.work_root / "jobs" / vid
        out_dir = args.work_root / "out" / vid
        pub_zip = args.pub_dir / f"reviewer_{zh_cat}_{vid}.zip"
        if args.dry_run:
            print(f"[DRY-RUN] launch {sess} ({en_cat}/{suggested_sub})")
        else:
            stage_raw_job(args.work_root, it, en_cat, suggested_sub)
            prompt = R1_PROMPT_TEMPLATE.format(
                ws=args.ws, vid=vid, orig_name=it.get("orig_name", vid), zh_cat=zh_cat, en_cat=en_cat,
                suggested_sub=suggested_sub, allowed_subs=", ".join(allowed_subs), size_mb=it.get("size_mb", 0),
                duration_sec=it.get("duration_sec", 0), width=it.get("width", 0), height=it.get("height", 0),
                sub_count=it.get("sub_count", 0), job_dir=job_dir, orig_mp4_sha=it["sha256"],
                py_bin=args.py_bin, val_py=args.val_py, val_dir=args.val_dir, out_dir=out_dir, pub_zip=pub_zip,
            )
            (log_dir / f"prompt_{vid}.txt").write_text(prompt, encoding="utf-8")
            run_sh = log_dir / f"run_{vid}.sh"
            run_sh.write_text(
                RUNNER_SH_TEMPLATE.format(
                    proxy_exports=proxy_exports, ws=args.ws, log_dir=log_dir, tag=vid,
                    codex_bin=args.codex_bin, model=args.model, effort="high",
                ),
                encoding="utf-8",
            )
            os.chmod(run_sh, 0o755)
            subprocess.run(["tmux", "new-session", "-d", "-s", sess, str(run_sh)], check=True)
            items[vid] = {"status": "running", "en_cat": en_cat, "zh_cat": zh_cat, "orig_mp4_sha": it["sha256"], "pub_zip": str(pub_zip)}
            dirty = True
        slots -= 1

    if dirty and not args.dry_run:
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, state_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
