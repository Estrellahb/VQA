#!/usr/bin/env python3
"""End-to-end tests for dashboard/remote_api.py and dashboard/server.py HTTP endpoints."""
from __future__ import annotations

import hashlib
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_DIR = PROJECT_ROOT / "VideoQA_Validation_Workflow"
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(WORKFLOW_DIR / "production" / "review"))

from build_review import rubric_digest  # type: ignore[import-not-found]
from import_edits import english_card  # type: ignore[import-not-found]
from dashboard.remote_api import RemoteApiService
from dashboard.general_uploads import GeneralFileUploadStore
from dashboard.server import DashboardHandler


def make_valid_vqa_zip(
    dest: Path,
    *,
    video_id: str = "science-057",
    video_bytes: bytes = b"FAKE_MP4_HEADER_1234567890" * 100,
    break_english: bool = False,
    break_binding: bool = False,
) -> tuple[Path, str, int]:
    card = {
        "video_id": video_id,
        "video_title": f"Title {video_id}",
        "video_file": "video.mp4",
        "duration_sec": 60.0,
        "video_category": "Science",
        "video_subcategory": "Physics",
        "questions": [
            {
                "question_id": "q1",
                "question_subcategory": "detail",
                "question_text": "What color is the indicator?",
                "question_text_zh": "指示灯是什么颜色？",
                "answer_text": "Green",
                "answer_text_zh": "绿色",
                "evidence": [
                    {
                        "start_sec": 1.0,
                        "end_sec": 3.0,
                        "evidence_text": "Indicator turns green",
                        "evidence_text_zh": "指示灯变绿",
                    }
                ],
            }
        ],
        "dialogues": [],
    }
    en_card = english_card(card)
    if break_english:
        en_card["questions"][0]["answer_text"] = "Blue"

    card_bytes = json.dumps(card, ensure_ascii=False, indent=2).encode("utf-8")
    en_bytes = json.dumps(en_card, ensure_ascii=False, indent=2).encode("utf-8")

    audit = {
        "video_id": video_id,
        "questions": [
            {"question_id": "q1", "answer_rubric": "Must mention green."}
        ],
    }
    card_sha = hashlib.sha256(card_bytes).hexdigest()
    rub_sha = rubric_digest(audit)
    audit["language_review"] = {
        "verdict": "pass",
        "all_en_zh_checked": True,
        "reviewed_card_sha256": ("0" * 64) if break_binding else card_sha,
        "reviewed_rubric_sha256": rub_sha,
    }
    audit_bytes = json.dumps(audit, ensure_ascii=False, indent=2).encode("utf-8")

    with zipfile.ZipFile(dest, "w") as zf:
        zf.writestr("review/video.mp4", video_bytes, compress_type=zipfile.ZIP_STORED)
        zf.writestr("review/questions.bilingual.json", card_bytes, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("review/questions.json", en_bytes, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("review/audit.production.json", audit_bytes, compress_type=zipfile.ZIP_DEFLATED)

    raw = dest.read_bytes()
    return dest, hashlib.sha256(raw).hexdigest(), len(raw)


class RemoteApiHttpTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vqa_remote_api_test_"))
        self.wf_dir = self.tmp / "VideoQA_Validation_Workflow"
        for sub in ("inbox", "jobs", "results", "ready"):
            (self.wf_dir / sub).mkdir(parents=True)
        # Symlink production/review so validate_vqa_zip_strict uses real helpers
        (self.wf_dir / "production").mkdir()
        (self.wf_dir / "production" / "review").symlink_to(WORKFLOW_DIR / "production" / "review")

        self.token = "test-secret-token-xyz"
        self.api = RemoteApiService(
            project_root=self.tmp,
            workflow_dir=self.wf_dir,
            db_path=self.tmp / "remote_jobs.db",
            log_dir=self.tmp / "logs",
            start_dispatcher=False,
            notify_feishu=False,
        )
        self.general_uploads = GeneralFileUploadStore(self.tmp / "general_uploads")
        self.deliveries_dir = self.tmp / "deliveries"
        self.receipts_dir = self.tmp / "delivery_receipts"
        self.deliveries_dir.mkdir(parents=True, exist_ok=True)
        self.receipts_dir.mkdir(parents=True, exist_ok=True)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), DashboardHandler)
        self.server.daemon_threads = True
        self.server.auth_token = self.token  # type: ignore[attr-defined]
        self.server.remote_api = self.api  # type: ignore[attr-defined]
        self.server.general_uploads = self.general_uploads  # type: ignore[attr-defined]
        self.server.deliveries_dir = self.deliveries_dir  # type: ignore[attr-defined]
        self.server.receipts_dir = self.receipts_dir  # type: ignore[attr-defined]
        self.server.project_root = self.tmp  # type: ignore[attr-defined]
        self.port = self.server.server_port
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.api.stop_dispatcher()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _req(
        self,
        method: str,
        path: str,
        *,
        json_body: dict | None = None,
        raw_body: bytes | None = None,
        headers: dict[str, str] | None = None,
        auth: bool = True,
    ) -> tuple[int, dict, bytes]:
        hdrs = dict(headers or {})
        if auth:
            hdrs.setdefault("X-Upload-Token", self.token)
        data = raw_body
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def _seed_workflow_job(
        self,
        job_id: str,
        sha256: str,
        *,
        video_id: str,
        state: str,
        outcome_status: str | None = None,
        create_result_zip: bool = False,
        error: str | None = None,
    ) -> Path | None:
        jdir = self.wf_dir / "jobs" / job_id
        jdir.mkdir(parents=True, exist_ok=True)
        result_zip_path: Path | None = None
        rel_out = None
        outcome = None
        if outcome_status is not None:
            outcome = {
                "rule": "two_rounds_any_model",
                "status": outcome_status,
                "passing_models": ["gemini-4-neon"] if outcome_status == "pass" else [],
                "automatic_round_outcomes": {
                    "gemini-4-argon": ["success", "success"] if outcome_status == "fail" else ["failure", "failure"],
                    "gemini-4-neon": ["success", "success"] if outcome_status == "fail" else ["failure", "failure"],
                },
                "video_id": video_id,
            }
        if create_result_zip:
            result_zip_path = self.wf_dir / "results" / f"{video_id}_{job_id}_abcdef123456_results.zip"
            with zipfile.ZipFile(result_zip_path, "w") as zf:
                zf.writestr("evaluation.json", json.dumps(outcome or {"status": outcome_status}, ensure_ascii=False))
                zf.writestr("records/records.json", json.dumps({"sample": "answers"}))
            rel_out = f"results/{result_zip_path.name}"

        job_json = {
            "id": job_id,
            "input_sha256": sha256,
            "input_filename": f"hardened_{video_id}_r2.zip",
            "state": state,
            "error": error,
            "result_outcome": outcome,
            "result_output": rel_out,
            "output": rel_out,
        }
        (jdir / "job.json").write_text(json.dumps(job_json, ensure_ascii=False), encoding="utf-8")
        return result_zip_path

    def test_auth_and_health(self) -> None:
        code, _, body = self._req("GET", "/health", auth=False)
        self.assertEqual(code, 200)
        data = json.loads(body)
        self.assertTrue(data["remote_api"])
        self.assertGreaterEqual(data["max_upload_bytes"], 10 * 1024**3)

        code, _, _ = self._req("GET", "/api/jobs", auth=False)
        self.assertEqual(code, 401)

        code, _, _ = self._req(
            "GET", "/api/jobs", auth=False, headers={"Authorization": f"Bearer {self.token}"}
        )
        self.assertEqual(code, 200)

    def test_large_size_limit_over_268mb_accepted_in_init(self) -> None:
        size_268_mib = 268 * 1024 * 1024 + 12345
        code, _, body = self._req(
            "POST",
            "/api/upload/init",
            json_body={"filename": "batch_phones_r2.zip", "size": size_268_mib},
        )
        self.assertEqual(code, 200)
        res = json.loads(body)
        self.assertTrue(res["upload_required"])
        # Clean up
        code, _, _ = self._req("POST", f"/api/upload/cancel/{res['upload_id']}")
        self.assertEqual(code, 200)

    def test_chunked_upload_idempotent_retry_resume_and_auto_start(self) -> None:
        zpath, sha, size = make_valid_vqa_zip(self.tmp / "pkg1.zip", video_id="science-057")
        raw = zpath.read_bytes()
        split = len(raw) // 2

        code, _, body = self._req(
            "POST",
            "/api/upload/init",
            json_body={
                "filename": "hardened_science-057_r2.zip",
                "size": size,
                "sha256": sha,
                "batch_tag": "hardened_20261130",
                "auto_start": True,
            },
        )
        self.assertEqual(code, 200)
        init_res = json.loads(body)
        uid = init_res["upload_id"]
        self.assertTrue(init_res["upload_required"])

        # Upload first half with X-Chunk-Offset: 0
        code, _, body = self._req(
            "PUT",
            f"/api/upload/chunk/{uid}",
            raw_body=raw[:split],
            headers={"X-Chunk-Offset": "0"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["next_offset"], split)

        # Retry first half idempotently at offset 0 (simulates network retry!)
        code, _, body = self._req(
            "PUT",
            f"/api/upload/chunk/{uid}?offset=0",
            raw_body=raw[:split],
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["received"], split)

        # Sparse gap offset must return 409 with next_offset
        code, _, body = self._req(
            "PUT",
            f"/api/upload/chunk/{uid}?offset={split + 10}",
            raw_body=raw[split + 10:],
        )
        self.assertEqual(code, 409)
        self.assertEqual(json.loads(body)["next_offset"], split)

        # Query status
        code, _, body = self._req("GET", f"/api/upload/status/{uid}")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["next_offset"], split)

        # Upload second half via Content-Range
        code, _, body = self._req(
            "PUT",
            f"/api/upload/chunk/{uid}",
            raw_body=raw[split:],
            headers={"Content-Range": f"bytes {split}-{size - 1}/{size}"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["received"], size)

        # Complete
        code, _, body = self._req("POST", f"/api/upload/complete/{uid}", json_body={})
        self.assertEqual(code, 200)
        done = json.loads(body)
        self.assertTrue(done["ok"])
        self.assertTrue(done["auto_started"])
        self.assertEqual(done["status"], "queued")
        self.assertEqual(done["video_id"], "science-057")
        self.assertEqual(done["sha256"], sha)
        task_id = done["task_id"]

        # Query by task_id and by sha256
        code, _, body = self._req("GET", f"/api/job/{task_id}")
        self.assertEqual(code, 200)
        detail = json.loads(body)
        self.assertEqual(detail["status"], "queued")
        self.assertEqual(detail["batch_tag"], "hardened_20261130")
        self.assertEqual(detail["queue_position"], 1)

        code, _, body = self._req("GET", f"/api/job/{sha}")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["task_id"], task_id)

        # List by batch_tag
        code, _, body = self._req("GET", "/api/jobs?batch_tag=hardened_20261130")
        self.assertEqual(code, 200)
        listed = json.loads(body)
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["summary"]["queued"], 1)

    def test_same_filename_different_sha_no_overwrite(self) -> None:
        z1, sha1, sz1 = make_valid_vqa_zip(self.tmp / "a.zip", video_id="vid_a", video_bytes=b"VIDEO_A" * 50)
        z2, sha2, sz2 = make_valid_vqa_zip(self.tmp / "b.zip", video_id="vid_b", video_bytes=b"VIDEO_B" * 50)

        saved_names = []
        for zp, sh, sz in ((z1, sha1, sz1), (z2, sha2, sz2)):
            c, _, b = self._req("POST", "/api/upload/init", json_body={"filename": "reviewer.zip", "size": sz, "sha256": sh, "auto_start": True})
            self.assertEqual(c, 200)
            uid = json.loads(b)["upload_id"]
            c, _, _ = self._req("PUT", f"/api/upload/chunk/{uid}", raw_body=zp.read_bytes())
            self.assertEqual(c, 200)
            c, _, b = self._req("POST", f"/api/upload/complete/{uid}", json_body={})
            self.assertEqual(c, 200)
            saved_names.append(json.loads(b)["saved_name"])

        self.assertEqual(saved_names[0], "reviewer.zip")
        self.assertNotEqual(saved_names[1], "reviewer.zip")
        self.assertIn(sha2[:8], saved_names[1])
        self.assertTrue((self.wf_dir / "inbox" / saved_names[0]).is_file())
        self.assertTrue((self.wf_dir / "inbox" / saved_names[1]).is_file())

    def test_strict_validation_rejects_broken_english_or_binding(self) -> None:
        for label, kwargs in (
            ("broken_english", {"break_english": True}),
            ("broken_binding", {"break_binding": True}),
        ):
            zp, sh, sz = make_valid_vqa_zip(self.tmp / f"{label}.zip", video_id=f"vid_{label}", **kwargs)
            c, _, b = self._req("POST", "/api/upload/init", json_body={"filename": f"{label}.zip", "size": sz, "sha256": sh, "auto_start": True})
            self.assertEqual(c, 200)
            uid = json.loads(b)["upload_id"]
            c, _, _ = self._req("PUT", f"/api/upload/chunk/{uid}", raw_body=zp.read_bytes())
            self.assertEqual(c, 200)
            c, _, b = self._req("POST", f"/api/upload/complete/{uid}", json_body={})
            self.assertEqual(c, 400, f"{label} should be rejected, got: {b.decode()}")

    def test_dedup_real_status_result_fail_download_and_blocked_resume(self) -> None:
        sha_fail = "a" * 64
        fail_zip = self._seed_workflow_job(
            "20261130_090000_000001_aaaaaaaa",
            sha_fail,
            video_id="science-086",
            # Deliberately test workflow.py's difficulty_failed raw state with result_outcome=fail!
            state="difficulty_failed",
            outcome_status="fail",
            create_result_zip=True,
        )
        assert fail_zip is not None

        sha_blocked = "b" * 64
        self._seed_workflow_job(
            "20261130_090001_000002_bbbbbbbb",
            sha_blocked,
            video_id="phones",
            state="blocked",
            error="HTTP 429 rate limited",
        )

        # 1) init dedup on result_fail returns real status + download url + links batch_tag
        c, _, b = self._req(
            "POST",
            "/api/upload/init",
            json_body={
                "filename": "hardened_science-086_r1.zip",
                "size": 1000,
                "sha256": sha_fail,
                "batch_tag": "batch_check_01",
                "auto_start": True,
            },
        )
        self.assertEqual(c, 200)
        d = json.loads(b)
        self.assertTrue(d["deduplicated"])
        self.assertFalse(d["upload_required"])
        self.assertEqual(d["status"], "result_fail")
        self.assertEqual(d["raw_state"], "difficulty_failed")
        self.assertTrue(d["result_available"])
        self.assertFalse(d["can_resume"])
        self.assertEqual(d["result_download_url"], "/api/job/20261130_090000_000001_aaaaaaaa/result.zip")

        # 2) HEAD & GET result.zip MUST work for result_fail!
        c, hdrs, _ = self._req("HEAD", d["result_download_url"])
        self.assertEqual(c, 200)
        self.assertEqual(hdrs.get("X-Result-Status"), "fail")
        self.assertEqual(hdrs.get("X-Job-Status"), "result_fail")

        c, hdrs, zbytes = self._req("GET", d["result_download_url"])
        self.assertEqual(c, 200)
        self.assertEqual(zbytes, fail_zip.read_bytes())
        self.assertEqual(hdrs.get("X-File-SHA256"), hashlib.sha256(zbytes).hexdigest())

        # 3) init dedup on blocked returns status=blocked, can_resume=True, resume_url
        c, _, b = self._req(
            "POST",
            "/api/upload/init",
            json_body={
                "filename": "hardened_phones_r1.zip",
                "size": 2000,
                "sha256": sha_blocked,
                "batch_tag": "batch_check_01",
                "auto_start": True,
            },
        )
        self.assertEqual(c, 200)
        db = json.loads(b)
        self.assertTrue(db["deduplicated"])
        self.assertEqual(db["status"], "blocked")
        self.assertTrue(db["can_resume"])
        self.assertEqual(db["resume_url"], "/api/job/20261130_090001_000002_bbbbbbbb/resume")

        # 4) Downloading result.zip for blocked job returns 409
        c, _, _ = self._req("GET", "/api/job/20261130_090001_000002_bbbbbbbb/result.zip")
        self.assertEqual(c, 409)

        # 5) Trigger resume via POST /api/job/<id>/resume
        c, _, b = self._req("POST", db["resume_url"], json_body={"retry_failures": True})
        self.assertEqual(c, 200)
        rres = json.loads(b)
        self.assertEqual(rres["action"], "resume")
        self.assertEqual(rres["status"], "queued")
        self.assertEqual(rres["queue_position"], 1)

        # 6) GET /api/jobs?batch_tag=batch_check_01 returns BOTH linked jobs!
        c, _, b = self._req("GET", "/api/jobs?batch_tag=batch_check_01")
        self.assertEqual(c, 200)
        blist = json.loads(b)
        self.assertEqual(blist["count"], 2)
        self.assertEqual(blist["summary"].get("result_fail"), 1)
        self.assertEqual(blist["summary"].get("queued"), 1)

    def test_legacy_web_ui_upload_and_restart_resume_persistence(self) -> None:
        # Legacy Web UI flow: no sha256, no offset, empty complete body
        zp, sha, sz = make_valid_vqa_zip(self.tmp / "legacy.zip", video_id="999")
        raw = zp.read_bytes()
        split = len(raw) // 2

        c, _, b = self._req("POST", "/api/upload/init", json_body={"filename": "reviewer_日常生活_999.zip", "size": sz})
        self.assertEqual(c, 200)
        uid = json.loads(b)["upload_id"]

        c, _, b = self._req("PUT", f"/api/upload/chunk/{uid}", raw_body=raw[:split])
        self.assertEqual(c, 200)
        self.assertEqual(json.loads(b)["received"], split)

        # Simulate server restart by reloading RemoteApiService from disk
        reloaded = RemoteApiService(
            project_root=self.tmp,
            workflow_dir=self.wf_dir,
            db_path=self.tmp / "remote_jobs.db",
            log_dir=self.tmp / "logs",
            start_dispatcher=False,
            notify_feishu=False,
        )
        self.server.remote_api = reloaded  # type: ignore[attr-defined]

        c, _, b = self._req("GET", f"/api/upload/status/{uid}")
        self.assertEqual(c, 200)
        self.assertEqual(json.loads(b)["next_offset"], split)

        c, _, b = self._req("PUT", f"/api/upload/chunk/{uid}", raw_body=raw[split:])
        self.assertEqual(c, 200)
        self.assertEqual(json.loads(b)["received"], sz)

        c, _, b = self._req("POST", f"/api/upload/complete/{uid}", raw_body=b"")
        self.assertEqual(c, 200)
        done = json.loads(b)
        self.assertEqual(done["saved_name"], "reviewer_日常生活_999.zip")
        self.assertEqual(done["sha256"], sha)
        self.assertFalse(done["auto_started"])

    def test_decoupled_worker_lock_and_health_reporting(self) -> None:
        import fcntl
        from dashboard.remote_api import probe_worker_lock

        code, _, body = self._req("GET", "/health", auth=False)
        self.assertEqual(code, 200)
        h1 = json.loads(body)
        self.assertEqual(h1["dispatcher_mode"], "external")
        self.assertFalse(h1["worker_running"])
        self.assertEqual(h1["worker"]["queued_tasks"], 0)

        lock_path = self.api.worker_lock_path
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fh.seek(0)
            fh.truncate()
            fh.write(json.dumps({"pid": 424242, "started_at": "2026-11-30T12:15:00+08:00"}).encode("utf-8"))
            fh.flush()

            probed = probe_worker_lock(lock_path)
            self.assertTrue(probed["running"])
            self.assertEqual(probed["pid"], 424242)

            code, _, body = self._req("GET", "/health", auth=False)
            self.assertEqual(code, 200)
            h2 = json.loads(body)
            self.assertTrue(h2["worker_running"])
            self.assertEqual(h2["worker"]["pid"], 424242)

            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

        code, _, body = self._req("GET", "/health", auth=False)
        self.assertEqual(code, 200)
        h3 = json.loads(body)
        self.assertFalse(h3["worker_running"])

    def test_general_file_upload_isolated_from_inbox(self) -> None:
        # 1) Upload arbitrary non-ZIP text file
        payload1 = b"hello general upload\nline 2\n"
        c, _, b = self._req("POST", "/api/files/upload/init", json_body={"filename": "notes.txt", "size": len(payload1)})
        self.assertEqual(c, 200)
        uid1 = json.loads(b)["upload_id"]

        c, _, b = self._req("PUT", f"/api/files/upload/chunk/{uid1}", raw_body=payload1)
        self.assertEqual(c, 200)
        c, _, b = self._req("POST", f"/api/files/upload/complete/{uid1}", raw_body=b"")
        self.assertEqual(c, 200)
        d1 = json.loads(b)
        self.assertEqual(d1["saved_name"], "notes.txt")
        self.assertTrue((self.tmp / "general_uploads" / "notes.txt").is_file())
        self.assertEqual(list((self.wf_dir / "inbox").glob("*")), [])

        # 2) Same filename with different content does NOT overwrite
        payload2 = b"updated notes content"
        c, _, b = self._req("POST", "/api/files/upload/init", json_body={"filename": "notes.txt", "size": len(payload2)})
        self.assertEqual(c, 200)
        uid2 = json.loads(b)["upload_id"]
        c, _, _ = self._req("PUT", f"/api/files/upload/chunk/{uid2}", raw_body=payload2)
        self.assertEqual(c, 200)
        c, _, b = self._req("POST", f"/api/files/upload/complete/{uid2}", raw_body=b"")
        self.assertEqual(c, 200)
        self.assertEqual(json.loads(b)["saved_name"], "notes_2.txt")

        # 3) Zero-byte file supported
        c, _, b = self._req("POST", "/api/files/upload/init", json_body={"filename": "empty.log", "size": 0})
        self.assertEqual(c, 200)
        uid3 = json.loads(b)["upload_id"]
        c, _, b = self._req("POST", f"/api/files/upload/complete/{uid3}", raw_body=b"")
        self.assertEqual(c, 200)
        self.assertEqual(json.loads(b)["size"], 0)

        # 4) List and download work, traversal rejected
        c, _, b = self._req("GET", "/api/files/list")
        self.assertEqual(c, 200)
        flist = json.loads(b)
        self.assertEqual(flist["count"], 3)

        c, _, body = self._req("GET", "/api/files/download/notes.txt")
        self.assertEqual(c, 200)
        self.assertEqual(body, payload1)

        c, _, _ = self._req("GET", "/api/files/download/..%2Fremote_jobs.db")
        self.assertEqual(c, 400)

    def test_delivery_review_excel_edit_trajectory_and_compliance_gate(self) -> None:
        import io
        import openpyxl

        # Build a synthetic pi delivery ZIP containing 1 compliant row and 1 "待审核" row
        wb = openpyxl.Workbook()
        ws_sum = wb.active
        ws_sum.title = "汇总"
        ws_sum.cell(6, 1, "模型")
        ws_sum.cell(6, 2, "轮次")
        ws_sum.cell(6, 3, "应评作答项")
        ws_sum.cell(6, 8, "下一步")
        ws_sum.cell(7, 1, "claude-opus-5-5")
        ws_sum.cell(7, 2, "round-01")
        ws_sum.cell(7, 3, 2)
        ws_sum.cell(7, 8, "待评完")

        ws_det = wb.create_sheet("逐题结果")
        headers = ["模型", "轮次", "题号", "判定", "得分", "证据评价", "判分理由"]
        for ci, h in enumerate(headers, 1):
            ws_det.cell(6, ci, h)
        ws_det.cell(7, 1, "claude-opus-5-5")
        ws_det.cell(7, 2, "round-01")
        ws_det.cell(7, 3, "Q01")
        ws_det.cell(7, 4, "正确")
        ws_det.cell(7, 5, 1)
        ws_det.cell(7, 6, "充分")
        ws_det.cell(7, 7, "回答准确")

        ws_det.cell(8, 1, "claude-opus-5-5")
        ws_det.cell(8, 2, "round-01")
        ws_det.cell(8, 3, "Q02")
        ws_det.cell(8, 4, "待审核")
        ws_det.cell(8, 5, None)
        ws_det.cell(8, 6, "待复核")
        ws_det.cell(8, 7, "模型边界表述待审核")

        buf = io.BytesIO()
        wb.save(buf)
        xlsx_bytes = buf.getvalue()

        inner_bytes = b"INNER_VIDEOQA_ZIP_BYTES_IMMUTABLE_1234567890" * 50
        inner_sha = hashlib.sha256(inner_bytes).hexdigest()
        qdoc = {
            "video_id": "901",
            "video_title": "Demo Audit Video",
            "duration_sec": 120.0,
            "questions": [
                {"question_id": "Q01", "question_text": "What is on the table?", "answer_text": "A red mug."},
                {"question_id": "Q02", "question_text": "How many cups?", "answer_text": "Three cups."},
            ],
        }
        req_q2 = {
            "model": "claude-opus-5-5",
            "messages": [{"role": "user", "content": [{"type": "image", "source": {"type": "base64", "data": "abc"}}, {"type": "text", "text": "How many cups?"}]}],
        }
        res_q2 = {
            "model": "claude-opus-5-5",
            "content": [
                {"type": "thinking", "thinking": "I count two cups on the left."},
                {"type": "text", "text": "{\"answer_text\": \"Two cups.\"}"},
            ],
            "usage": {"input_tokens": 1200, "output_tokens": 40},
        }

        zip_path = self.deliveries_dir / "Daily Life_Demo Audit Video_1130.zip"
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("demo_901_VideoQA.zip", inner_bytes)
            zf.writestr("rollout/demo_901/questions.json", json.dumps(qdoc, ensure_ascii=False))
            zf.writestr("rollout/demo_901/scores.xlsx", xlsx_bytes)
            zf.writestr("rollout/demo_901/claude-opus-5-5/round-01/Q02.request.json", json.dumps(req_q2))
            zf.writestr("rollout/demo_901/claude-opus-5-5/round-01/Q02.response.json", json.dumps(res_q2))

        (self.receipts_dir / "901_receipt.json").write_text(
            json.dumps({"video_id": "901", "output": str(zip_path)}),
            encoding="utf-8",
        )

        # 1) Inspect delivery review -> detects 1 pending item
        c, _, b = self._req("GET", "/api/delivery/901")
        self.assertEqual(c, 200)
        rev = json.loads(b)
        self.assertFalse(rev["compliance"]["compliant"])
        self.assertEqual(rev["compliance"]["pending_count"], 1)
        self.assertEqual(rev["trajectories"]["count"], 1)

        # 2) Compliance gate blocks Google Drive upload while pending_count > 0
        c, _, b = self._req("POST", "/api/delivery/901/upload-gdrive", json_body={"notify_feishu": False})
        self.assertEqual(c, 400)
        self.assertIn("待审核", json.loads(b)["error"])

        # 3) Trajectory viewer extracts Anthropic/Opus request, answer, thinking & reference Q&A
        c, _, b = self._req("GET", "/api/delivery/901/trajectory?model=claude-opus-5-5&round=round-01&qid=Q02")
        self.assertEqual(c, 200)
        td = json.loads(b)
        self.assertEqual(td["response"]["answer_text"], "Two cups.")
        self.assertIn("count two cups", td["response"]["thinking"])
        self.assertEqual(td["reference"]["answer_text"], "Three cups.")

        # 4) Human reviews row 8 -> marks 错误(0) + clean reason -> saves atomically
        c, _, b = self._req(
            "POST",
            "/api/delivery/901/scores",
            json_body={
                "updates": [
                    {
                        "row_index": 8,
                        "verdict": "错误",
                        "evidence": "不支持",
                        "reason": "人工核验轨迹确认模型误答为 2 个杯子，实际为 3 个。",
                    }
                ]
            },
        )
        self.assertEqual(c, 200)
        updated = json.loads(b)
        self.assertTrue(updated["compliance"]["compliant"])
        self.assertEqual(updated["compliance"]["pending_count"], 0)
        self.assertEqual(updated["compliance"]["correct_count"], 1)
        self.assertEqual(updated["compliance"]["incorrect_count"], 1)

        # 5) Inner _VideoQA.zip must remain byte-identical and backup must exist
        with zipfile.ZipFile(zip_path, "r") as zf:
            after_inner_sha = hashlib.sha256(zf.read("demo_901_VideoQA.zip")).hexdigest()
        self.assertEqual(after_inner_sha, inner_sha)
        self.assertGreaterEqual(len(list((self.deliveries_dir / ".backups").glob("*.bak.zip"))), 1)

    def test_worker_runtime_hot_reload_and_pid_safe_stale_reconcile(self) -> None:
        import os
        from dashboard.remote_api import RemoteApiService

        cb_calls: list[tuple[int, int]] = []
        rt_path = self.tmp / "worker_runtime.json"
        svc = RemoteApiService(
            project_root=self.tmp,
            workflow_dir=self.wf_dir,
            db_path=self.tmp / "rt_test.db",
            log_dir=self.tmp / "logs",
            runtime_config_path=rt_path,
            max_workers=6,
            max_total_workflows=6,
            start_dispatcher=False,
            on_limits_changed=lambda: cb_calls.append((svc.max_workers, svc.max_total_workflows)),
        )
        self.assertEqual((svc.max_workers, svc.max_total_workflows), (6, 6))

        # 1) Write worker_runtime.json -> hot-reload raises concurrency to 9 and updates child env without restart
        rt_path.write_text(
            json.dumps({
                "max_workers": 9,
                "max_total_workflows": 9,
                "ffmpeg_threads": 2,
                "gemini_global_concurrency": 16,
                "gemini_process_concurrency": 5,
            }),
            encoding="utf-8",
        )
        changed = svc.reload_runtime_limits()
        self.assertTrue(changed)
        self.assertEqual((svc.max_workers, svc.max_total_workflows), (9, 9))
        self.assertEqual(svc._child_env_overrides.get("VQA_FFMPEG_THREADS"), "2")
        self.assertEqual(svc._child_env_overrides.get("VQA_GEMINI_GLOBAL_CONCURRENCY"), "16")
        self.assertEqual(svc._child_env_overrides.get("VQA_GEMINI_PROCESS_CONCURRENCY"), "5")
        self.assertEqual(cb_calls, [(9, 9)])
        # Second call without mtime change is a fast no-op
        self.assertFalse(svc.reload_runtime_limits())

        # 2) PID-safe mark_stale_running_interrupted preserves live PIDs and only interrupts dead/missing PIDs
        t_live, _ = svc.store.enqueue_start(
            target="/tmp/live.zip", sha256="a" * 64, video_id="live_v",
            original_filename="live.zip", saved_filename="live.zip", batch_tag=None,
        )
        t_dead, _ = svc.store.enqueue_start(
            target="/tmp/dead.zip", sha256="b" * 64, video_id="dead_v",
            original_filename="dead.zip", saved_filename="dead.zip", batch_tag=None,
        )
        svc.store.update_task(int(t_live["id"]), status="running", pid=os.getpid())
        svc.store.update_task(int(t_dead["id"]), status="running", pid=99999999)
        n_marked = svc.store.mark_stale_running_interrupted(skip_alive_pids=True)
        self.assertEqual(n_marked, 1)
        self.assertEqual(svc.store.get_task(int(t_live["id"]))["status"], "running")
        self.assertEqual(svc.store.get_task(int(t_dead["id"]))["status"], "interrupted")


if __name__ == "__main__":
    unittest.main(verbosity=2)
