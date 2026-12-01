#!/usr/bin/env python3
"""
Astra QC Runner (GPT-6.2-Astra medium) — Independent Dual-Skill + Hard-Difficulty Gate.

Runs inside tmux session `astra-qc-<vid>` as the current local user (no proxy).
Zero external Gemini/Judge API calls. Never modifies source authoring packages or completed_questions/.
"""
import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

from local_config import (
    ASTRA_ROOT,
    DEFAULT_TIMEOUT_POLL_SEC,
    PREFLIGHT_SCRIPT,
    PROJECT_ROOT,
    PYTHON_BIN,
    RESULTS_FOR_REVIEW,
    RUNTIME_CONFIG,
    STATE_FILE,
    STATE_LOCK,
    build_clean_env,
    resolve_profile,
    resolve_timeouts,
)

_, _DEFAULT_PCFG = resolve_profile(None)
AUDIT_SKILL_DIR = Path(_DEFAULT_PCFG["audit_skill_dir"])
PREFLIGHT_SKILL_MD = Path(_DEFAULT_PCFG["preflight_skill_md"])
CODEX_BIN = Path(_DEFAULT_PCFG["codex_bin"])
QUOTA_PATTERNS = (
    "hit your usage limit",
    "insufficient_quota",
    "rate_limit_exceeded",
    "too many requests",
    "http 429",
    "status 429",
    "429 too many",
    "chatgpt.com/settings/usage",
)


def detect_quota_exhaustion(log_path: Path) -> str | None:
    if not log_path.is_file():
        return None
    try:
        txt = log_path.read_text(encoding="utf-8", errors="ignore")[-40000:].lower()
    except Exception:
        return None
    for pat in QUOTA_PATTERNS:
        if pat in txt:
            return pat
    return None


def check_english_questions_card(zip_path: Path) -> list[str]:
    """Free static check: questions.json must exist, parse cleanly, and contain English-only questions/answers (no CJK)."""
    import re
    cjk_re = re.compile(r"[\u4e00-\u9fff]")
    issues = []
    try:
        with zipfile.ZipFile(zip_path) as zf:
            qnames = [n for n in zf.namelist() if not n.startswith("__MACOSX/") and Path(n).name == "questions.json"]
            if len(qnames) != 1:
                return [f"Expected 1 questions.json in zip, found {len(qnames)}"]
            doc = json.loads(zf.read(qnames[0]).decode("utf-8-sig"))
        for idx, q in enumerate(doc.get("questions") or []):
            qid = q.get("question_id") or f"questions[{idx}]"
            if cjk_re.search(str(q.get("question_text") or "")):
                issues.append(f"{qid}: question_text contains CJK characters (must be English-only card)")
            if cjk_re.search(str(q.get("reference_answer") or "")):
                issues.append(f"{qid}: reference_answer contains CJK characters (must be English-only card)")
            for j, inst in enumerate(q.get("instances") or []):
                iid = inst.get("instance_id") or f"{qid}.instances[{j}]"
                if cjk_re.search(str(inst.get("reference_answer") or "")):
                    issues.append(f"{qid}/{iid}: reference_answer contains CJK characters (must be English-only card)")
        for di, dlg in enumerate(doc.get("dialogues") or []):
            turns = dlg.get("turns") if isinstance(dlg, dict) else (dlg if isinstance(dlg, list) else [])
            for ti, q in enumerate(turns or []):
                qid = q.get("question_id") or f"dialogues[{di}][{ti}]"
                if cjk_re.search(str(q.get("question_text") or "")):
                    issues.append(f"{qid}: dialogue question_text contains CJK characters")
                if cjk_re.search(str(q.get("reference_answer") or "")):
                    issues.append(f"{qid}: dialogue reference_answer contains CJK characters")
    except Exception as exc:
        issues.append(f"questions.json static read error: {exc}")
    return issues


def extract_questions_map(zip_path: Path) -> dict[str, dict]:
    """Extract canonical {question_id: obj} mapping from questions.json inside inner zip."""
    qmap: dict[str, dict] = {}
    with zipfile.ZipFile(zip_path) as zf:
        qnames = [n for n in zf.namelist() if not n.startswith("__MACOSX/") and Path(n).name == "questions.json"]
        if len(qnames) != 1:
            return qmap
        doc = json.loads(zf.read(qnames[0]).decode("utf-8-sig"))
    for q in doc.get("questions") or []:
        qid = q.get("question_id")
        if qid:
            qmap[str(qid)] = q
    for dlg in doc.get("dialogues") or []:
        turns = dlg.get("turns") if isinstance(dlg, dict) else (dlg if isinstance(dlg, list) else [])
        for q in turns or []:
            qid = q.get("question_id")
            if qid:
                qmap[str(qid)] = q
    return qmap


def load_r2_baseline(vid: str, vid_dir: Path) -> dict:
    """Load R2 verdict, frozen questions snapshot, and surgical_r3_target_qids for Plan C+ R3 re-audit."""
    r2_dir = vid_dir / "r2"
    r2_verdict = None
    vp = r2_dir / "astra_verdict.json"
    if vp.is_file():
        r2_verdict = json.loads(vp.read_text(encoding="utf-8"))
    r2_qmap = None
    sp = r2_dir / "questions_snapshot.json"
    if sp.is_file():
        r2_qmap = json.loads(sp.read_text(encoding="utf-8"))

    target_qids: list[str] = []
    if STATE_FILE.is_file():
        try:
            st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            target_qids = list(st.get("videos", {}).get(vid, {}).get("surgical_r3_target_qids") or [])
        except Exception:
            pass
    if not target_qids and r2_verdict:
        target_qids = list(r2_verdict.get("surgical_r3_target_qids") or [])
    if not target_qids and r2_verdict:
        for fq in r2_verdict.get("failed_questions") or []:
            qid = str(fq.get("question_id") or "").strip()
            if qid and not qid.startswith(("PACKAGE_", "PREFLIGHT_")) and qid not in target_qids:
                target_qids.append(qid)

    return {
        "r2_dir": r2_dir,
        "r2_verdict": r2_verdict,
        "r2_qmap": r2_qmap,
        "target_qids": target_qids,
        "r2_decisions_path": r2_dir / "audit_run" / "work" / "decisions.jsonl",
        "r2_reviewed_path": r2_dir / "preflight" / "reviewed.json",
        "r2_lang_review_path": r2_dir / "audit_run" / "work" / "language-review.json",
    }


def load_profile(explicit: str | None) -> tuple[str, dict[str, str]]:
    return resolve_profile(explicit)


def fix_group_perms(path: Path) -> None:
    """No-op for local single-user execution (kept for call-site compatibility)."""
    _ = path


def _latest_activity_stamp(round_dir: Path, codex_log: Path) -> tuple[int, float]:
    log_size = codex_log.stat().st_size if codex_log.is_file() else 0
    latest_mtime = codex_log.stat().st_mtime if codex_log.is_file() else 0.0
    try:
        for root, _, files in os.walk(round_dir):
            for fname in files:
                fpath = Path(root) / fname
                try:
                    st = fpath.stat()
                except OSError:
                    continue
                if st.st_mtime > latest_mtime:
                    latest_mtime = st.st_mtime
    except OSError:
        pass
    return log_size, latest_mtime


def _terminate_process_group(proc: subprocess.Popen, grace_sec: float = 10.0) -> None:
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = None

    if pgid is not None:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            pass
    else:
        try:
            proc.terminate()
        except OSError:
            pass

    deadline = time.monotonic() + grace_sec
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.2)

    if pgid is not None:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass
    else:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def run_codex_with_timeout(
    codex_cmd: list[str],
    prompt_file: Path,
    codex_log: Path,
    round_dir: Path,
    env: dict[str, str],
    total_timeout_sec: int,
    idle_timeout_sec: int,
    poll_interval_sec: float = DEFAULT_TIMEOUT_POLL_SEC,
) -> dict:
    """Run codex exec in its own process group with both total and idle/stall timeout enforcement."""
    start_ts = time.monotonic()
    last_activity_ts = start_ts
    last_stamp = _latest_activity_stamp(round_dir, codex_log)
    timeout_kind: str | None = None

    with prompt_file.open("rb") as stdin_f, codex_log.open("wb") as log_f:
        proc = subprocess.Popen(
            codex_cmd,
            stdin=stdin_f,
            stdout=log_f,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
        while True:
            rc = proc.poll()
            now = time.monotonic()
            elapsed = now - start_ts

            stamp = _latest_activity_stamp(round_dir, codex_log)
            if stamp != last_stamp:
                last_stamp = stamp
                last_activity_ts = now
            idle = now - last_activity_ts

            if rc is not None:
                return {
                    "returncode": rc,
                    "timed_out": False,
                    "timeout_kind": None,
                    "elapsed_sec": round(elapsed, 2),
                    "idle_sec": round(idle, 2),
                    "total_timeout_sec": total_timeout_sec,
                    "idle_timeout_sec": idle_timeout_sec,
                }

            if total_timeout_sec > 0 and elapsed >= total_timeout_sec:
                timeout_kind = "total_timeout"
            elif idle_timeout_sec > 0 and idle >= idle_timeout_sec:
                timeout_kind = "idle_timeout"

            if timeout_kind is not None:
                _terminate_process_group(proc)
                final_rc = proc.returncode if proc.returncode is not None else -15
                marker = (
                    f"\n[ASTRA-TIMEOUT] kind={timeout_kind} elapsed={elapsed:.1f}s idle={idle:.1f}s "
                    f"limit_total={total_timeout_sec}s limit_idle={idle_timeout_sec}s rc={final_rc}\n"
                )
                log_f.write(marker.encode("utf-8", errors="replace"))
                log_f.flush()
                return {
                    "returncode": final_rc,
                    "timed_out": True,
                    "timeout_kind": timeout_kind,
                    "elapsed_sec": round(elapsed, 2),
                    "idle_sec": round(idle, 2),
                    "total_timeout_sec": total_timeout_sec,
                    "idle_timeout_sec": idle_timeout_sec,
                }

            sleep_for = poll_interval_sec
            if total_timeout_sec > 0:
                sleep_for = min(sleep_for, max(0.05, total_timeout_sec - elapsed))
            if idle_timeout_sec > 0:
                sleep_for = min(sleep_for, max(0.05, idle_timeout_sec - idle))
            time.sleep(sleep_for)

MODEL_SLUG = "gpt-6.2-astra"
REASONING_EFFORT = "medium"
HARD_RATIO_THRESHOLD = 0.70


def now_iso() -> str:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def update_state(vid: str, patch: dict, append_history: dict | None = None) -> None:
    ASTRA_ROOT.mkdir(parents=True, exist_ok=True)
    with STATE_LOCK.open("w") as lock_f:
        fcntl.flock(lock_f, fcntl.LOCK_EX)
        try:
            if STATE_FILE.exists():
                state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            else:
                state = {"updated_at": now_iso(), "videos": {}}
            videos = state.setdefault("videos", {})
            entry = videos.setdefault(vid, {
                "video_id": vid,
                "round": 0,
                "status": "QUEUED",
                "history": [],
            })
            entry.update(patch)
            if append_history is not None:
                entry.setdefault("history", []).append(append_history)
            state["updated_at"] = now_iso()
            tmp = STATE_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, STATE_FILE)
        finally:
            fcntl.flock(lock_f, fcntl.LOCK_UN)


def resolve_zip(vid: str, explicit_zip: str | None) -> tuple[Path, Path | None]:
    if explicit_zip:
        zp = Path(explicit_zip).resolve()
        if not zp.is_file():
            raise FileNotFoundError(f"Explicit zip not found: {zp}")
        revs = sorted(RESULTS_FOR_REVIEW.glob(f"reviewer_*_{vid}.zip"))
        return zp, (revs[0] if revs else None)
    case_zip = RESULTS_FOR_REVIEW / vid / "case" / f"{vid}_VideoQA.zip"
    if not case_zip.is_file():
        cands = sorted((RESULTS_FOR_REVIEW / vid / "case").glob("*_VideoQA.zip")) if (RESULTS_FOR_REVIEW / vid / "case").is_dir() else []
        if not cands:
            raise FileNotFoundError(f"Case zip not found for vid={vid} under {RESULTS_FOR_REVIEW / vid / 'case'}")
        case_zip = cands[0]
    revs = sorted(RESULTS_FOR_REVIEW.glob(f"reviewer_*_{vid}.zip"))
    return case_zip, (revs[0] if revs else None)


def probe_video_from_zip(zip_path: Path) -> dict:
    info = {
        "codec_name": None,
        "codec_h264_pass": False,
        "is_av1": False,
        "width": None,
        "height": None,
        "short_side": None,
        "duration_sec": None,
        "duration_pass": False,
        "subtitle_streams": [],
        "error": None,
    }
    try:
        with tempfile.TemporaryDirectory(prefix="astra_probe_") as td, zipfile.ZipFile(zip_path) as zf:
            names = [n for n in zf.namelist() if not n.startswith("__MACOSX/") and Path(n).name == "video.mp4"]
            if len(names) != 1:
                info["error"] = f"Expected 1 video.mp4 in zip, found {len(names)}: {names}"
                return info
            out_mp4 = Path(td) / "video.mp4"
            with zf.open(names[0]) as src, out_mp4.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            cmd = [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration:stream=index,codec_type,codec_name,width,height:stream_tags=language,title",
                "-of", "json", str(out_mp4),
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if res.returncode != 0:
                info["error"] = f"ffprobe failed (rc={res.returncode}): {res.stderr.strip()}"
                return info
            data = json.loads(res.stdout)
            dur = float(data.get("format", {}).get("duration", 0) or 0)
            info["duration_sec"] = round(dur, 3)
            info["duration_pass"] = (300.0 <= dur <= 900.0)
            streams = data.get("streams", [])
            v_streams = [s for s in streams if s.get("codec_type") == "video"]
            s_streams = [s for s in streams if s.get("codec_type") == "subtitle"]
            info["subtitle_streams"] = [
                {
                    "index": s.get("index"),
                    "codec_name": s.get("codec_name"),
                    "tags": s.get("tags", {}),
                }
                for s in s_streams
            ]
            if not v_streams:
                info["error"] = "No video stream found"
                return info
            vs = v_streams[0]
            codec = (vs.get("codec_name") or "").lower()
            w = vs.get("width")
            h = vs.get("height")
            info["codec_name"] = codec
            info["is_av1"] = (codec == "av1")
            info["codec_h264_pass"] = (codec == "h264")
            info["width"] = w
            info["height"] = h
            if isinstance(w, int) and isinstance(h, int):
                info["short_side"] = min(w, h)
    except Exception as exc:
        info["error"] = str(exc)
    return info


def run_cmd(cmd: list[str], cwd: Path | None = None, timeout: int = 300) -> dict:
    p = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=timeout)
    return {
        "cmd": cmd,
        "returncode": p.returncode,
        "stdout": p.stdout,
        "stderr": p.stderr,
    }


def parse_last_json(text: str) -> dict | None:
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        pass
    # Fallback: locate last JSON object
    idx = text.rfind("{")
    while idx != -1:
        try:
            return json.loads(text[idx:])
        except Exception:
            idx = text.rfind("{", 0, idx)
    return None


def update_symlinks(vid_dir: Path, round_dir: Path) -> None:
    rel = round_dir.name
    for name in ("audit_run", "preflight", "logs", "astra_verdict.json", "astra_report.md", "static_checks.json"):
        link = vid_dir / name
        target = Path(rel) / name
        if link.is_symlink() or link.exists():
            if link.is_dir() and not link.is_symlink():
                shutil.rmtree(link)
            else:
                link.unlink()
        link.symlink_to(target)


def build_prompt(
    vid: str,
    round_num: int,
    zip_path: Path,
    round_dir: Path,
    static_checks: dict,
) -> str:
    audit_work = round_dir / "audit_run" / "work"
    audit_reports = round_dir / "audit_run" / "reports"
    preflight_dir = round_dir / "preflight"
    verdict_path = round_dir / "astra_verdict.json"
    report_path = round_dir / "astra_report.md"

    return f"""你是 VQA 题包独立质检与难度把关闸门专家（GPT-6.2-Astra medium）。
你正在对视频题包 `{vid}` 执行 **第 {round_num} 轮（round={round_num}）双 Skill 强制质检 + 真实高难时序推理把关**。

## 严格红线（违反即严重事故）
1. **绝对禁止**调用任何外部 Gemini / Judge / 第三方付费 API；全程只使用本机文件、Python/ffmpeg/skill 脚本与你自身视觉/推理能力。
2. **绝对禁止**修改、删除或复制 `{PROJECT_ROOT / "authoring"}` 或 `{PROJECT_ROOT / "completed_questions"}` 下的任何文件；你只能向 `{round_dir}` 写入产物！
3. **遵守读图预算**：全流程读取图片总数严格控制在 **40 张以内**（优先使用 `visual_frames.py --sheet` 四格拼图和 `media.py frame --crop`，禁止重复读相同画面）。
4. **严格公正把关、绝不放水**：近期出题反馈难度偏低，你的核心职责是拦下一切格式/字幕/静音可答/答案错误/两帧或文本捷径/浅层偏易题目，给出逐题可执行提难与返修指令！

## 本轮输入与已完成静态预检
- 待检内层题包 ZIP（只读）：`{zip_path}`
- 静态预检摘要文件：`{round_dir / "static_checks.json"}`
  - 视频编码：`{static_checks["media_probe"].get("codec_name")}`（要求 `h264`，严禁 `av1`；`codec_h264_pass={static_checks["media_probe"].get("codec_h264_pass")}`）
  - 视频时长：`{static_checks["media_probe"].get("duration_sec")}s`（要求 `300-900s`；`duration_pass={static_checks["media_probe"].get("duration_pass")}`）
  - 内嵌字幕轨：`{json.dumps(static_checks["media_probe"].get("subtitle_streams", []), ensure_ascii=False)}`
  - `tapflow.py prepare` 结果：`rc={static_checks["tapflow_prepare"]["returncode"]}`，解析输出：`{json.dumps(static_checks["tapflow_prepare"].get("parsed"), ensure_ascii=False)}`
  - `preflight.py` 初轮静态检查结果：`rc={static_checks["preflight_init"]["returncode"]}`，初始 notes 数量：`{len((static_checks["preflight_init"].get("result") or {}).get("notes", []))}`
- Audit 运行目录：`WORK="{audit_work}"`，`OUT="{audit_reports}"`
- Preflight 运行目录：`PREFLIGHT="{preflight_dir}"`
- Skill 1 规范文档：`{AUDIT_SKILL_DIR / "SKILL.md"}`（规则 `videoqa-supplier-6.3-captions-silent-qa`，版本 1.6.12）
- Skill 2 规范文档：`{PREFLIGHT_SKILL_MD}`（版本 1.0.0）

## 请严格按以下 4 步顺序执行（先盲答后开金标！）

### 第 1 步：Skill 1 格式与英文字幕核验（`videoqa-answer-audit 1.6.12`）
1. 阅读 `{AUDIT_SKILL_DIR / "SKILL.md"}` 与 `{AUDIT_SKILL_DIR / "references/visual-language.md"}`（如需确认字段格式）。
2. `tapflow.py prepare` 已完成并写入 `{audit_work}`。若其返回 `next=review_language`：
   - 运行 `python3 -B {AUDIT_SKILL_DIR}/scripts/tapflow.py language-input --work "{audit_work}" --out "{audit_work}/language-input.json"`
   - 核验英文字幕：若有内嵌字幕轨，优先用 `caption_tracks.py --work "{audit_work}" --track <idx>` 查真实字幕内容；同时/或用 `visual_frames.py <video> --times <times> --sheet --out-dir "{audit_work}/language-frames"` 拼图核验画面烧录英文字幕（注意英文标题/招牌/水印不算字幕！）。
   - 写入 `{audit_work}/language-review.json` 并运行：
     `python3 -B {AUDIT_SKILL_DIR}/scripts/tapflow.py language --work "{audit_work}" --reports "{audit_reports}"`
   - 注意：即便英文字幕或格式不通过，也**必须继续完成第 2–4 步**（检查静音可答、答案正确性、反捷径与难度评估），以便一次性把全部返修与提难清单交给作者，不浪费返修轮次！

### 第 2 步：严格截止时点盲答 + 静音可答红线 + 反捷径与难度初评（**此时严禁打开参考答案 `--reference`！**）
1. 读取 `{preflight_dir}/review-template.json`（仅含题干、截止时点 `query_time_sec` 和对话前文结构，不含参考答案）。
2. 若第 1 步通过，同时运行 `python3 -B {AUDIT_SKILL_DIR}/scripts/audit.py pending --work "{audit_work}"` 获取全部待审 key。
3. **逐题/逐实例盲答与审查**（对同题多时点实例严格传 `--cutoff <query_time_sec>`，严禁偷看截止时刻之后的画面/字幕；对话题只使用同组先前已核实轮次）：
   - **静音可答红线（极严）**：假设全程静音（无音轨），仅凭原片画面 + 画面可见/内嵌英文字幕，能否完整回答该题的**每一个必答点**？任何依赖听原声（音高、语调、节奏、未上字幕的口播、仅靠声音辨认说话人、声音出现时刻等）的题，必须判 `silent_qa_pass = false`（在 audit 中记 `invalid_question`）。
   - **独立盲答**：仅凭画面/字幕（严格在截止时点前）给出你的 `independent_answer` 并记录原片观察时间戳 `evidence`。
   - **反捷径审查**：
     - `two_frame_shortcut`（两帧捷径）：挑出最有利的 1–2 张静态截图，是否就足以答对？若 1–2 帧足够而无需跨时点动态追踪/状态演变/多事件因果综合，记 `true`（不通过）。
     - `text_or_knowledge_shortcut`（文本/常识捷径）：不看视频仅靠题干措辞、世界常识或排除法能否猜出/推出答案？题干是否剧透答案或未来轮/未来时点信息？若是，记 `true`（不通过）。
     - `ambiguity_or_duplicate`（歧义/凑数重复）：是否存在多种合理解读导致不同答案、计数/指代/比较口径不清、或与他题考点高度重复凑数？若是，记 `true`（不通过）。
   - **真实高难时序推理门槛（`difficulty_tier`）**（必须严格校准、绝不给水题打 `hard`！）：
     - `"hard"`：必须需要跨多段时序追踪、细粒度视觉状态变化对比、因果/反事实/意图推理（且排除合理替代解释）、多时点状态严格更新、或长程细节精准计数/对应；强多模态模型（如 Gemini 2.5/3 Pro）**很容易漏细节或答错**（`likely_easy_for_gemini: false`）。
     - `"medium"`：需要看一定片段或结合 2–3 个较明显信息点，但逻辑较直白，强模型有较大概率一次答对（`likely_easy_for_gemini: true`）。
     - `"easy"`：单场景/主旨概括、显眼文字或单句字幕直读、1–2 帧可见、常识可猜、或浅层跟进问答，强模型几乎必对（`likely_easy_for_gemini: true`）。

### 第 3 步：打开金标核对正确性与证据区间，并完成双 Skill 落盘校验
1. 现在可以运行 `python3 -B {AUDIT_SKILL_DIR}/scripts/audit.py item --work "{audit_work}" --key "<KEY>" --reference`（或在 `tapflow` 前置失败时直接读取题包内 `questions.json` 的参考答案与证据）核对每个实例：
   - 对比你的盲答与参考答案，核查事实准确性、完整性、同义判分一致性；
   - 逐段核验供应商填写的 `evidence` 时间区间合起来是否真正支撑全部必答点（若答案对但区间选错/缺关键区间，在 audit 中记 `invalid_evidence`）。
2. **完成 Skill 1 落盘**（只要 `tapflow.py language` 返回了 `next=review_questions`）：
   - 写入 `{audit_work}/decisions.jsonl`（严格遵循 `SKILL.md` 的 JSONL 格式与 `status` 枚举：`correct` / `invalid_question` / `invalid_evidence` / `incorrect` / `incomplete` / `missing` / `ambiguous` / `unverified`）。
   - 运行 `python3 -B {AUDIT_SKILL_DIR}/scripts/tapflow.py finalize --work "{audit_work}" --reports "{audit_reports}"`，确保无漏审/格式报错并生成 `{audit_reports}/qc-result.json` 与 `qc-report.md`。
3. **完成 Skill 2 落盘**：
   - 基于 `{preflight_dir}/review-template.json` 生成 `{preflight_dir}/reviewed.json`（保留原样 `binding`、全部实例 `key` 与顺序；逐实例填写 `status` 为 `"可测"` / `"需修改"` / `"待核"`，`independent_answer`，`evidence` 数组（含 `start_sec`、`end_sec`、`observation`），`finding`，`action`）。
   - 注意：任何存在静音不可答、答案错误、证据不足、歧义、两帧/文本捷径、题干泄题的实例，在 `reviewed.json` 中必须标 `"需修改"` 并写明具体改法！
   - 运行：
     `python3 -B {PREFLIGHT_SCRIPT} "{zip_path}" --reviews "{preflight_dir}/reviewed.json" --out "{preflight_dir}"`
   - 确认生成了 `{preflight_dir}/preflight-result.json` 和 `preflight-report.md`。

### 第 4 步：输出统一机器可读裁决 JSON 与中文质检报告
1. 严格按以下 JSON 结构写出 `{verdict_path}`（纯合法 JSON，无注释）：
```json
{{
  "video_id": "{vid}",
  "round": {round_num},
  "zip_path": "{zip_path}",
  "zip_sha256": "{static_checks['zip_sha256']}",
  "model": "{MODEL_SLUG}",
  "reasoning_effort": "{REASONING_EFFORT}",
  "verdict": "PASS 或 REJECT_TO_AUTHOR",
  "audit_63_pass": true或false,
  "preflight_pass": true或false,
  "difficulty_pass": true或false,
  "codec_h264_pass": {str(static_checks["media_probe"].get("codec_h264_pass", False)).lower()},
  "english_captions_pass": true或false,
  "silent_qa_pass": true或false,
  "summary": "一句简明中文结论，包含核心问题统计与难度评价",
  "difficulty_summary": {{
    "total_questions": 10,
    "hard_count": 0,
    "medium_count": 0,
    "easy_count": 0,
    "shortcut_count": 0,
    "hard_ratio": 0.0,
    "estimated_gemini_accuracy_pct": 0,
    "overall_difficulty_comment": "对整包时序推理深度与抗 Gemini 强模型能力的客观评估"
  }},
  "question_assessments": [
    {{
      "question_id": "原题 question_id",
      "instance_ids": ["若是普通题/对话题写[]或[question_id]，多时点题写全部 instance_id"],
      "question_type": "normal | multi_timestamp | dialogue",
      "audit_status": "correct | invalid_question | invalid_evidence | incorrect | incomplete | missing | ambiguous | unverified",
      "preflight_status": "可测 | 需修改 | 待核",
      "silent_qa_pass": true,
      "two_frame_shortcut": false,
      "text_or_knowledge_shortcut": false,
      "ambiguity_or_duplicate": false,
      "difficulty_tier": "hard | medium | easy",
      "likely_easy_for_gemini": false,
      "pass": true,
      "issue_summary": "若通过写无；若不通过写清具体硬伤（引用具体秒数与画面/字幕事实）",
      "revision_instruction": "若不通过，给出可直接执行的逐题提难/改题/换证据区间指令（含具体视频时间戳线索）；若通过写空字符串"
    }}
  ],
  "failed_questions": [
    {{
      "question_id": "...",
      "instance_id": "若为多时点填具体 instance_id，否则 null",
      "fail_categories": ["codec_format | english_captions | silent_qa | answer_accuracy | evidence_span | preflight_static | two_frame_shortcut | text_shortcut | ambiguity_duplicate | low_difficulty"],
      "reason": "具体失败原因（含时间戳证据）",
      "revision_instruction": "给作者会话的具体返修与提难方案（具体到怎么改问跨时点状态演变/因果/细节对比，确保静音可答且抗两帧捷径）"
    }}
  ],
  "revision_instructions": [
    "按优先级排列的逐条可执行返修/提难指令（可直接发给出题会话执行）"
  ]
}}
```
   - **硬性闸门判定标准（你的 JSON 必须严格遵守，后置脚本也会二次强校验）**：
     - `audit_63_pass = true` 仅当：H.264 编码通过、时长 300–900s、题数 ≥ 10、英文字幕核验通过、且 `tapflow.py finalize` 输出 `outcome=passed` & `autoQcResult=aproved`（全题静音可答且答案/证据正确）。
     - `preflight_pass = true` 仅当：`preflight.py` 复核输出 `status == "题目可进入测试"`（`需修改=0`、`待核=0`，无 `instance_id` 冲突或静态错误）。
     - `difficulty_pass = true` 仅当：全部题中 **0 题存在捷径/泄题/歧义/凑数重复**，**0 题为 `easy`**，且 **`hard` 占比 ≥ 70%**（例如 10 题中至少 7 题为真正高难时序推理题）。
     - `verdict = "PASS"` **仅当** `audit_63_pass == true` 且 `preflight_pass == true` 且 `difficulty_pass == true` 且 `failed_questions == []`；其余一律 `verdict = "REJECT_TO_AUTHOR"`！
2. 写出清晰简洁的中文报告 `{report_path}`，包含：
   - 顶栏裁决（`PASS` / `REJECT_TO_AUTHOR`）、三项闸门状态、编码/时长/字幕核验结果、难度分布统计；
   - 逐题评估总表（题号、题型、Audit 结论、Preflight 结论、静音可答、捷径检查、难度档位、是否通过）；
   - 若为 `REJECT_TO_AUTHOR`，给出可直接交给出题会话执行的**逐题返修与提难指令**（精确到原片秒数、可观测视觉变化与具体改题方向）。

请现在开始执行，完成后确认 `{verdict_path}` 和 `{report_path}` 均已写入且 JSON 可被 `python3 -m json.tool` 正常解析。
"""


def build_r3_surgical_prompt(
    vid: str,
    zip_path: Path,
    round_dir: Path,
    static_checks: dict,
    r2_baseline: dict,
) -> str:
    audit_work = round_dir / "audit_run" / "work"
    audit_reports = round_dir / "audit_run" / "reports"
    preflight_dir = round_dir / "preflight"
    verdict_path = round_dir / "astra_verdict.json"
    report_path = round_dir / "astra_report.md"
    target_qids = r2_baseline.get("target_qids") or []
    r2_verdict = r2_baseline.get("r2_verdict") or {}
    r2_failed = [
        fq for fq in (r2_verdict.get("failed_questions") or [])
        if str(fq.get("question_id") or "") in target_qids
    ]
    r2_frozen_qa = [
        qa for qa in (r2_verdict.get("question_assessments") or [])
        if str(qa.get("question_id") or "") not in target_qids
    ]

    return f"""你是 VQA 题包独立质检与难度把关闸门专家（GPT-6.2-Astra medium）。
你正在执行 **方案 C+ R3 单题外科聚焦复核（round=3）**，对象为视频题包 `{vid}`。

## 方案 C+ R3 聚焦复核核心纪律（务必严格遵守！）
1. **只复核本轮修改的 {len(target_qids)} 道目标题：{json.dumps(target_qids, ensure_ascii=False)}**！
2. Phase A 已通过零 Token 字节级比对确认：**其余 {len(r2_frozen_qa)} 道未改动冻结题与 R2 逐字节一致**。你**绝对禁止**对这 {len(r2_frozen_qa)} 道冻结题重新抽帧或推翻其 R2 已通过结论，必须直接继承其 R2 的 PASS 判据与难度档位（消除未动题漂移并大幅节省读图与额度）。
3. 对目标题 `{json.dumps(target_qids, ensure_ascii=False)}`，依然执行 **最严格的零容忍先盲答后开金标审查**（截止时点隔离、静音可答红线、金标精确度、证据区间覆盖、两帧/文本捷径、口径歧义、真实高难时序校准），绝不放水！
4. **红线不变**：绝对禁止调用任何外部 Gemini / Judge / 付费 API；绝对禁止修改/删除/复制 `{PROJECT_ROOT / "authoring"}` 或 `{PROJECT_ROOT / "completed_questions"}`；全流程读图预算控制在 **15 张以内**（仅针对目标题抽帧）。

## R2 遗留待复核目标题清单
- 目标题号：`{json.dumps(target_qids, ensure_ascii=False)}`
- R2 退修原由摘要：
```json
{json.dumps(r2_failed, ensure_ascii=False, indent=2)}
```
- R2 已通过的冻结题参考文件（可直接复用其已通过条目）：
  - R2 裁决 JSON：`{r2_baseline["r2_dir"] / "astra_verdict.json"}`
  - R2 语言核验 JSON：`{r2_baseline["r2_lang_review_path"]}`
  - R2 Audit 决策 JSONL：`{r2_baseline["r2_decisions_path"]}`
  - R2 Preflight 复核 JSON：`{r2_baseline["r2_reviewed_path"]}`

## 输入路径
- 本轮 R3 内层 ZIP（只读）：`{zip_path}`（SHA256 `{static_checks['zip_sha256']}`）
- Audit 目录：`WORK="{audit_work}"`，`OUT="{audit_reports}"`
- Preflight 目录：`PREFLIGHT="{preflight_dir}"`
- Skill 1：`{AUDIT_SKILL_DIR / "SKILL.md"}`（`videoqa-answer-audit 1.6.12`）
- Skill 2：`{PREFLIGHT_SKILL_MD}`（`videoqa-gemini-preflight 1.0.0`）

## 执行步骤（高效聚焦，先盲答后开金标）

### 第 1 步：复用/确认英文字幕核验（Skill 1 language）
- 原片与 R2 完全一致（H.264，`{static_checks["media_probe"].get("duration_sec")}s`）。运行 `tapflow.py language-input` 后，可直接参照 `{r2_baseline["r2_lang_review_path"]}` 写出 `{audit_work}/language-review.json` 并执行 `tapflow.py language --work "{audit_work}" --reports "{audit_reports}"`，确保 `next=review_questions`。

### 第 2 步：仅对目标题 `{json.dumps(target_qids, ensure_ascii=False)}` 执行先盲答后开金标严审
1. 读取 `{preflight_dir}/review-template.json` 中目标题的题干、截止时点 `query_time_sec` 与对话前文（**严禁提前读取目标题参考答案**）。
2. 对目标题涉及的每个实例，严格按 `--cutoff <query_time_sec>` 抽帧核验（优先四格拼图 / 局部裁剪），完成静音可答核验、独立盲答、反捷径（两帧/文本/常识/歧义/重复）与真实难度评估（`hard`/`medium`/`easy`）。
3. 再运行 `audit.py item --work "{audit_work}" --key "<KEY>" --reference` 打开目标题参考答案与证据区间，逐项核查 R2 指出的瑕疵是否已 **100% 彻底修清且未引入新错误/新歧义/新捷径**。

### 第 3 步：合并冻结题 R2 记录并完成双 Skill 脚本落盘校验
1. 写出 `{audit_work}/decisions.jsonl`：
   - 冻结题实例：直接从 `{r2_baseline["r2_decisions_path"]}` 继承对应 key 的 `correct` 决策（核对 key 与 `audit.py pending` 一致）；
   - 目标题实例：写入你本轮真实审查结论；
   - 运行 `python3 -B {AUDIT_SKILL_DIR}/scripts/tapflow.py finalize --work "{audit_work}" --reports "{audit_reports}"`。
2. 写出 `{preflight_dir}/reviewed.json`：
   - 保留 `{preflight_dir}/review-template.json` 的原样 `binding` 与全部实例顺序；
   - 冻结题实例：直接从 `{r2_baseline["r2_reviewed_path"]}` 复制对应 key 的 `可测` 复核内容；
   - 目标题实例：写入你本轮真实盲答、证据、`status`（`可测` 或 `需修改`）、`finding`、`action`；
   - 运行 `python3 -B {PREFLIGHT_SCRIPT} "{zip_path}" --reviews "{preflight_dir}/reviewed.json" --out "{preflight_dir}"`。

### 第 4 步：输出统一裁决 `{verdict_path}` 与精炼中文报告 `{report_path}`
1. `{verdict_path}` 遵循与 R2 相同的 JSON Schema：
   - `round`: `3`
   - `surgical_r3_target_qids`: `{json.dumps(target_qids, ensure_ascii=False)}`
   - `question_assessments`: 必须包含全部 10 道题——其中 {len(r2_frozen_qa)} 道冻结题原样继承 R2 的 `question_assessments` 条目，目标题 `{json.dumps(target_qids, ensure_ascii=False)}` 填入你本轮最新审查结果！
   - 只有目标题 100% 通过 Audit 6.3 + Preflight（`可测`）+ 无捷径/无歧义/无 easy + 整包合算 `hard_ratio >= 0.70` 时，才判 `verdict = "PASS"`；否则判 `verdict = "REJECT_TO_AUTHOR"`（脚本将终裁为 `DROPPED_AFTER_3_ROUNDS`）。
2. 写出简洁清晰的 `{report_path}`：给出 R3 终裁、目标题逐项前后对比核验依据、以及合并后的 10 题总表。

请现在开始执行，完成后确认 `{verdict_path}` 和 `{report_path}` 均已落盘且 JSON 合法。
"""


def enforce_hard_gate(
    vid: str,
    round_num: int,
    zip_path: Path,
    round_dir: Path,
    static_checks: dict,
    r2_baseline: dict | None = None,
) -> dict:
    verdict_path = round_dir / "astra_verdict.json"
    audit_result_path = round_dir / "audit_run" / "reports" / "qc-result.json"
    preflight_result_path = round_dir / "preflight" / "preflight-result.json"

    if not verdict_path.is_file():
        raise RuntimeError(f"Missing {verdict_path} after codex run")

    verdict_obj = json.loads(verdict_path.read_text(encoding="utf-8"))
    overrides = []

    # On Plan C+ R3 surgical re-audit, deterministically inherit R2 PASS assessments for all frozen non-target questions
    if round_num == 3 and r2_baseline and r2_baseline.get("r2_verdict"):
        target_set = set(r2_baseline.get("target_qids") or [])
        r2_qa_by_qid = {
            str(q.get("question_id")): q
            for q in (r2_baseline["r2_verdict"].get("question_assessments") or [])
            if q.get("question_id")
        }
        cur_qa_by_qid = {
            str(q.get("question_id")): q
            for q in (verdict_obj.get("question_assessments") or [])
            if q.get("question_id")
        }
        merged_qa = []
        ordered_qids = list(r2_qa_by_qid.keys())
        for qid in cur_qa_by_qid.keys():
            if qid not in r2_qa_by_qid:
                ordered_qids.append(qid)
        for qid in ordered_qids:
            if qid in target_set:
                if qid in cur_qa_by_qid:
                    merged_qa.append(cur_qa_by_qid[qid])
            else:
                # Strictly preserve R2 PASS assessment for untouched frozen question
                merged_qa.append(r2_qa_by_qid[qid])
        if merged_qa:
            verdict_obj["question_assessments"] = merged_qa
        verdict_obj["surgical_r3_target_qids"] = list(r2_baseline.get("target_qids") or [])

    # 1. Enforce deterministic Audit 6.3 + H.264 gate
    media_probe = static_checks.get("media_probe", {})
    codec_ok = bool(media_probe.get("codec_h264_pass"))
    dur_ok = bool(media_probe.get("duration_pass"))
    audit_63_pass = bool(verdict_obj.get("audit_63_pass"))

    audit_qc_outcome = None
    audit_qc_auto = None
    if audit_result_path.is_file():
        try:
            aq = json.loads(audit_result_path.read_text(encoding="utf-8"))
            audit_qc_outcome = aq.get("outcome")
            audit_qc_auto = aq.get("autoQcResult")
        except Exception as exc:
            overrides.append(f"qc-result.json parse error: {exc}")
            audit_63_pass = False
    else:
        overrides.append("qc-result.json missing")
        audit_63_pass = False

    if not codec_ok:
        overrides.append(f"codec_name={media_probe.get('codec_name')} is not h264")
        audit_63_pass = False
    if not dur_ok:
        overrides.append(f"duration={media_probe.get('duration_sec')} out of [300, 900]")
        audit_63_pass = False
    if audit_qc_outcome != "passed" or audit_qc_auto not in ("aproved", "approved"):
        overrides.append(f"tapflow qc-result not passed (outcome={audit_qc_outcome}, autoQcResult={audit_qc_auto})")
        audit_63_pass = False

    # 2. Enforce deterministic Preflight 1.0.0 gate
    preflight_pass = bool(verdict_obj.get("preflight_pass"))
    pf_status = None
    pf_counts = None
    if preflight_result_path.is_file():
        try:
            pf = json.loads(preflight_result_path.read_text(encoding="utf-8"))
            pf_status = pf.get("status")
            pf_counts = pf.get("counts", {})
            if pf_status != "题目可进入测试" or pf_counts.get("需修改", 0) > 0 or pf_counts.get("待核", 0) > 0:
                overrides.append(f"preflight-result not ready (status={pf_status}, counts={pf_counts})")
                preflight_pass = False
        except Exception as exc:
            overrides.append(f"preflight-result.json parse error: {exc}")
            preflight_pass = False
    else:
        overrides.append("preflight-result.json missing")
        preflight_pass = False

    # 3. Enforce deterministic Difficulty gate from per-question assessments
    difficulty_pass = bool(verdict_obj.get("difficulty_pass"))
    qa_list = verdict_obj.get("question_assessments") or []
    total_q = len(qa_list)
    hard_q = 0
    raw_hard_q = 0
    medium_q = 0
    true_easy_q = 0
    shortcut_q = 0
    silent_fail_q = 0
    for qa in qa_list:
        tier = str(qa.get("difficulty_tier", "")).lower()
        has_shortcut = bool(qa.get("two_frame_shortcut")) or bool(qa.get("text_or_knowledge_shortcut")) or bool(qa.get("ambiguity_or_duplicate"))
        if has_shortcut:
            shortcut_q += 1
        if qa.get("silent_qa_pass") is False:
            silent_fail_q += 1
        if tier == "hard":
            raw_hard_q += 1
            if not has_shortcut:
                hard_q += 1
        elif tier == "medium":
            medium_q += 1
        else:
            true_easy_q += 1

    hard_ratio = round(hard_q / total_q, 4) if total_q > 0 else 0.0
    raw_hard_ratio = round(raw_hard_q / total_q, 4) if total_q > 0 else 0.0
    if total_q < 10:
        overrides.append(f"question_assessments count={total_q} < 10")
        difficulty_pass = False
    if silent_fail_q > 0:
        overrides.append(f"silent_qa_pass=false on {silent_fail_q} question(s)")
        audit_63_pass = False
    if shortcut_q > 0:
        overrides.append(f"shortcut/ambiguity detected on {shortcut_q} question(s)")
        difficulty_pass = False
    if true_easy_q > 0:
        overrides.append(f"easy_count={true_easy_q} > 0")
        difficulty_pass = False
    if hard_ratio < HARD_RATIO_THRESHOLD:
        overrides.append(f"hard_ratio={hard_ratio:.2f} < {HARD_RATIO_THRESHOLD:.2f} ({hard_q}/{total_q})")
        difficulty_pass = False

    failed_questions = verdict_obj.get("failed_questions") or []
    if (not audit_63_pass or not preflight_pass or not difficulty_pass) and not failed_questions:
        # Ensure failed_questions is non-empty when gate fails
        failed_questions.append({
            "question_id": "PACKAGE_LEVEL",
            "instance_id": None,
            "fail_categories": ["gate_enforcement"],
            "reason": "; ".join(overrides) or "One or more gate checks failed",
            "revision_instruction": "请查看 astra_report.md 与 qc-report.md / preflight-report.md 按项返修。",
        })

    final_pass = bool(audit_63_pass and preflight_pass and difficulty_pass and len(failed_questions) == 0)
    final_verdict = "PASS" if final_pass else "REJECT_TO_AUTHOR"
    surgical_target_qids: list[str] | None = None
    if final_pass:
        gate_status = "ASTRA_QC_PASS"
    elif round_num == 0:
        gate_status = "NEEDS_HARDENING_R1"
    elif round_num == 1:
        gate_status = "NEEDS_HARDENING_R2"
    elif round_num == 2:
        # Plan C+ Surgical R3 eligibility:
        # High-difficulty package (raw_hard_ratio >= 0.60, true_easy == 0) with only 1-2 fixable parent questions
        failed_parent_qids: list[str] = []
        for fq in failed_questions:
            qid = str(fq.get("question_id") or "").strip()
            if qid and not qid.startswith(("PACKAGE_", "PREFLIGHT_")) and qid not in failed_parent_qids:
                failed_parent_qids.append(qid)
        for qa in qa_list:
            qid = str(qa.get("question_id") or "").strip()
            q_shortcut = bool(qa.get("two_frame_shortcut")) or bool(qa.get("text_or_knowledge_shortcut")) or bool(qa.get("ambiguity_or_duplicate"))
            q_bad = (
                qa.get("pass") is False
                or qa.get("audit_status") != "correct"
                or qa.get("preflight_status") != "可测"
                or qa.get("silent_qa_pass") is False
                or q_shortcut
                or str(qa.get("difficulty_tier", "")).lower() == "easy"
            )
            if q_bad and qid and qid not in failed_parent_qids:
                failed_parent_qids.append(qid)
        eligible_r3 = (
            codec_ok
            and dur_ok
            and bool(verdict_obj.get("english_captions_pass", True))
            and total_q >= 10
            and true_easy_q == 0
            and raw_hard_ratio >= 0.60
            and 1 <= len(failed_parent_qids) <= 2
        )
        if eligible_r3:
            gate_status = "NEEDS_SURGICAL_R3"
            surgical_target_qids = failed_parent_qids
            verdict_obj["surgical_r3_target_qids"] = surgical_target_qids
        else:
            gate_status = "DROPPED_AFTER_2_ROUNDS"
    else:
        gate_status = "DROPPED_AFTER_3_ROUNDS"

    verdict_obj["video_id"] = vid
    verdict_obj["round"] = round_num
    verdict_obj["zip_path"] = str(zip_path)
    verdict_obj["zip_sha256"] = static_checks["zip_sha256"]
    verdict_obj["model"] = MODEL_SLUG
    verdict_obj["reasoning_effort"] = REASONING_EFFORT
    verdict_obj["codec_h264_pass"] = codec_ok
    verdict_obj["audit_63_pass"] = audit_63_pass
    verdict_obj["preflight_pass"] = preflight_pass
    verdict_obj["difficulty_pass"] = difficulty_pass
    verdict_obj["verdict"] = final_verdict
    verdict_obj["gate_status"] = gate_status
    verdict_obj["failed_questions"] = failed_questions
    verdict_obj["enforced_metrics"] = {
        "total_questions": total_q,
        "hard_count": hard_q,
        "raw_hard_count": raw_hard_q,
        "raw_hard_ratio": raw_hard_ratio,
        "medium_count": medium_q,
        "easy_count": true_easy_q,
        "true_easy_count": true_easy_q,
        "shortcut_count": shortcut_q,
        "silent_fail_count": silent_fail_q,
        "hard_ratio": hard_ratio,
        "audit_qc_outcome": audit_qc_outcome,
        "audit_qc_autoQcResult": audit_qc_auto,
        "preflight_status": pf_status,
        "preflight_counts": pf_counts,
        "overrides": overrides,
    }
    verdict_obj["evaluated_at"] = now_iso()

    verdict_path.write_text(json.dumps(verdict_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return verdict_obj


def main() -> int:
    global AUDIT_SKILL_DIR, PREFLIGHT_SKILL_MD, CODEX_BIN
    parser = argparse.ArgumentParser(description="Run GPT-6.2-Astra (medium) Dual-Skill QC Gate on one VQA video package")
    parser.add_argument("--vid", required=True, help="Video ID (e.g. 086)")
    parser.add_argument("--round", type=int, default=0, help="Hardening round (0=initial, 1=R1 recheck, 2=R2 final)")
    parser.add_argument("--zip", dest="zip_path", default=None, help="Optional explicit inner *_VideoQA.zip path")
    parser.add_argument("--profile", default=None, help="Codex account profile (default: local)")
    parser.add_argument(
        "--codex-timeout",
        type=int,
        default=None,
        help="Total wall-clock timeout in seconds for codex exec (default: 1800, 0=disable)",
    )
    parser.add_argument(
        "--codex-idle-timeout",
        type=int,
        default=None,
        help="Idle/stall timeout in seconds with no log/file activity (default: 300, 0=disable)",
    )
    args = parser.parse_args()

    profile, pcfg = load_profile(args.profile)
    total_timeout_sec, idle_timeout_sec = resolve_timeouts(args.codex_timeout, args.codex_idle_timeout)
    AUDIT_SKILL_DIR = Path(pcfg["audit_skill_dir"])
    PREFLIGHT_SKILL_MD = Path(pcfg["preflight_skill_md"])
    CODEX_BIN = Path(pcfg["codex_bin"])
    os.umask(0o002)

    vid = str(args.vid).strip()
    round_num = int(args.round)
    started_at = now_iso()

    try:
        zip_path, reviewer_zip = resolve_zip(vid, args.zip_path)
    except Exception as exc:
        print(f"[ERROR] resolve_zip failed for {vid}: {exc}", file=sys.stderr)
        update_state(vid, {"status": "ERROR", "round": round_num, "error": str(exc), "finished_at": now_iso()})
        return 2

    zip_sha256 = sha256_file(zip_path)
    vid_dir = ASTRA_ROOT / vid
    round_dir = vid_dir / f"r{round_num}"
    audit_work = round_dir / "audit_run" / "work"
    audit_reports = round_dir / "audit_run" / "reports"
    preflight_dir = round_dir / "preflight"
    logs_dir = round_dir / "logs"

    # Clean previous incomplete attempt of same round if re-running
    # Note: tapflow.py prepare requires --work NOT to exist beforehand (it creates work/ itself).
    if audit_work.exists():
        shutil.rmtree(audit_work)
    audit_work.parent.mkdir(parents=True, exist_ok=True)
    for d in (audit_reports, preflight_dir, logs_dir):
        if d.exists():
            shutil.rmtree(d)
        d.mkdir(parents=True, exist_ok=True)

    update_symlinks(vid_dir, round_dir)
    update_state(vid, {
        "round": round_num,
        "status": "RUNNING",
        "codex_profile": profile,
        "zip_path": str(zip_path),
        "reviewer_zip": str(reviewer_zip) if reviewer_zip else None,
        "zip_sha256": zip_sha256,
        "tmux_session": f"astra-qc-{vid}",
        "round_dir": str(round_dir),
        "started_at": started_at,
        "finished_at": None,
        "timed_out": False,
        "timeout_kind": None,
        "error": None,
    })

    print(
        f"=== ASTRA QC START vid={vid} round={round_num} sha256={zip_sha256[:12]} "
        f"profile={profile} total_timeout={total_timeout_sec}s idle_timeout={idle_timeout_sec}s at {started_at} ===",
        flush=True,
    )

    # Phase A: Deterministic Pre-checks
    media_probe = probe_video_from_zip(zip_path)
    tapflow_res = run_cmd([
        PYTHON_BIN, "-B", str(AUDIT_SKILL_DIR / "scripts" / "tapflow.py"),
        "prepare", str(zip_path), "--work", str(audit_work), "--reports", str(audit_reports),
    ])
    tapflow_res["parsed"] = parse_last_json(tapflow_res["stdout"])

    preflight_res = run_cmd([
        PYTHON_BIN, "-B", str(PREFLIGHT_SCRIPT),
        str(zip_path), "--out", str(preflight_dir),
    ])
    pf_init_result = None
    pf_json_path = preflight_dir / "preflight-result.json"
    if pf_json_path.is_file():
        try:
            pf_init_result = json.loads(pf_json_path.read_text(encoding="utf-8"))
        except Exception:
            pf_init_result = None
    preflight_res["result"] = pf_init_result

    english_card_issues = check_english_questions_card(zip_path)
    qmap_current = {}
    try:
        qmap_current = extract_questions_map(zip_path)
        if qmap_current:
            (round_dir / "questions_snapshot.json").write_text(
                json.dumps(qmap_current, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
    except Exception:
        qmap_current = {}

    r2_baseline = load_r2_baseline(vid, vid_dir) if round_num == 3 else None
    r3_frozen_drift: list[str] = []
    if round_num == 3:
        target_qids = (r2_baseline or {}).get("target_qids") or []
        r2_qmap = (r2_baseline or {}).get("r2_qmap") or {}
        if not target_qids:
            err_msg = f"R3 surgical re-audit requested for vid={vid}, but surgical_r3_target_qids is empty"
            print(f"[ERROR] {err_msg}", file=sys.stderr, flush=True)
            update_state(vid, {"status": "ERROR", "error": err_msg, "finished_at": now_iso()})
            return 1
        if r2_qmap and qmap_current:
            for qid, old_q in r2_qmap.items():
                if qid not in target_qids:
                    if qmap_current.get(qid) != old_q:
                        r3_frozen_drift.append(f"Frozen R2 question {qid} was modified in R3 (must remain byte-identical)")
            if not any(qmap_current.get(q) != r2_qmap.get(q) for q in target_qids):
                r3_frozen_drift.append(f"None of target_qids {target_qids} changed compared to R2 snapshot")
        if r3_frozen_drift:
            err_msg = "R3 frozen-question guard failed (0 Codex tokens burned): " + "; ".join(r3_frozen_drift)
            print(f"[ERROR] {err_msg}", file=sys.stderr, flush=True)
            update_state(vid, {"status": "ERROR", "error": err_msg, "finished_at": now_iso(), "reported_to_coordinator": False})
            return 1

    static_checks = {
        "video_id": vid,
        "round": round_num,
        "zip_path": str(zip_path),
        "reviewer_zip": str(reviewer_zip) if reviewer_zip else None,
        "zip_sha256": zip_sha256,
        "checked_at": now_iso(),
        "media_probe": media_probe,
        "english_card_issues": english_card_issues,
        "r3_target_qids": (r2_baseline or {}).get("target_qids") if round_num == 3 else None,
        "r3_frozen_verified": (round_num == 3 and bool((r2_baseline or {}).get("r2_qmap")) and not r3_frozen_drift),
        "tapflow_prepare": {
            "returncode": tapflow_res["returncode"],
            "parsed": tapflow_res["parsed"],
            "stderr": tapflow_res["stderr"][-2000:],
        },
        "preflight_init": {
            "returncode": preflight_res["returncode"],
            "status": (pf_init_result or {}).get("status"),
            "counts": (pf_init_result or {}).get("counts"),
            "notes": (pf_init_result or {}).get("notes", []),
            "stderr": preflight_res["stderr"][-2000:],
        },
    }
    (round_dir / "static_checks.json").write_text(
        json.dumps(static_checks, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"[Phase A] codec={media_probe.get('codec_name')} dur={media_probe.get('duration_sec')}s eng_issues={len(english_card_issues)} tapflow_rc={tapflow_res['returncode']} preflight_rc={preflight_res['returncode']}", flush=True)

    # Zero-Token Free Pre-Check Hard Gate (never burn Codex Pro quota on mechanical/static errors!)
    mechanical_failures = []
    if not media_probe.get("codec_h264_pass"):
        mechanical_failures.append({
            "question_id": "PACKAGE_MEDIA",
            "instance_id": None,
            "fail_categories": ["codec_format"],
            "reason": f"视频编码为 {media_probe.get('codec_name')}（要求 h264，严禁 av1）；error={media_probe.get('error')}",
            "revision_instruction": "将 video.mp4 转码为 H.264（libx264）后重建内层与审阅包。",
        })
    if not media_probe.get("duration_pass"):
        mechanical_failures.append({
            "question_id": "PACKAGE_MEDIA",
            "instance_id": None,
            "fail_categories": ["codec_format"],
            "reason": f"视频时长 {media_probe.get('duration_sec')}s 超出 300-900s 规范范围。",
            "revision_instruction": "核对原片时长是否符合 300-900s 要求。",
        })
    for iss in english_card_issues:
        mechanical_failures.append({
            "question_id": iss.split(":")[0],
            "instance_id": None,
            "fail_categories": ["codec_format"],
            "reason": iss,
            "revision_instruction": "正式英文题卡 questions.json 严禁夹带中文字符，请修正为纯英文后重打包。",
        })
    tf_parsed = tapflow_res.get("parsed") or {}
    if tapflow_res["returncode"] != 0 and not tf_parsed:
        err_msg = f"tapflow.py prepare technical failure (rc={tapflow_res['returncode']}): {tapflow_res['stderr'][-400:]}"
        print(f"[ERROR] {err_msg}", file=sys.stderr, flush=True)
        update_state(vid, {"status": "ERROR", "error": err_msg, "finished_at": now_iso()})
        return 1
    if tf_parsed.get("next") != "review_language":
        mechanical_failures.append({
            "question_id": "PACKAGE_FORMAT",
            "instance_id": None,
            "fail_categories": ["codec_format"],
            "reason": f"tapflow.py prepare 静态格式/分类表校验未通过: outcome={tf_parsed.get('outcome')} autoQcResult={tf_parsed.get('autoQcResult')} summary={tf_parsed.get('summary')}",
            "revision_instruction": "对照 audit_run/reports/qc-report.md 修复格式、分类表、字段或证据时间越界问题。",
        })
    pf_notes = (pf_init_result or {}).get("notes") or []
    pf_hard_notes = [n for n in pf_notes if n.get("status") == "需修改"]
    if preflight_res["returncode"] != 0 or pf_hard_notes:
        for n in pf_hard_notes:
            mechanical_failures.append({
                "question_id": str(n.get("location") or "PREFLIGHT_STATIC"),
                "instance_id": None,
                "fail_categories": ["preflight_static"],
                "reason": f"preflight 静态检查需修改: {n.get('finding')}",
                "revision_instruction": str(n.get("action") or "修复 preflight 静态错误（如重复 instance_id 或依赖越界）。"),
            })
        if not pf_hard_notes:
            mechanical_failures.append({
                "question_id": "PREFLIGHT_STATIC",
                "instance_id": None,
                "fail_categories": ["preflight_static"],
                "reason": f"preflight.py 静态预检返回异常 rc={preflight_res['returncode']}",
                "revision_instruction": "检查题包结构与 questions.json 可读性。",
            })

    if mechanical_failures:
        gate_status = (
            "NEEDS_HARDENING_R1" if round_num == 0
            else ("NEEDS_HARDENING_R2" if round_num == 1
                  else ("DROPPED_AFTER_2_ROUNDS" if round_num == 2 else "DROPPED_AFTER_3_ROUNDS"))
        )
        rev_list = [f"[{m['question_id']}] {m['reason']} -> {m['revision_instruction']}" for m in mechanical_failures]
        verdict_obj = {
            "video_id": vid,
            "round": round_num,
            "zip_path": str(zip_path),
            "zip_sha256": zip_sha256,
            "model": MODEL_SLUG,
            "reasoning_effort": REASONING_EFFORT,
            "zero_token_short_circuit": True,
            "verdict": "REJECT_TO_AUTHOR",
            "gate_status": gate_status,
            "audit_63_pass": False,
            "preflight_pass": False,
            "difficulty_pass": False,
            "codec_h264_pass": bool(media_probe.get("codec_h264_pass")),
            "english_captions_pass": False,
            "silent_qa_pass": False,
            "summary": f"免费本地静态硬闸门拦截 {len(mechanical_failures)} 项机械错误（0 Codex token 消耗），直接退回作者修复。",
            "failed_questions": mechanical_failures,
            "revision_instructions": rev_list,
            "enforced_metrics": {
                "zero_token_short_circuit": True,
                "hard_ratio": 0.0,
                "mechanical_failure_count": len(mechanical_failures),
            },
            "evaluated_at": now_iso(),
        }
        (round_dir / "astra_verdict.json").write_text(json.dumps(verdict_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        md_lines = [
            f"# Video `{vid}` (Round {round_num}) — 零 Token 静态预检拦截 (`REJECT_TO_AUTHOR` / `{gate_status}`)",
            "",
            "- 本次在调用 Codex 之前即由免费本地静态硬闸门拦截（消耗 **0 Codex token**），请修复机械错误后重提：",
            "",
        ] + [f"- {r}" for r in rev_list]
        (round_dir / "astra_report.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
        update_symlinks(vid_dir, round_dir)
        fix_group_perms(vid_dir)
        finished_at = now_iso()
        update_state(
            vid,
            {
                "round": round_num,
                "status": gate_status,
                "verdict": "REJECT_TO_AUTHOR",
                "audit_63_pass": False,
                "preflight_pass": False,
                "difficulty_pass": False,
                "hard_ratio": 0.0,
                "failed_count": len(mechanical_failures),
                "summary": verdict_obj["summary"],
                "verdict_path": str(round_dir / "astra_verdict.json"),
                "report_path": str(round_dir / "astra_report.md"),
                "codex_rc": 0,
                "zero_token_short_circuit": True,
                "finished_at": finished_at,
                "reported_to_coordinator": False,
                "error": None,
            },
            append_history={
                "round": round_num,
                "zip_sha256": zip_sha256,
                "started_at": started_at,
                "finished_at": finished_at,
                "verdict": "REJECT_TO_AUTHOR",
                "gate_status": gate_status,
                "zero_token_short_circuit": True,
                "failed_count": len(mechanical_failures),
            },
        )
        print(f"=== ASTRA QC ZERO-TOKEN REJECT vid={vid} round={round_num} gate_status={gate_status} fails={len(mechanical_failures)} ===", flush=True)
        return 0

    # Phase B: Build Prompt & Run GPT-6.2-Astra (medium)
    if round_num == 3 and r2_baseline:
        prompt_text = build_r3_surgical_prompt(vid, zip_path, round_dir, static_checks, r2_baseline)
    else:
        prompt_text = build_prompt(vid, round_num, zip_path, round_dir, static_checks)
    prompt_file = round_dir / "prompt.md"
    prompt_file.write_text(prompt_text, encoding="utf-8")

    codex_log = logs_dir / "codex.log"
    last_msg = logs_dir / "last_msg.txt"
    env = build_clean_env(pcfg)

    codex_cmd = [
        str(CODEX_BIN), "exec",
        "-C", str(round_dir),
        "-s", "danger-full-access",
        "-m", MODEL_SLUG,
        "-c", f'model_reasoning_effort="{REASONING_EFFORT}"',
        "--skip-git-repo-check",
        "--trust",
        "--color", "never",
        "-o", str(last_msg),
        "-",
    ]
    print(
        f"[Phase B] Launching codex ({MODEL_SLUG} {REASONING_EFFORT} profile={profile} round={round_num} "
        f"no_proxy=true total_timeout={total_timeout_sec}s idle_timeout={idle_timeout_sec}s)...",
        flush=True,
    )
    run_info = run_codex_with_timeout(
        codex_cmd=codex_cmd,
        prompt_file=prompt_file,
        codex_log=codex_log,
        round_dir=round_dir,
        env=env,
        total_timeout_sec=total_timeout_sec,
        idle_timeout_sec=idle_timeout_sec,
    )
    codex_rc = run_info["returncode"]
    quota_hit = detect_quota_exhaustion(codex_log)
    print(
        f"[Phase B] Codex finished rc={codex_rc} timed_out={run_info['timed_out']} "
        f"timeout_kind={run_info['timeout_kind']} elapsed={run_info['elapsed_sec']}s "
        f"idle={run_info['idle_sec']}s quota_hit={quota_hit}",
        flush=True,
    )

    if run_info["timed_out"]:
        err_msg = (
            f"Codex {run_info['timeout_kind']} after elapsed={run_info['elapsed_sec']}s "
            f"idle={run_info['idle_sec']}s (limits: total={total_timeout_sec}s, idle={idle_timeout_sec}s, "
            f"profile={profile}, quota_hit={quota_hit})"
        )
        print(f"[TIMEOUT] {err_msg}", file=sys.stderr, flush=True)
        update_state(vid, {
            "status": "TIMEOUT",
            "codex_profile": profile,
            "timed_out": True,
            "timeout_kind": run_info["timeout_kind"],
            "elapsed_sec": run_info["elapsed_sec"],
            "idle_sec": run_info["idle_sec"],
            "quota_exhausted": bool(quota_hit),
            "quota_pattern": quota_hit,
            "codex_rc": codex_rc,
            "error": err_msg,
            "finished_at": now_iso(),
            "reported_to_coordinator": False,
        })
        return 124

    # Phase C: Enforce Hard Gate & Update State
    try:
        enforced = enforce_hard_gate(vid, round_num, zip_path, round_dir, static_checks, r2_baseline=r2_baseline)
    except Exception as exc:
        err_msg = f"Post-validation failed (codex_rc={codex_rc}, profile={profile}, quota_hit={quota_hit}): {exc}"
        print(f"[ERROR] {err_msg}", file=sys.stderr, flush=True)
        fix_group_perms(vid_dir)
        update_state(vid, {
            "status": "ERROR",
            "codex_profile": profile,
            "timed_out": False,
            "timeout_kind": None,
            "elapsed_sec": run_info["elapsed_sec"],
            "quota_exhausted": bool(quota_hit),
            "quota_pattern": quota_hit,
            "codex_rc": codex_rc,
            "error": err_msg,
            "finished_at": now_iso(),
        })
        return 1

    update_symlinks(vid_dir, round_dir)
    fix_group_perms(vid_dir)
    finished_at = now_iso()
    hist_item = {
        "round": round_num,
        "zip_sha256": zip_sha256,
        "started_at": started_at,
        "finished_at": finished_at,
        "elapsed_sec": run_info["elapsed_sec"],
        "verdict": enforced["verdict"],
        "gate_status": enforced["gate_status"],
        "audit_63_pass": enforced["audit_63_pass"],
        "preflight_pass": enforced["preflight_pass"],
        "difficulty_pass": enforced["difficulty_pass"],
        "hard_ratio": enforced["enforced_metrics"]["hard_ratio"],
        "failed_count": len(enforced["failed_questions"]),
    }
    state_patch = {
        "round": round_num,
        "status": enforced["gate_status"],
        "verdict": enforced["verdict"],
        "audit_63_pass": enforced["audit_63_pass"],
        "preflight_pass": enforced["preflight_pass"],
        "difficulty_pass": enforced["difficulty_pass"],
        "hard_ratio": enforced["enforced_metrics"]["hard_ratio"],
        "failed_count": len(enforced["failed_questions"]),
        "summary": enforced.get("summary", ""),
        "verdict_path": str(round_dir / "astra_verdict.json"),
        "report_path": str(round_dir / "astra_report.md"),
        "codex_rc": codex_rc,
        "timed_out": False,
        "timeout_kind": None,
        "elapsed_sec": run_info["elapsed_sec"],
        "finished_at": finished_at,
        "reported_to_coordinator": False,
        "error": None,
    }
    if enforced.get("surgical_r3_target_qids"):
        state_patch["surgical_r3_target_qids"] = enforced["surgical_r3_target_qids"]
    update_state(vid, state_patch, append_history=hist_item)
    print(
        f"=== ASTRA QC DONE vid={vid} round={round_num} gate_status={enforced['gate_status']} "
        f"audit={enforced['audit_63_pass']} preflight={enforced['preflight_pass']} "
        f"difficulty={enforced['difficulty_pass']} hard_ratio={enforced['enforced_metrics']['hard_ratio']} ===",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
