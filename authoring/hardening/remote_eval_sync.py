#!/usr/bin/env python3
"""Push verified hardened VideoQA reviewer ZIPs to the remote evaluation server and pull results."""

from __future__ import annotations

import argparse
import csv
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from zipfile import ZipFile

DEFAULT_REMOTE_URL = os.environ.get("REMOTE_VQA_URL", "https://vqa.example.invalid")
DEFAULT_USER_AGENT = "VQA-Remote-Sync/1.0"
_VQA_ROOT = Path(os.environ.get("VQA_ROOT", str(Path(__file__).resolve().parents[2])))
DEFAULT_TOKEN_FILE = _VQA_ROOT / ".remote_vqa_upload_token"
DEFAULT_STATE_DIR = _VQA_ROOT / "authoring" / "remote_eval_sync"
DEFAULT_WORKFLOW_DIR = _VQA_ROOT / "VideoQA_Validation_Workflow"
DEFAULT_SCAN_ROOTS = (
    _VQA_ROOT / "authoring" / "hardened_batches",
)
BLOCKED_SCAN_DIR_NAMES = {"raw_unhardened_authored"}
REQUIRED_REVIEW_FILES = (
    "video.mp4",
    "questions.json",
    "questions.bilingual.json",
    "audit.production.json",
    "review_manifest.json",
    "review.html",
)
TERMINAL_RESULT_STATES = {"result_pass", "result_fail"}
DEFAULT_EXPECTED_MODELS = ("claude-opus-5-5", "gemini-4-neon")
SUPERSEDED_SHAS: set[str] = set()
ROUND_ORDER = {"out": 1, "out_r2": 2, "out_r3": 3, "out_r4": 4}
DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _load_review_helpers(workflow_dir: Path) -> tuple:
    review_dir = str(workflow_dir / "production" / "review")
    if review_dir not in sys.path:
        sys.path.insert(0, review_dir)
    from build_review import rubric_digest  # type: ignore
    from import_edits import english_card  # type: ignore
    return english_card, rubric_digest


def sha256_file(path: Path, chunk_bytes: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_bytes):
            digest.update(chunk)
    return digest.hexdigest()


def load_token(token_file: Path | None, prompt_token: bool) -> str:
    env_token = os.environ.get("REMOTE_VQA_UPLOAD_TOKEN", "").strip()
    if env_token:
        return env_token
    candidate = token_file or DEFAULT_TOKEN_FILE
    if candidate.is_file():
        token = candidate.read_text(encoding="utf-8").strip()
        if token:
            return token
    if prompt_token:
        token = getpass.getpass("Remote upload token: ").strip()
        if token:
            return token
    raise RuntimeError(
        f"Missing upload token. Set REMOTE_VQA_UPLOAD_TOKEN or write the token into {candidate} (chmod 600)."
    )


def _round_rank(round_name: str) -> tuple[int, str]:
    if round_name in ROUND_ORDER:
        return (ROUND_ORDER[round_name], round_name)
    match = re.fullmatch(r"out_r(\d+)", round_name)
    if match:
        return (int(match.group(1)), round_name)
    return (0, round_name)


def _pick_zip_in_item_dir(item_dir: Path) -> Path | None:
    zips = sorted(item_dir.glob("reviewer*.zip"))
    if not zips:
        return None
    named = [p for p in zips if p.name != "reviewer.zip"]
    return named[0] if named else zips[0]


def _normalized_upload_name(batch: str, rnd: str, slug: str, src_path: Path) -> str:
    if src_path.name != "reviewer.zip":
        stem = src_path.stem
        return f"{stem}__{batch}_{rnd}.zip"
    safe_slug = re.sub(r"[^A-Za-z0-9._-]+", "_", slug).strip("_") or "item"
    return f"hardened_{batch}_{safe_slug}_{rnd}.zip"


def load_authority_manifest(manifest_path: Path) -> list[dict]:
    """Load an authority manifest (JSON or CSV) containing exact file paths and 64-char SHA256."""
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Authority manifest not found: {manifest_path}")
    if manifest_path.suffix.lower() == ".csv":
        with manifest_path.open("r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
    else:
        raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        rows = raw.get("items", raw) if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        raise ValueError(f"Authority manifest must be a list of records: {manifest_path}")
    items: list[dict] = []
    for row in rows:
        path_str = (row.get("path") or row.get("local_path") or row.get("zip_path") or "").strip()
        expected_sha = (row.get("sha256") or row.get("expected_sha256") or "").strip().lower()
        if not path_str or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
            raise ValueError(f"Authority manifest entry requires valid path and 64-char sha256: {row!r}")
        zp = Path(path_str)
        upload_name = (row.get("upload_filename") or zp.name).strip()
        items.append({
            "batch": row.get("batch") or "authority_manifest",
            "round": row.get("round") or "final",
            "slug": row.get("video_id") or row.get("slug") or zp.stem,
            "path": zp,
            "upload_filename": upload_name,
            "expected_sha256": expected_sha,
        })
    return items


def discover_latest_packages(
    roots: list[Path],
    explicit_zips: list[Path],
    authority_manifest: Path | None = None,
) -> list[dict]:
    if authority_manifest is not None:
        return load_authority_manifest(authority_manifest)
    selected: dict[tuple[str, str], dict] = {}
    for root in roots:
        if root.name in BLOCKED_SCAN_DIR_NAMES:
            raise ValueError(
                f"Refusing to directory-scan {root}: mixed R1/R2/R3 versions exist; use --authority-manifest instead."
            )
        if not root.is_dir():
            continue
        batch = root.name
        for round_dir in sorted(root.glob("out*"), key=lambda p: _round_rank(p.name)):
            if not round_dir.is_dir():
                continue
            rnd = round_dir.name
            for item_dir in sorted(round_dir.iterdir()):
                if not item_dir.is_dir():
                    continue
                zp = _pick_zip_in_item_dir(item_dir)
                if zp is None:
                    continue
                selected[(batch, item_dir.name)] = {
                    "batch": batch,
                    "round": rnd,
                    "slug": item_dir.name,
                    "path": zp,
                    "upload_filename": _normalized_upload_name(batch, rnd, item_dir.name, zp),
                }
    items = [selected[k] for k in sorted(selected)]
    for zp in explicit_zips:
        items.append({
            "batch": "explicit",
            "round": "direct",
            "slug": zp.stem,
            "path": zp,
            "upload_filename": zp.name,
        })
    return items


def verify_reviewer_zip(
    path: Path,
    workflow_dir: Path = DEFAULT_WORKFLOW_DIR,
    expected_sha256: str | None = None,
) -> dict:
    """Strictly verify ZIP integrity, 6-file review layout, bilingual projection, and review hashes."""
    english_card, rubric_digest = _load_review_helpers(workflow_dir)
    if not path.is_file():
        raise ValueError(f"File not found: {path}")
    actual_sha = sha256_file(path)
    if expected_sha256 and actual_sha != expected_sha256.lower():
        raise ValueError(f"{path.name}: sha256 mismatch (expected {expected_sha256[:12]}, got {actual_sha[:12]})")
    with ZipFile(path) as archive:
        names = set(archive.namelist())
        expected = {f"review/{name}" for name in REQUIRED_REVIEW_FILES}
        missing = sorted(expected - names)
        if missing:
            raise ValueError(f"{path.name}: missing required files {missing}")
        bad_member = archive.testzip()
        if bad_member is not None:
            raise ValueError(f"{path.name}: corrupt ZIP member {bad_member}")
        card_bytes = archive.read("review/questions.bilingual.json")
        english_bytes = archive.read("review/questions.json")
        audit_bytes = archive.read("review/audit.production.json")
    card = json.loads(card_bytes.decode("utf-8-sig"))
    english = json.loads(english_bytes.decode("utf-8-sig"))
    audit = json.loads(audit_bytes.decode("utf-8-sig"))
    if english != english_card(card):
        raise ValueError(f"{path.name}: questions.json differs from english_card(questions.bilingual.json)")
    language = audit.get("language_review") or {}
    expected_card_sha = hashlib.sha256(card_bytes).hexdigest()
    expected_rubric_sha = rubric_digest(audit)
    if language.get("verdict") != "pass" or language.get("all_en_zh_checked") is not True:
        raise ValueError(f"{path.name}: language_review verdict is not pass/checked")
    if language.get("reviewed_card_sha256") != expected_card_sha:
        raise ValueError(f"{path.name}: reviewed_card_sha256 mismatch")
    if language.get("reviewed_rubric_sha256") != expected_rubric_sha:
        raise ValueError(f"{path.name}: reviewed_rubric_sha256 mismatch")
    return {
        "video_id": card.get("video_id", ""),
        "size": path.stat().st_size,
        "sha256": actual_sha,
    }


class RemoteVQAClient:
    """Direct HTTP client using an explicit no-proxy opener."""

    def __init__(self, base_url: str, token: str | None = None, timeout: int = 120):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.opener = DIRECT_OPENER

    def _headers(self, extra: dict[str, str] | None = None, auth: bool = True) -> dict[str, str]:
        headers: dict[str, str] = {"User-Agent": DEFAULT_USER_AGENT}
        if auth and self.token:
            headers["X-Upload-Token"] = self.token
        if extra:
            headers.update(extra)
        return headers

    def request_json(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        data: bytes | None = None,
        extra_headers: dict[str, str] | None = None,
        auth: bool = True,
    ) -> dict:
        headers = self._headers(extra_headers, auth=auth)
        body = data
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(f"{self.base_url}{path}", data=body, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {exc.code} {method} {path}: {err_body}") from exc

    def health(self) -> dict:
        return self.request_json("GET", "/health", auth=False)

    def upload_init(
        self,
        filename: str,
        size: int,
        sha256: str,
        batch_tag: str,
        auto_start: bool = True,
        resume_if_incomplete: bool = False,
    ) -> dict:
        return self.request_json(
            "POST",
            "/api/upload/init",
            payload={
                "filename": filename,
                "size": size,
                "sha256": sha256,
                "batch_tag": batch_tag,
                "auto_start": auto_start,
                "resume_if_incomplete": resume_if_incomplete,
            },
        )

    def upload_status(self, upload_id: str) -> dict:
        return self.request_json("GET", f"/api/upload/status/{urllib.parse.quote(upload_id)}")

    def upload_chunk(self, upload_id: str, offset: int, chunk: bytes) -> dict:
        return self.request_json(
            "PUT",
            f"/api/upload/chunk/{urllib.parse.quote(upload_id)}",
            data=chunk,
            extra_headers={
                "Content-Type": "application/octet-stream",
                "X-Chunk-Offset": str(offset),
            },
        )

    def upload_complete(self, upload_id: str, sha256: str, batch_tag: str, auto_start: bool = True) -> dict:
        return self.request_json(
            "POST",
            f"/api/upload/complete/{urllib.parse.quote(upload_id)}",
            payload={"sha256": sha256, "batch_tag": batch_tag, "auto_start": auto_start},
        )

    def get_job(self, job_or_sha: str) -> dict:
        return self.request_json("GET", f"/api/job/{urllib.parse.quote(job_or_sha)}")

    def list_jobs(self, batch_tag: str | None = None, limit: int = 200) -> dict:
        params = {"limit": str(limit)}
        if batch_tag:
            params["batch_tag"] = batch_tag
        qs = urllib.parse.urlencode(params)
        return self.request_json("GET", f"/api/jobs?{qs}")

    def resume_job(self, job_or_sha: str, batch_tag: str | None = None) -> dict:
        payload = {"batch_tag": batch_tag} if batch_tag else {}
        return self.request_json("POST", f"/api/job/{urllib.parse.quote(job_or_sha)}/resume", payload=payload)

    def download_result(self, job_or_sha: str, dest_path: Path) -> dict:
        url = f"{self.base_url}/api/job/{urllib.parse.quote(job_or_sha)}/result.zip"
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
        digest = hashlib.sha256()
        started = time.monotonic()
        try:
            with self.opener.open(req, timeout=max(self.timeout, 300)) as resp:
                expected_sha = (resp.headers.get("X-File-SHA256") or "").strip().lower()
                job_status = (resp.headers.get("X-Job-Status") or "").strip()
                result_status = (resp.headers.get("X-Result-Status") or "").strip()
                with tmp_path.open("wb") as out:
                    while buf := resp.read(1024 * 1024):
                        out.write(buf)
                        digest.update(buf)
            actual_sha = digest.hexdigest()
            if expected_sha and actual_sha != expected_sha:
                raise RuntimeError(f"Result SHA-256 mismatch: expected {expected_sha}, got {actual_sha}")
            os.replace(tmp_path, dest_path)
            elapsed = max(time.monotonic() - started, 1e-3)
            size = dest_path.stat().st_size
            return {
                "path": str(dest_path),
                "sha256": actual_sha,
                "job_status": job_status,
                "result_status": result_status,
                "size": size,
                "mib_per_s": (size / 1048576) / elapsed,
            }
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)


def upload_with_resume(
    client: RemoteVQAClient,
    zip_path: Path,
    upload_filename: str,
    meta: dict,
    batch_tag: str,
    auto_start: bool = True,
    resume_if_incomplete: bool = False,
    chunk_size: int = 16 * 1024 * 1024,
    max_retries: int = 5,
    verbose: bool = False,
) -> dict:
    init_resp = client.upload_init(
        filename=upload_filename,
        size=meta["size"],
        sha256=meta["sha256"],
        batch_tag=batch_tag,
        auto_start=auto_start,
        resume_if_incomplete=resume_if_incomplete,
    )
    if init_resp.get("deduplicated") or not init_resp.get("upload_required", True):
        return init_resp

    upload_id = init_resp["upload_id"]
    server_max = int(init_resp.get("chunk_max_bytes") or chunk_size)
    effective_chunk = min(chunk_size, server_max)
    offset = int(init_resp.get("next_offset") or 0)
    total = meta["size"]
    started = time.monotonic()

    with zip_path.open("rb") as handle:
        while offset < total:
            handle.seek(offset)
            data = handle.read(effective_chunk)
            if not data:
                break
            attempt = 0
            chunk_started = time.monotonic()
            while True:
                try:
                    resp = client.upload_chunk(upload_id, offset, data)
                    offset = int(resp.get("received", offset + len(data)))
                    if verbose:
                        dt = max(time.monotonic() - chunk_started, 1e-3)
                        avg_dt = max(time.monotonic() - started, 1e-3)
                        pct = (offset * 100.0 / total) if total else 100.0
                        print(
                            f"    chunk {offset/1048576:.1f}/{total/1048576:.1f} MiB ({pct:.0f}%) "
                            f"inst={(len(data)/1048576)/dt:.2f} MiB/s avg={(offset/1048576)/avg_dt:.2f} MiB/s",
                            flush=True,
                        )
                    break
                except Exception as exc:
                    attempt += 1
                    if attempt > max_retries:
                        raise RuntimeError(f"Chunk upload failed after {max_retries} retries at offset {offset}: {exc}") from exc
                    time.sleep(min(2 * attempt, 10))
                    status = client.upload_status(upload_id)
                    offset = int(status.get("next_offset", offset))
                    if offset >= total:
                        break
                    handle.seek(offset)
                    data = handle.read(effective_chunk)

    res = client.upload_complete(upload_id, sha256=meta["sha256"], batch_tag=batch_tag, auto_start=auto_start)
    if verbose:
        total_dt = max(time.monotonic() - started, 1e-3)
        res["_upload_seconds"] = round(total_dt, 2)
        res["_upload_mib_per_s"] = round((total / 1048576) / total_dt, 2)
    return res



def inspect_result_zip(path: Path, expected_models: tuple[str, ...] = DEFAULT_EXPECTED_MODELS) -> dict:
    """Inspect pulled results.zip for recorded models, per-model call counts, and missing dual-model coverage."""
    with ZipFile(path) as archive:
        ev = json.loads(archive.read("evaluation.json").decode("utf-8-sig"))
        recs_raw = json.loads(archive.read("records/records.json").decode("utf-8-sig"))
    rec_list = recs_raw.get("records") if isinstance(recs_raw, dict) and "records" in recs_raw else (list(recs_raw.values()) if isinstance(recs_raw, dict) else recs_raw)
    by_model: dict[str, dict[str, int]] = {}
    for rec in rec_list or []:
        if not isinstance(rec, dict):
            continue
        model = str(rec.get("model") or "unknown")
        stats = by_model.setdefault(model, {"ok": 0, "error": 0, "correct": 0, "total": 0})
        stats["total"] += 1
        if rec.get("status") == "ok":
            stats["ok"] += 1
        else:
            stats["error"] += 1
        if (rec.get("grade") or {}).get("verdict") == "correct":
            stats["correct"] += 1
    present = sorted(by_model)
    missing = [m for m in expected_models if m not in by_model]
    return {
        "video_id": ev.get("video_id", ""),
        "status": ev.get("status", ""),
        "passing_models": ev.get("passing_models") or [],
        "models_present": present,
        "missing_expected_models": missing,
        "dual_model_complete": len(missing) == 0,
        "by_model": by_model,
    }


def load_manifest(path: Path) -> dict:
    if not path.is_file():
        return {"items": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def save_manifest(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _record_from_response(item: dict, meta: dict, resp: dict, batch_tag: str) -> dict:
    job_obj = resp.get("job") if isinstance(resp.get("job"), dict) else {}
    job_id = resp.get("workflow_job_id") or resp.get("job_id") or job_obj.get("job_id") or resp.get("task_id") or ""
    status = resp.get("status") or job_obj.get("status") or ""
    return {
        "upload_filename": item["upload_filename"],
        "local_path": str(item["path"]),
        "batch": item["batch"],
        "round": item["round"],
        "slug": item["slug"],
        "video_id": meta["video_id"],
        "size": meta["size"],
        "sha256": meta["sha256"],
        "batch_tag": batch_tag,
        "job_id": job_id,
        "task_id": resp.get("task_id") or job_obj.get("task_id") or "",
        "status": status,
        "deduplicated": bool(resp.get("deduplicated")),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def cmd_scan(args: argparse.Namespace) -> int:
    roots = [] if (args.zip or args.authority_manifest) and not args.root else [Path(p) for p in (args.root or DEFAULT_SCAN_ROOTS)]
    explicit = [Path(p) for p in (args.zip or [])]
    authority = Path(args.authority_manifest) if args.authority_manifest else None
    items = discover_latest_packages(roots, explicit, authority_manifest=authority)
    ok_count = 0
    for idx, item in enumerate(items, 1):
        try:
            meta = verify_reviewer_zip(item["path"], Path(args.workflow_dir), expected_sha256=item.get("expected_sha256"))
            ok_count += 1
            print(
                f"[{idx:02d}] OK   {item['upload_filename']} | vid={meta['video_id']} "
                f"| {meta['size']/1048576:.1f} MiB | sha256={meta['sha256'][:12]} | src={item['path']}",
                flush=True,
            )
        except Exception as exc:
            print(f"[{idx:02d}] FAIL {item['upload_filename']} | {exc}", flush=True)
    print(f"Summary: {ok_count}/{len(items)} verified ready.", flush=True)
    return 0 if ok_count == len(items) else 1


def cmd_push(args: argparse.Namespace) -> int:
    roots = [] if (args.zip or args.authority_manifest) and not args.root else [Path(p) for p in (args.root or DEFAULT_SCAN_ROOTS)]
    explicit = [Path(p) for p in (args.zip or [])]
    authority = Path(args.authority_manifest) if args.authority_manifest else None
    items = discover_latest_packages(roots, explicit, authority_manifest=authority)
    if args.match:
        pat = re.compile(args.match)
        items = [i for i in items if pat.search(i["upload_filename"]) or pat.search(str(i["path"]))]
    if args.limit and args.limit > 0:
        items = items[: args.limit]

    verified: list[tuple[dict, dict]] = []
    for item in items:
        meta = verify_reviewer_zip(item["path"], Path(args.workflow_dir), expected_sha256=item.get("expected_sha256"))
        verified.append((item, meta))

    if args.dry_run:
        health = RemoteVQAClient(args.url).health()
        print("Remote health (direct, no proxy):", json.dumps(health, ensure_ascii=False), flush=True)
        for item, meta in verified:
            print(f"DRY-RUN would push {item['upload_filename']} ({meta['size']/1048576:.1f} MiB, sha256={meta['sha256'][:12]})", flush=True)
        return 0

    token = load_token(Path(args.token_file) if args.token_file else None, args.prompt_token)
    client = RemoteVQAClient(args.url, token=token)
    health = client.health()
    print("Remote health (direct, no proxy):", json.dumps(health, ensure_ascii=False), flush=True)

    manifest_path = Path(args.state_dir) / "manifest.json"
    manifest = load_manifest(manifest_path)

    total_bytes = sum(m["size"] for _, m in verified)
    print(f"Starting push of {len(verified)} packages ({total_bytes/1048576:.1f} MiB total), batch_tag={args.batch_tag}", flush=True)

    for idx, (item, meta) in enumerate(verified, 1):
        print(f"[{idx}/{len(verified)}] Pushing {item['upload_filename']} ({meta['size']/1048576:.1f} MiB)...", flush=True)
        resp = upload_with_resume(
            client=client,
            zip_path=item["path"],
            upload_filename=item["upload_filename"],
            meta=meta,
            batch_tag=args.batch_tag,
            auto_start=not args.no_auto_start,
            resume_if_incomplete=args.resume_if_incomplete,
            chunk_size=args.chunk_mb * 1024 * 1024,
            verbose=True,
        )
        entry = _record_from_response(item, meta, resp, args.batch_tag)
        manifest["items"][meta["sha256"]] = entry
        save_manifest(manifest_path, manifest)
        speed_note = (
            f" time={resp['_upload_seconds']}s avg={resp['_upload_mib_per_s']} MiB/s"
            if "_upload_mib_per_s" in resp
            else ""
        )
        qpos = resp.get("queue_position", "-")
        print(
            f"  DONE -> job_id={entry['job_id']} task_id={entry['task_id']} "
            f"status={entry['status']} qpos={qpos} dedup={entry['deduplicated']}{speed_note}",
            flush=True,
        )
    return 0



def _pull_by_manifest(client: RemoteVQAClient, state_dir: Path, manifest_path: Path, overwrite: bool = False, verbose: bool = False) -> dict:
    manifest = load_manifest(manifest_path)
    items_by_sha = manifest.get("items", {})
    counts: dict[str, int] = {}
    new_pulls: list[dict] = []
    running_items: list[str] = []
    partial_items: list[str] = []
    fail_items: list[str] = []

    for sha, entry in items_by_sha.items():
        if sha in SUPERSEDED_SHAS:
            counts["superseded"] = counts.get("superseded", 0) + 1
            continue
        existing = entry.get("result_local_path")
        if not overwrite and existing and Path(existing).is_file():
            st_cached = entry.get("status") or "result_pass"
            counts[st_cached] = counts.get(st_cached, 0) + 1
            continue
        try:
            job = client.get_job(sha)
        except Exception as exc:
            counts["query_err"] = counts.get("query_err", 0) + 1
            if verbose:
                print(f"  ERR {entry.get('video_id')} ({sha[:12]}): {exc}", flush=True)
            continue
        status = job.get("status") or "unknown"
        vid = job.get("video_id") or entry.get("video_id") or ""
        tid = job.get("task_id") or entry.get("task_id") or ""
        job_id = job.get("job_id") or entry.get("job_id") or tid
        prog = job.get("progress") or {}
        models = job.get("execution_models") or []
        entry["status"] = status
        if job_id:
            entry["job_id"] = job_id
        if tid:
            entry["task_id"] = tid
        counts[status] = counts.get(status, 0) + 1

        if job.get("result_available") and job_id:
            bucket = status if status in TERMINAL_RESULT_STATES else "other"
            stem = Path(entry.get("upload_filename") or job.get("input_filename") or vid or job_id).stem
            dest = state_dir / "results" / bucket / f"{stem}__{job_id}_results.zip"
            if not dest.exists() or overwrite:
                dl = client.download_result(job_id, dest)
                entry["result_local_path"] = dl["path"]
                entry["result_sha256"] = dl["sha256"]
            info = inspect_result_zip(dest)
            entry["models_present"] = info["models_present"]
            entry["dual_model_complete"] = info["dual_model_complete"]
            tag = "DUAL-OK" if info["dual_model_complete"] else f"MISSING={info['missing_expected_models']}"
            new_pulls.append({"task_id": tid, "video_id": vid, "bucket": bucket, "tag": tag, "models": info["models_present"]})
            print(f"  PULLED [{bucket}] {tid} ({vid}) -> {dest.name} [{tag}]", flush=True)
            if status == "result_fail":
                fail_items.append(f"{tid}:{vid}")
        elif status == "running":
            running_items.append(f"{tid}:{vid}({prog.get('ok_calls',0)}/{prog.get('total_calls',0)},err={prog.get('error_calls',0)},models={models})")
        elif status in ("partial", "blocked", "stopped"):
            partial_items.append(f"{tid}:{vid}({status},{prog.get('ok_calls',0)}/{prog.get('total_calls',0)},err={prog.get('error_calls',0)})")

    save_manifest(manifest_path, manifest)
    print(f"[{time.strftime('%H:%M:%S')}] Manifest pull: counts={json.dumps(counts, ensure_ascii=False)} new_pulls={len(new_pulls)} fails={len(fail_items)}", flush=True)
    if verbose or running_items or partial_items:
        print(f"  running({len(running_items)}): {running_items}", flush=True)
        print(f"  partial/blocked({len(partial_items)}): {partial_items}", flush=True)
    return {"counts": counts, "new_pulls": new_pulls, "fails": fail_items, "running": running_items, "partial": partial_items}


def cmd_pull(args: argparse.Namespace) -> int:
    token = load_token(Path(args.token_file) if args.token_file else None, args.prompt_token)
    client = RemoteVQAClient(args.url, token=token)
    state_dir = Path(args.state_dir)
    manifest_path = state_dir / "manifest.json"
    manifest = load_manifest(manifest_path)
    items_by_sha = manifest.get("items", {})

    if getattr(args, "by_manifest", False):
        while True:
            res = _pull_by_manifest(client, state_dir, manifest_path, overwrite=args.overwrite, verbose=args.verbose)
            if not args.wait or not res["running"]:
                break
            time.sleep(args.poll_interval)
        return 0

    while True:
        remote = client.list_jobs(batch_tag=args.batch_tag)
        jobs = remote.get("jobs", [])
        hc = remote.get("host_concurrency") or {}
        print(
            f"[{time.strftime('%H:%M:%S')}] Batch '{args.batch_tag}': total={remote.get('total')} "
            f"summary={json.dumps(remote.get('summary', {}), ensure_ascii=False)} "
            f"active_procs={hc.get('active_workflow_processes')}/{hc.get('max_total_workflows')}",
            flush=True,
        )
        pending = 0
        for job in jobs:
            job_id = job.get("job_id") or job.get("workflow_job_id") or job.get("task_id")
            sha = job.get("sha256") or ""
            status = job.get("status") or ""
            prog = job.get("progress") or {}
            available = bool(job.get("result_available"))
            if sha in items_by_sha:
                items_by_sha[sha]["status"] = status
                if job_id:
                    items_by_sha[sha]["job_id"] = job_id
            if status not in TERMINAL_RESULT_STATES and status not in {"blocked", "partial", "stopped"}:
                pending += 1
            if args.verbose:
                print(
                    f"  - {job.get('video_id')} ({job.get('task_id') or job_id}): "
                    f"status={status} prog={prog.get('ok_calls',0)}/{prog.get('total_calls',0)} "
                    f"err={prog.get('error_calls',0)} qpos={job.get('queue_position')}",
                    flush=True,
                )
            if available and job_id:
                bucket = status if status in TERMINAL_RESULT_STATES else "other"
                stem = Path(items_by_sha.get(sha, {}).get("upload_filename") or job.get("input_filename") or job_id).stem
                dest = state_dir / "results" / bucket / f"{stem}__{job_id}_results.zip"
                if not dest.exists() or args.overwrite:
                    dl = client.download_result(job_id, dest)
                    if sha in items_by_sha:
                        items_by_sha[sha]["result_local_path"] = dl["path"]
                        items_by_sha[sha]["result_sha256"] = dl["sha256"]
                    info = inspect_result_zip(dest)
                    if sha in items_by_sha:
                        items_by_sha[sha]["models_present"] = info["models_present"]
                        items_by_sha[sha]["dual_model_complete"] = info["dual_model_complete"]
                    tag = "DUAL-OK" if info["dual_model_complete"] else f"MISSING={info['missing_expected_models']}"
                    print(f"  PULLED [{bucket}] {dest.name} ({dl['size']/1024:.1f} KiB, {dl['mib_per_s']:.2f} MiB/s) [{tag}]", flush=True)
        save_manifest(manifest_path, manifest)
        if not args.wait or pending == 0:
            break
        time.sleep(args.poll_interval)
    return 0



def cmd_audit_results(args: argparse.Namespace) -> int:
    results_root = Path(args.state_dir) / "results"
    zips = sorted(results_root.glob("*/*.zip"))
    dual_cnt = 0
    single_cnt = 0
    for zp in zips:
        info = inspect_result_zip(zp)
        if info["dual_model_complete"]:
            dual_cnt += 1
        else:
            single_cnt += 1
        print(
            f"[{zp.parent.name}] {info['video_id']} | models={info['models_present']} "
            f"| missing={info['missing_expected_models']} | stats={json.dumps(info['by_model'], ensure_ascii=False)}",
            flush=True,
        )
    print(f"Audit summary: total={len(zips)} dual_complete={dual_cnt} single_or_incomplete={single_cnt}", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--url", default=DEFAULT_REMOTE_URL)
    common.add_argument("--token-file", default=str(DEFAULT_TOKEN_FILE))
    common.add_argument("--prompt-token", action="store_true")
    common.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    common.add_argument("--workflow-dir", default=str(DEFAULT_WORKFLOW_DIR))

    parser = argparse.ArgumentParser(description="Sync hardened VideoQA packages to remote evaluation runner")
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", parents=[common], help="Discover latest-round hardened ZIPs and verify locally")
    p_scan.add_argument("--root", action="append", help="Authoring root directory (repeatable)")
    p_scan.add_argument("--zip", action="append", help="Explicit ZIP path (repeatable)")
    p_scan.add_argument("--authority-manifest", help="Authoritative JSON/CSV manifest with exact path + sha256")
    p_scan.set_defaults(func=cmd_scan)

    p_push = sub.add_parser("push", parents=[common], help="Verify and upload hardened ZIPs to remote server")
    p_push.add_argument("--root", action="append")
    p_push.add_argument("--zip", action="append")
    p_push.add_argument("--authority-manifest", help="Authoritative JSON/CSV manifest with exact path + sha256")
    p_push.add_argument("--match", help="Regex filter on upload filename or path")
    p_push.add_argument("--limit", type=int, default=0, help="Max packages to upload")
    p_push.add_argument("--batch-tag", default="hardened_20261130")
    p_push.add_argument("--chunk-mb", type=int, default=16)
    p_push.add_argument("--no-auto-start", action="store_true")
    p_push.add_argument("--resume-if-incomplete", action="store_true")
    p_push.add_argument("--dry-run", action="store_true")
    p_push.set_defaults(func=cmd_push)

    p_pull = sub.add_parser("pull", parents=[common], help="Sync remote job statuses and download available result ZIPs")
    p_pull.add_argument("--batch-tag", default="hardened_20261130")
    p_pull.add_argument("--wait", action="store_true", help="Poll until no active jobs remain")
    p_pull.add_argument("--poll-interval", type=int, default=30)
    p_pull.add_argument("--overwrite", action="store_true")
    p_pull.add_argument("--verbose", action="store_true")
    p_pull.add_argument("--by-manifest", action="store_true", help="Query each unpulled manifest item via GET /api/job/<sha256>")
    p_pull.set_defaults(func=cmd_pull)

    p_audit = sub.add_parser("audit-results", parents=[common], help="Audit local pulled results.zip files for dual-model coverage")
    p_audit.set_defaults(func=cmd_audit_results)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
