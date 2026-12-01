#!/usr/bin/env python3
"""Tests for pi delivery strict upload, question editor + pi 1.6.12 recheck, and video_id resolution."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import http.client
from http.server import ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile

import openpyxl

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dashboard.general_uploads import GeneralFileUploadStore
from dashboard.pi_delivery_upload import PiDeliveryUploadStore
from dashboard.question_editor import QuestionEditorService
from dashboard.remote_api import RemoteApiService
from dashboard.server import (
    DashboardHandler,
    build_video_model_matrix,
    classify_drive_sync,
    extract_video_id,
    resolve_inbox_video_id,
)


def _make_scores_xlsx_bytes() -> bytes:
    wb = openpyxl.Workbook()
    ws_sum = wb.active
    ws_sum.title = "汇总"
    ws_sum.append(["汇总"])
    ws_det = wb.create_sheet("逐题结果")
    for _ in range(5):
        ws_det.append([])
    ws_det.append(["模型", "轮次", "题号", "判定", "得分", "证据评价", "判分理由"])
    ws_det.append(["gemini-4-argon", "round-01", "Q01", "正确", 1, "充分", "回答准确完整"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def make_pi_delivery_zip(
    dest: Path,
    *,
    video_id: str = "955",
    archive_key: str = "demo_case_955",
    include_inner: bool = True,
    include_rollout_q: bool = True,
    mismatch_q: bool = False,
    include_scores: bool = True,
    include_trajectories: bool = True,
    unpaired_trajectory: bool = False,
) -> Path:
    card = {
        "video_id": video_id,
        "video_title": f"Demo Video {video_id}",
        "video_file": "video.mp4",
        "duration_sec": 120.5,
        "video_category": "Daily Life",
        "video_subcategory": "Cooking",
        "questions": [
            {
                "question_id": "Q01",
                "question_subcategory": "detail",
                "question_text": "What ingredient is added first?",
                "answer_text": "Olive oil.",
                "evidence": [{"start_sec": 5.0, "end_sec": 10.0, "description": "Pours olive oil"}],
            }
        ],
        "dialogues": [],
    }
    q_bytes = json.dumps(card, ensure_ascii=False, indent=2).encode("utf-8")

    inner_buf = io.BytesIO()
    with zipfile.ZipFile(inner_buf, "w") as izf:
        izf.writestr("video.mp4", b"FAKE_MP4_DATA_1234567890" * 50, compress_type=zipfile.ZIP_STORED)
        if mismatch_q:
            altered = dict(card)
            altered["video_title"] = "Mismatch Title"
            izf.writestr("questions.json", json.dumps(altered).encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
        else:
            izf.writestr("questions.json", q_bytes, compress_type=zipfile.ZIP_DEFLATED)

    with zipfile.ZipFile(dest, "w") as zf:
        if include_inner:
            zf.writestr(f"{archive_key}_VideoQA.zip", inner_buf.getvalue(), compress_type=zipfile.ZIP_STORED)
        if include_rollout_q:
            zf.writestr(f"rollout/{archive_key}/questions.json", q_bytes, compress_type=zipfile.ZIP_DEFLATED)
        if include_scores:
            zf.writestr(f"rollout/{archive_key}/scores.xlsx", _make_scores_xlsx_bytes(), compress_type=zipfile.ZIP_DEFLATED)
        if include_trajectories:
            zf.writestr(
                f"rollout/{archive_key}/gemini-4-argon/round-01/Q01.request.json",
                json.dumps({"contents": [{"text": "Q01"}]}).encode("utf-8"),
                compress_type=zipfile.ZIP_DEFLATED,
            )
            if not unpaired_trajectory:
                zf.writestr(
                    f"rollout/{archive_key}/gemini-4-argon/round-01/Q01.response.json",
                    json.dumps({"candidates": [{"content": {"parts": [{"text": "Olive oil."}]}}]}).encode("utf-8"),
                    compress_type=zipfile.ZIP_DEFLATED,
                )
    return dest


class DashboardUpgradesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vqa_dash_upgrade_test_"))
        self.wf_dir = self.tmp / "VideoQA_Validation_Workflow"
        for sub in ("inbox", "jobs", "results", "ready"):
            (self.wf_dir / sub).mkdir(parents=True)
        self.deliveries_dir = self.tmp / "deliveries"
        self.receipts_dir = self.tmp / "delivery_receipts"
        self.runs_dir = self.tmp / "delivery_runs"
        self.log_dir = self.tmp / "logs"
        for d in (self.deliveries_dir, self.receipts_dir, self.runs_dir, self.log_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.token = "upgrade-test-token"
        self.api = RemoteApiService(
            project_root=self.tmp,
            workflow_dir=self.wf_dir,
            db_path=self.tmp / "remote_jobs.db",
            log_dir=self.log_dir,
            start_dispatcher=False,
            notify_feishu=False,
        )
        self.general = GeneralFileUploadStore(self.tmp / "general_uploads")
        self.qeditor = QuestionEditorService(
            project_root=PROJECT_ROOT,  # so real pi-1.6.12 tapflow.py is resolvable if needed
            workflow_dir=self.wf_dir,
            deliveries_dir=self.deliveries_dir,
            receipts_dir=self.receipts_dir,
            delivery_runs_dir=self.runs_dir,
            state_path=self.tmp / "pi_recheck_state.json",
            log_dir=self.log_dir,
        )
        self.pi_uploads = PiDeliveryUploadStore(
            self.deliveries_dir,
            self.receipts_dir,
            on_registered=self.qeditor.clear_recheck_state,
        )
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), DashboardHandler)
        self.server.auth_token = self.token  # type: ignore[attr-defined]
        self.server.remote_api = self.api  # type: ignore[attr-defined]
        self.server.general_uploads = self.general  # type: ignore[attr-defined]
        self.server.deliveries_dir = self.deliveries_dir  # type: ignore[attr-defined]
        self.server.receipts_dir = self.receipts_dir  # type: ignore[attr-defined]
        self.server.delivery_runs_dir = self.runs_dir  # type: ignore[attr-defined]
        self.server.project_root = self.tmp  # type: ignore[attr-defined]
        self.server.question_editor = self.qeditor  # type: ignore[attr-defined]
        self.server.pi_delivery_uploads = self.pi_uploads  # type: ignore[attr-defined]
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _req(self, method: str, path: str, body: bytes | dict | None = None) -> tuple[int, dict]:
        headers = {"Authorization": f"Bearer {self.token}"}
        data: bytes | None = None
        if isinstance(body, dict):
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif isinstance(body, (bytes, bytearray)):
            data = bytes(body)
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def _upload_pi_zip(self, zip_path: Path) -> tuple[int, dict]:
        raw = zip_path.read_bytes()
        st, init = self._req("POST", "/api/delivery/upload/init", {"filename": zip_path.name, "size": len(raw)})
        self.assertEqual(st, 200)
        uid = init["upload_id"]
        st2, _ = self._req("PUT", f"/api/delivery/upload/chunk/{uid}", raw)
        self.assertEqual(st2, 200)
        return self._req("POST", f"/api/delivery/upload/complete/{uid}", {})

    def test_video_id_extraction_no_collisions(self) -> None:
        self.assertEqual(extract_video_id("hardened_colleague_17_hardened_daily-027_out.zip"), "daily-027")
        self.assertEqual(extract_video_id("hardened_colleague_17_hardened_science-078_out.zip"), "science-078")
        self.assertEqual(extract_video_id("reviewer_日常生活_b163_082.zip"), "b163_082")
        self.assertEqual(extract_video_id("reviewer_日常生活_165.zip"), "165")
        # Should NOT extract MMDD date 1130 as video_id
        self.assertIsNone(extract_video_id("Daily Life_Quick and Easy Chicken Curry_1130.zip"))

        # Test tier-1 task map priority & tier-2 classic reviewer priority
        z1 = self.tmp / "hardened_huizong_20261129_hardened_blender_out.zip"
        with zipfile.ZipFile(z1, "w") as zf:
            zf.writestr("review/questions.json", json.dumps({"video_id": "blender_abc", "video_title": "Blender"}))
        vid, meta = resolve_inbox_video_id(z1, {"hardened_huizong_20261129_hardened_blender_out.zip": "blender_task_id"})
        self.assertEqual(vid, "blender_task_id")
        self.assertEqual(meta["video_title"], "Blender")

        vid2, _ = resolve_inbox_video_id(z1, {})
        self.assertEqual(vid2, "blender_abc")

    def test_strict_pi_delivery_upload_accept_and_reject(self) -> None:
        # 1) Valid package passes & creates receipt
        good_zip = make_pi_delivery_zip(self.tmp / "Daily Life_Demo Video 955_1130.zip", video_id="955")
        st, resp = self._upload_pi_zip(good_zip)
        self.assertEqual(st, 200, resp)
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["video_id"], "955")
        self.assertEqual(resp["paired_calls"], 1)
        self.assertTrue((self.deliveries_dir / good_zip.name).is_file())
        self.assertTrue((self.receipts_dir / "955_receipt.json").is_file())

        # 2) Reject missing *_VideoQA.zip
        bad1 = make_pi_delivery_zip(self.tmp / "bad1.zip", include_inner=False)
        st, resp = self._upload_pi_zip(bad1)
        self.assertEqual(st, 400)
        self.assertTrue(any("_VideoQA.zip" in e for e in resp.get("validation_errors", [])))
        self.assertFalse((self.deliveries_dir / bad1.name).is_file())

        # 3) Reject missing scores.xlsx
        bad2 = make_pi_delivery_zip(self.tmp / "bad2.zip", include_scores=False)
        st, resp = self._upload_pi_zip(bad2)
        self.assertEqual(st, 400)
        self.assertTrue(any("scores.xlsx" in e for e in resp.get("validation_errors", [])))

        # 4) Reject missing trajectories
        bad3 = make_pi_delivery_zip(self.tmp / "bad3.zip", include_trajectories=False)
        st, resp = self._upload_pi_zip(bad3)
        self.assertEqual(st, 400)
        self.assertTrue(any("轨迹" in e for e in resp.get("validation_errors", [])))

        # 5) Reject unpaired trajectory
        bad4 = make_pi_delivery_zip(self.tmp / "bad4.zip", unpaired_trajectory=True)
        st, resp = self._upload_pi_zip(bad4)
        self.assertEqual(st, 400)
        self.assertTrue(any("不成对" in e for e in resp.get("validation_errors", [])))

        # 6) Reject mismatched inner vs rollout questions.json
        bad5 = make_pi_delivery_zip(self.tmp / "bad5.zip", mismatch_q=True)
        st, resp = self._upload_pi_zip(bad5)
        self.assertEqual(st, 400)
        self.assertTrue(any("不一致" in e for e in resp.get("validation_errors", [])))

    def test_question_editor_updates_delivery_zip_and_inbox_and_triggers_recheck(self) -> None:
        # Upload valid delivery ZIP for video 956
        good_zip = make_pi_delivery_zip(self.tmp / "Daily Life_Demo Video 956_1130.zip", video_id="956", archive_key="demo_956")
        st, _ = self._upload_pi_zip(good_zip)
        self.assertEqual(st, 200)

        # Load questions via GET /api/video/956/questions
        st, qdata = self._req("GET", "/api/video/956/questions")
        self.assertEqual(st, 200, qdata)
        self.assertEqual(qdata["source_kind"], "delivery_zip")
        self.assertTrue(qdata["has_delivery_zip"])

        # Modify answer & save without recheck
        card = qdata["card"]
        card["questions"][0]["answer_text"] = "Extra virgin olive oil."
        st, sres = self._req("POST", "/api/video/956/questions", {"card": card, "recheck_pi": False, "note": "refine answer"})
        self.assertEqual(st, 200, sres)
        self.assertFalse(sres["recheck_triggered"])

        # Verify BOTH rollout/*/questions.json and inner *_VideoQA.zip questions.json match
        saved_zip = self.deliveries_dir / good_zip.name
        with zipfile.ZipFile(saved_zip, "r") as zf:
            outer_q = json.loads(zf.read("rollout/demo_956/questions.json").decode("utf-8"))
            with zipfile.ZipFile(io.BytesIO(zf.read("demo_956_VideoQA.zip")), "r") as izf:
                inner_q = json.loads(izf.read("questions.json").decode("utf-8"))
        self.assertEqual(outer_q["questions"][0]["answer_text"], "Extra virgin olive oil.")
        self.assertEqual(outer_q, inner_q)

        # Now save WITH recheck_pi=True (sync for deterministic test; fake mp4 will fail tapflow prepare cleanly and record state)
        card["questions"][0]["answer_text"] = "Cold-pressed olive oil."
        st, rres = self._req(
            "POST",
            "/api/video/956/questions",
            {"card": card, "recheck_pi": True, "note": "recheck after fix", "async": False},
        )
        self.assertEqual(st, 200, rres)
        self.assertTrue(rres["recheck_triggered"])
        self.assertIsNotNone(rres["recheck_state"])
        self.assertTrue((self.runs_dir / rres["recheck_state"]["run_id"] / "final.zip").is_file())

        # Also test editing an inbox-only ZIP (no delivery ZIP)
        inbox_zip = self.wf_dir / "inbox" / "reviewer_日常生活_999.zip"
        with zipfile.ZipFile(inbox_zip, "w") as zf:
            zf.writestr("review/video.mp4", b"FAKE_VIDEO" * 10)
            zf.writestr("review/questions.json", json.dumps({
                "video_id": "999",
                "video_title": "Inbox Only",
                "questions": [{"question_id": "Q01", "question_text": "Old?", "answer_text": "Old ans", "evidence": []}],
                "dialogues": [],
            }))
        st, iq = self._req("GET", "/api/video/999/questions")
        self.assertEqual(st, 200, iq)
        self.assertEqual(iq["source_kind"], "inbox_zip")
        self.assertFalse(iq["has_delivery_zip"])
        iq["card"]["questions"][0]["answer_text"] = "New ans"
        st, isave = self._req("POST", "/api/video/999/questions", {"card": iq["card"], "recheck_pi": False})
        self.assertEqual(st, 200, isave)
        with zipfile.ZipFile(inbox_zip, "r") as zf:
            updated_inbox_q = json.loads(zf.read("review/questions.json").decode("utf-8"))
        self.assertEqual(updated_inbox_q["questions"][0]["answer_text"], "New ans")

    def test_parallel_out_of_order_uploads_and_http11_keepalive(self) -> None:
        # 1) Verify HTTP/1.1 Keep-Alive reuses a single TCP connection across multiple requests
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            conn.request("GET", "/health")
            r1 = conn.getresponse()
            body1 = json.loads(r1.read().decode("utf-8"))
            self.assertEqual(r1.status, 200)
            self.assertEqual(r1.version, 11)
            self.assertTrue(body1.get("parallel_upload"))
            self.assertTrue(body1.get("http_keepalive"))
            sock_id_1 = id(conn.sock)
            self.assertIsNotNone(conn.sock)

            conn.request("GET", "/api/files/list", headers={"Authorization": f"Bearer {self.token}"})
            r2 = conn.getresponse()
            r2.read()
            self.assertEqual(r2.status, 200)
            self.assertEqual(id(conn.sock), sock_id_1)
        finally:
            conn.close()

        # 2) Parallel 4-way out-of-order upload on /api/files/upload/* with byte-identical SHA-256 check
        payload = os.urandom(3 * 1024 * 1024 + 137)  # ~3 MiB random binary
        expected_sha = hashlib.sha256(payload).hexdigest()
        st, init = self._req(
            "POST",
            "/api/files/upload/init",
            {"filename": "parallel_bin.dat", "size": len(payload), "parallel": True},
        )
        self.assertEqual(st, 200, init)
        self.assertTrue(init.get("parallel"))
        uid = init["upload_id"]

        chunk_sz = 512 * 1024
        slices = [(off, payload[off:off + chunk_sz]) for off in range(0, len(payload), chunk_sz)]
        # Reverse order + 4 threads to stress out-of-order parallel os.pwrite
        slices.reverse()

        def _send_slice(item: tuple[int, bytes]) -> int:
            off, buf = item
            code, _ = self._req("PUT", f"/api/files/upload/chunk/{uid}?offset={off}", buf)
            return code

        with ThreadPoolExecutor(max_workers=4) as ex:
            codes = list(ex.map(_send_slice, slices))
        self.assertTrue(all(c == 200 for c in codes), codes)

        st, done = self._req("POST", f"/api/files/upload/complete/{uid}", {})
        self.assertEqual(st, 200, done)
        self.assertEqual(done["sha256"], expected_sha)

        # 3) Parallel 4-way out-of-order upload on /api/delivery/upload/* (pi delivery ZIP)
        good_zip = make_pi_delivery_zip(self.tmp / "Daily Life_Parallel 960_1130.zip", video_id="960", archive_key="par_960")
        zraw = good_zip.read_bytes()
        st, init2 = self._req(
            "POST",
            "/api/delivery/upload/init",
            {"filename": good_zip.name, "size": len(zraw), "parallel": True},
        )
        self.assertEqual(st, 200, init2)
        uid2 = init2["upload_id"]
        zslices = [(off, zraw[off:off + 4096]) for off in range(0, len(zraw), 4096)]
        zslices.reverse()

        def _send_zslice(item: tuple[int, bytes]) -> int:
            off, buf = item
            code, _ = self._req("PUT", f"/api/delivery/upload/chunk/{uid2}?offset={off}", buf)
            return code

        with ThreadPoolExecutor(max_workers=4) as ex:
            zcodes = list(ex.map(_send_zslice, zslices))
        self.assertTrue(all(c == 200 for c in zcodes), zcodes)

        st, done2 = self._req("POST", f"/api/delivery/upload/complete/{uid2}", {})
        self.assertEqual(st, 200, done2)
        self.assertEqual(done2["video_id"], "960")

        # 4) Parallel upload missing a byte range must be rejected on complete
        st, init3 = self._req(
            "POST",
            "/api/upload/init",
            {"filename": "gap_test.zip", "size": 4096, "parallel": True},
        )
        self.assertEqual(st, 200, init3)
        uid3 = init3["upload_id"]
        st_a, _ = self._req("PUT", f"/api/upload/chunk/{uid3}?offset=0", b"A" * 1024)
        st_b, _ = self._req("PUT", f"/api/upload/chunk/{uid3}?offset=2048", b"B" * 2048)
        self.assertEqual(st_a, 200)
        self.assertEqual(st_b, 200)
        st_comp, comp_err = self._req("POST", f"/api/upload/complete/{uid3}", {})
        self.assertEqual(st_comp, 400)
        self.assertIn("未完整覆盖", comp_err.get("error", ""))

    def test_resumable_upload_status_ranges_and_static_vue_assets(self) -> None:
        # 1) Resumable status on /api/files/upload/status/<id>
        payload = os.urandom(2048)
        expected_sha = hashlib.sha256(payload).hexdigest()
        st, init = self._req(
            "POST",
            "/api/files/upload/init",
            {"filename": "resume_me.bin", "size": len(payload), "parallel": True},
        )
        self.assertEqual(st, 200)
        uid = init["upload_id"]

        # Upload second half first (out-of-order)
        st, _ = self._req("PUT", f"/api/files/upload/chunk/{uid}?offset=1024", payload[1024:])
        self.assertEqual(st, 200)

        # Query status -> must report received=1024 and ranges=[[1024, 2048]]
        st, st_data = self._req("GET", f"/api/files/upload/status/{uid}")
        self.assertEqual(st, 200, st_data)
        self.assertEqual(st_data["received"], 1024)
        self.assertEqual(st_data["ranges"], [[1024, 2048]])

        # Resume by sending only missing first half
        st, _ = self._req("PUT", f"/api/files/upload/chunk/{uid}?offset=0", payload[:1024])
        self.assertEqual(st, 200)
        st, st_data2 = self._req("GET", f"/api/files/upload/status/{uid}")
        self.assertEqual(st, 200)
        self.assertEqual(st_data2["ranges"], [[0, 2048]])

        st, done = self._req("POST", f"/api/files/upload/complete/{uid}", {})
        self.assertEqual(st, 200, done)
        self.assertEqual(done["sha256"], expected_sha)

        # 2) Resumable status on /api/delivery/upload/status/<id>
        good_zip = make_pi_delivery_zip(self.tmp / "Daily Life_Resume 961_1130.zip", video_id="961", archive_key="res_961")
        zraw = good_zip.read_bytes()
        half = len(zraw) // 2
        st, init2 = self._req(
            "POST",
            "/api/delivery/upload/init",
            {"filename": good_zip.name, "size": len(zraw), "parallel": True},
        )
        self.assertEqual(st, 200)
        uid2 = init2["upload_id"]
        st, _ = self._req("PUT", f"/api/delivery/upload/chunk/{uid2}?offset=0", zraw[:half])
        self.assertEqual(st, 200)
        st, dst = self._req("GET", f"/api/delivery/upload/status/{uid2}")
        self.assertEqual(st, 200, dst)
        self.assertEqual(dst["received"], half)
        self.assertEqual(dst["ranges"], [[0, half]])
        st, _ = self._req("PUT", f"/api/delivery/upload/chunk/{uid2}?offset={half}", zraw[half:])
        self.assertEqual(st, 200)
        st, done2 = self._req("POST", f"/api/delivery/upload/complete/{uid2}", {})
        self.assertEqual(st, 200, done2)
        self.assertEqual(done2["video_id"], "961")

        # 3) Static Vue 3 assets served cleanly with MIME type + traversal blocked
        for rel in (
            "styles.css",
            "app.js",
            "utils.js",
            "uploader.js",
            "vendor/vue.esm-browser.prod.js",
            "components/EvalConfigBar.js",
            "components/UploadModal.js",
            "components/DeliveryReviewPanel.js",
            "components/QuestionSidebar.js",
            "components/DetailDrawer.js",
        ):
            req = urllib.request.Request(f"{self.base_url}/static/{rel}")
            with urllib.request.urlopen(req, timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                self.assertGreater(len(resp.read()), 100)

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(f"{self.base_url}/static/..%2Fserver.py", timeout=10)
        self.assertIn(ctx.exception.code, (403, 404))

    def test_post_chunk_upload_and_4mib_timeout_config(self) -> None:
        # Verify server socket timeout >= 180s and frontend chunk size is 4 MiB with POST support
        self.assertGreaterEqual(DashboardHandler.timeout, 180)
        uploader_js = (Path(__file__).resolve().parent / "static" / "uploader.js").read_text(encoding="utf-8")
        self.assertIn("4 * 1024 * 1024", uploader_js)
        self.assertIn("sendChunkXhr(url, blob, offset, onChunkProgress, registerXhr, 'POST')", uploader_js)

        # 1) POST chunk upload on /api/delivery/upload/chunk/<id>
        good_zip = make_pi_delivery_zip(self.tmp / "Daily Life_PostChunk 962_1130.zip", video_id="962", archive_key="post_962")
        zraw = good_zip.read_bytes()
        half = len(zraw) // 2
        st, init = self._req(
            "POST",
            "/api/delivery/upload/init",
            {"filename": good_zip.name, "size": len(zraw), "parallel": True},
        )
        self.assertEqual(st, 200, init)
        uid = init["upload_id"]
        st, c1 = self._req("POST", f"/api/delivery/upload/chunk/{uid}?offset=0", zraw[:half])
        self.assertEqual(st, 200, c1)
        st, c2 = self._req("POST", f"/api/delivery/upload/chunk/{uid}?offset={half}", zraw[half:])
        self.assertEqual(st, 200, c2)
        st, done = self._req("POST", f"/api/delivery/upload/complete/{uid}", {})
        self.assertEqual(st, 200, done)
        self.assertEqual(done["video_id"], "962")

        # 2) POST chunk upload on /api/files/upload/chunk/<id>
        fbytes = b"cross-border post chunk payload" * 100
        st, finit = self._req("POST", "/api/files/upload/init", {"filename": "post_note.txt", "size": len(fbytes)})
        self.assertEqual(st, 200)
        fuid = finit["upload_id"]
        st, _ = self._req("POST", f"/api/files/upload/chunk/{fuid}?offset=0", fbytes)
        self.assertEqual(st, 200)
        st, fdone = self._req("POST", f"/api/files/upload/complete/{fuid}", {})
        self.assertEqual(st, 200, fdone)
        self.assertEqual(fdone["saved_name"], "post_note.txt")

    def test_soft_delete_video_package_and_general_file_to_trash(self) -> None:
        # Prepare a full test package across inbox, jobs, results, delivery_runs, deliveries, receipts, and DB
        vid = "965"
        inbox_zip = self.wf_dir / "inbox" / "reviewer_日常生活_965.zip"
        inbox_zip.write_bytes(b"FAKE_INBOX_ZIP_965")

        job_dir = self.wf_dir / "jobs" / "20261130_160000_000001_aaaaaaaa"
        job_dir.mkdir(parents=True)
        (job_dir / "job.json").write_text(
            json.dumps({"id": job_dir.name, "input_filename": inbox_zip.name, "state": "result_pass"}),
            encoding="utf-8",
        )

        res_zip = self.wf_dir / "results" / f"965_{job_dir.name}_results.zip"
        with zipfile.ZipFile(res_zip, "w") as zf:
            zf.writestr("evaluation.json", json.dumps({"video_id": vid, "status": "pass"}))

        run_dir = self.runs_dir / "965_v63"
        (run_dir / "work").mkdir(parents=True)
        (run_dir / "work" / "inventory.json").write_text(
            json.dumps({"submission": {"video_id": vid, "video_title": "Trash Test 965"}}),
            encoding="utf-8",
        )

        deliv_zip = make_pi_delivery_zip(self.deliveries_dir / "Daily Life_Trash Test 965_1130.zip", video_id=vid, archive_key="trash_965")
        receipt = self.receipts_dir / "965_receipt.json"
        receipt.write_text(
            json.dumps({"video_id": vid, "video_title": "Trash Test 965", "output": str(deliv_zip)}),
            encoding="utf-8",
        )

        # Insert a queued task in remote_jobs.db for vid 965
        task, _ = self.api.store.enqueue_start(
            target=str(inbox_zip),
            sha256="a" * 64,
            video_id=vid,
            original_filename=inbox_zip.name,
            saved_filename=inbox_zip.name,
            batch_tag="trash_test_batch",
        )

        # 1) Active running guard: mark task running with current live PID -> must refuse with 409!
        self.api.store.update_task(int(task["id"]), status="running", pid=os.getpid())
        st, blocked = self._req("POST", f"/api/video/{vid}/trash", {"reason": "test guard"})
        self.assertEqual(st, 409, blocked)
        self.assertTrue(inbox_zip.is_file())
        self.assertTrue(deliv_zip.is_file())

        # 2) Mark task queued (not running) -> soft-delete must succeed and move all artifacts to .trash/
        self.api.store.update_task(int(task["id"]), status="queued", pid=None)
        st, trashed = self._req("POST", f"/api/video/{vid}/trash", {"reason": "unit test soft delete"})
        self.assertEqual(st, 200, trashed)
        self.assertTrue(trashed["ok"])
        self.assertGreaterEqual(trashed["moved_count"], 6)
        self.assertEqual(trashed["tasks_hidden"], 1)

        # Original paths are gone from active workspace
        self.assertFalse(inbox_zip.exists())
        self.assertFalse(job_dir.exists())
        self.assertFalse(res_zip.exists())
        self.assertFalse(run_dir.exists())
        self.assertFalse(deliv_zip.exists())
        self.assertFalse(receipt.exists())

        # Actual files and manifest exist intact inside .trash/
        trash_dir = Path(trashed["trash_dir"])
        manifest_path = Path(trashed["manifest_path"])
        self.assertTrue(trash_dir.is_dir())
        self.assertTrue(manifest_path.is_file())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["video_id"], vid)
        self.assertEqual(len(manifest["moved_items"]), trashed["moved_count"])
        for m in manifest["moved_items"]:
            self.assertTrue(Path(m["trash_path"]).exists())

        # Task is marked deleted in DB and hidden from /api/jobs
        st, jobs_res = self._req("GET", "/api/jobs?batch_tag=trash_test_batch")
        self.assertEqual(st, 200)
        self.assertEqual(jobs_res["count"], 0)

        # 3) Soft-delete a general file + reject path traversal
        gfile = self.general.target_dir / "removable.txt"
        gfile.parent.mkdir(parents=True, exist_ok=True)
        gfile.write_text("move me to trash", encoding="utf-8")
        st, gtr = self._req("POST", "/api/files/trash/removable.txt", {"reason": "cleanup"})
        self.assertEqual(st, 200, gtr)
        self.assertFalse(gfile.exists())
        self.assertTrue(Path(gtr["moved_item"]["trash_path"]).is_file())
        self.assertTrue(Path(gtr["manifest_path"]).is_file())

        st, bad = self._req("POST", "/api/files/trash/..%2Fremote_jobs.db", {})
        self.assertEqual(st, 400, bad)

    def test_delivery_review_multi_model_coverage_and_legacy_compat(self) -> None:
        from dashboard.delivery_review import inspect_delivery_summary, load_delivery_review

        # 1) Legacy single-model/single-round package -> still compliant, advisory meets_new_multi_model_rule=False
        legacy_zip = make_pi_delivery_zip(self.tmp / "Daily Life_Legacy 970_1130.zip", video_id="970", archive_key="leg_970")
        leg = load_delivery_review(legacy_zip)
        self.assertTrue(leg["compliance"]["compliant"])
        mc_leg = leg["compliance"]["model_coverage"]
        self.assertFalse(mc_leg["has_opus_two_rounds"])
        self.assertFalse(mc_leg["has_gemini_two_rounds"])
        self.assertFalse(mc_leg["meets_new_multi_model_rule"])
        self.assertTrue(any("claude-opus-5-5" in x for x in mc_leg["missing_requirements"]))
        self.assertTrue(any("gemini-4-neon" in x for x in mc_leg["missing_requirements"]))

        # 2) New multi-model package (claude-opus-5-5 + gemini-4-neon, 2 rounds each) -> meets_new_multi_model_rule=True
        multi_zip = self.tmp / "Daily Life_Multi 971_1130.zip"
        wb = openpyxl.Workbook()
        ws_sum = wb.active
        ws_sum.title = "汇总"
        ws_sum.append(["模型", "轮次", "应评数", "答对数", "已评数", "正确率", "是否全对", "下一步动作"])
        ws_det = wb.create_sheet("逐题结果")
        for _ in range(5):
            ws_det.append([])
        ws_det.append(["模型", "轮次", "题号", "判定", "得分", "证据评价", "判分理由"])
        for model in ("claude-opus-5-5", "gemini-4-neon"):
            for rnd in ("round-01", "round-02"):
                ws_det.append([model, rnd, "Q01", "错误", 0, "不支持", "回答错误"])
        buf = io.BytesIO()
        wb.save(buf)
        with zipfile.ZipFile(multi_zip, "w") as zf:
            zf.writestr("rollout/mul_971/scores.xlsx", buf.getvalue())
            zf.writestr("rollout/mul_971/questions.json", json.dumps({"video_id": "971", "video_title": "Multi 971", "questions": [{"question_id": "Q01", "question_text": "Q?", "answer_text": "A"}]}))
            for model in ("claude-opus-5-5", "gemini-4-neon"):
                for rnd in ("round-01", "round-02"):
                    zf.writestr(f"rollout/mul_971/{model}/{rnd}/Q01.request.json", json.dumps({"model": model}))
                    zf.writestr(f"rollout/mul_971/{model}/{rnd}/Q01.response.json", json.dumps({"model": model}))

        mul = load_delivery_review(multi_zip)
        self.assertTrue(mul["compliance"]["compliant"])
        mc_mul = mul["compliance"]["model_coverage"]
        self.assertTrue(mc_mul["has_opus_two_rounds"])
        self.assertTrue(mc_mul["has_gemini_two_rounds"])
        self.assertEqual(mc_mul["gemini_models_with_two_rounds"], ["gemini-4-neon"])
        self.assertTrue(mc_mul["meets_new_multi_model_rule"])
        self.assertEqual(mc_mul["missing_requirements"], [])
        summ = inspect_delivery_summary(multi_zip)
        self.assertIsNotNone(summ)
        self.assertTrue(summ["meets_new_multi_model_rule"])
        self.assertEqual(set(summ["models_with_two_rounds"]), {"claude-opus-5-5", "gemini-4-neon"})

    def test_eval_config_cli_preview_and_queue_pause_resume(self) -> None:
        # 1) GET /api/eval-config returns catalog, cli_preview, queue_counts
        st, cfg = self._req("GET", "/api/eval-config")
        self.assertEqual(st, 200, cfg)
        self.assertTrue(cfg["ok"])
        self.assertEqual(len(cfg["catalog"]), 4)
        self.assertIn("--models", cfg["cli_preview"])
        self.assertIn("queue_counts", cfg)

        # 2) POST /api/eval-config persists chosen models & rounds, updates skipped_models & cli_preview
        st, bad_empty = self._req("POST", "/api/eval-config", {"models": [], "rounds": 2})
        self.assertEqual(st, 400, bad_empty)
        st, bad_rnd = self._req("POST", "/api/eval-config", {"models": ["claude-opus-5-5"], "rounds": 9})
        self.assertEqual(st, 400, bad_rnd)

        st, saved = self._req("POST", "/api/eval-config", {"models": ["claude-opus-5-5"], "rounds": 1, "gemini_fps": 0.25})
        self.assertEqual(st, 200, saved)
        self.assertEqual(saved["models"], ["claude-opus-5-5"])
        self.assertEqual(saved["rounds"], 1)
        self.assertEqual(saved["gemini_fps"], 0.25)
        self.assertEqual(saved["skipped_models"], ["gemini-4-neon", "gemini-4-argon", "gemini-4-carbon"])
        self.assertIn("--models claude-opus-5-5 --rounds 1 --gemini-fps 0.25", saved["cli_preview"])

        # 3) Queue pause & resume apply explicit model config onto tasks without losing skipped metadata
        inbox_zip = self.wf_dir / "inbox" / "reviewer_日常生活_980.zip"
        inbox_zip.write_bytes(b"FAKE_ZIP_980")
        task, _ = self.api.store.enqueue_start(
            target=str(inbox_zip),
            sha256="b" * 64,
            video_id="980",
            original_filename=inbox_zip.name,
            saved_filename=inbox_zip.name,
            batch_tag="cfg_test_batch",
        )
        self.assertEqual(task["status"], "queued")

        st, paused_res = self._req("POST", "/api/queue/pause", {})
        self.assertEqual(st, 200, paused_res)
        self.assertGreaterEqual(paused_res["affected"], 1)
        self.assertEqual(self.api.store.get_task(int(task["id"]))["status"], "paused")

        # Overview exposes queue_counts, eval_config, and 4-model matrix with paused status
        st, ov = self._req("GET", "/api/overview")
        self.assertEqual(st, 200)
        self.assertGreaterEqual(ov["queue_counts"]["paused"], 1)
        self.assertEqual(ov["eval_config"]["models"], ["claude-opus-5-5"])
        v980 = next((v for v in ov["videos"] if v["video_id"] == "980"), None)
        self.assertIsNotNone(v980)
        self.assertEqual(v980["overall"], "paused")
        self.assertEqual(len(v980["model_matrix"]), 4)
        by_m = {m["model"]: m for m in v980["model_matrix"]}
        self.assertTrue(by_m["claude-opus-5-5"]["invoked"])
        self.assertFalse(by_m["gemini-4-neon"]["invoked"])
        self.assertEqual(by_m["gemini-4-neon"]["state"], "skipped")

        # Resume paused tasks with new 2-model config -> stamps eval_models, eval_rounds, cli_command
        st, resumed_res = self._req(
            "POST",
            "/api/queue/resume",
            {"models": ["gemini-4-neon", "claude-opus-5-5"], "rounds": 2, "gemini_fps": 0.25, "apply_current_config": True},
        )
        self.assertEqual(st, 200, resumed_res)
        self.assertGreaterEqual(resumed_res["affected"], 1)
        t_after = self.api.store.get_task(int(task["id"]))
        self.assertEqual(t_after["status"], "queued")
        self.assertEqual(t_after["eval_models"], ["gemini-4-neon", "claude-opus-5-5"])
        self.assertEqual(t_after["eval_rounds"], 2)
        self.assertEqual(t_after["eval_gemini_fps"], 0.25)
        self.assertIn("--models gemini-4-neon,claude-opus-5-5 --rounds 2 --gemini-fps 0.25", t_after["cli_command"])

        # 4) Adaptive 'auto' gemini_fps persists through eval-config, SQLite store, and CLI preview
        st, bad_fps = self._req("POST", "/api/eval-config", {"models": ["gemini-4-neon"], "rounds": 2, "gemini_fps": "invalid"})
        self.assertEqual(st, 400, bad_fps)

        st, saved_auto = self._req(
            "POST",
            "/api/eval-config",
            {"models": ["gemini-4-neon", "claude-opus-5-5"], "rounds": 2, "gemini_fps": "auto"},
        )
        self.assertEqual(st, 200, saved_auto)
        self.assertEqual(saved_auto["gemini_fps"], "auto")
        self.assertIn("--gemini-fps auto", saved_auto["cli_preview"])

        st, _ = self._req("POST", "/api/queue/pause", {})
        self.assertEqual(st, 200)
        st, resumed_auto = self._req(
            "POST",
            "/api/queue/resume",
            {"models": ["gemini-4-neon", "claude-opus-5-5"], "rounds": 2, "gemini_fps": "auto", "apply_current_config": True},
        )
        self.assertEqual(st, 200, resumed_auto)
        self.assertEqual(resumed_auto["applied_gemini_fps"], "auto")
        self.assertIn("--gemini-fps auto", resumed_auto["cli_preview"])
        t_auto = self.api.store.get_task(int(task["id"]))
        self.assertEqual(t_auto["eval_gemini_fps"], "auto")
        self.assertIn("--gemini-fps auto", t_auto["cli_command"])

    def test_retry_failed_video_resume_reprepare_and_difficulty_fail_guard(self) -> None:
        from dashboard.server import build_video_retry_info

        # 1) Unit check: partial/error model -> can_retry=True (resume_retry); normal 12/12 difficulty fail -> can_retry=False
        ri_err = build_video_retry_info(
            job={"job_id": "20261130_100000_000001_aaaaaaaa", "state": "partial", "has_plan": True, "error_calls": 2},
            res=None,
            task_info={"status": "failed"},
            inbox=None,
            model_matrix=[
                {"model": "gemini-4-neon", "short": "NEON", "invoked": True, "state": "error", "rounds_done": 0, "rounds_target": 2, "rounds": [{"round": 1, "error": 2}]},
                {"model": "claude-opus-5-5", "short": "OPUS 5.5", "invoked": True, "state": "passed", "rounds_done": 2, "rounds_target": 2, "rounds": [{"round": 1, "error": 0}, {"round": 2, "error": 0}]},
            ],
            is_running=False,
        )
        self.assertTrue(ri_err["can_retry"])
        self.assertEqual(ri_err["mode"], "resume_retry")
        self.assertEqual(ri_err["retryable_models"], ["gemini-4-neon"])

        ri_diff_fail = build_video_retry_info(
            job={"job_id": "20261130_100001_000002_bbbbbbbb", "state": "result_fail", "has_plan": True, "error_calls": 0},
            res={"status": "fail"},
            task_info={"status": "completed"},
            inbox=None,
            model_matrix=[
                {"model": "claude-opus-5-5", "short": "OPUS 5.5", "invoked": True, "state": "failed", "rounds_done": 2, "rounds_target": 2, "rounds": [{"round": 1, "error": 0}, {"round": 2, "error": 0}]},
            ],
            is_running=False,
        )
        self.assertFalse(ri_diff_fail["can_retry"])
        self.assertTrue(ri_diff_fail["is_normal_difficulty_fail"])

        # 2) HTTP POST /api/video/<vid>/retry on job with complete plan -> enqueues resume --retry-failures for single model, idempotent on 2nd call
        wf1 = "20261130_110000_000001_11111111"
        jdir1 = self.wf_dir / "jobs" / wf1
        (jdir1 / "run").mkdir(parents=True)
        (jdir1 / "run" / "run.json").write_text(json.dumps({"result_dir": "results/985"}), encoding="utf-8")
        (jdir1 / "job.json").write_text(
            json.dumps({"id": wf1, "input_sha256": "1" * 64, "input_filename": "demo_985.zip", "state": "partial"}),
            encoding="utf-8",
        )
        t1, _ = self.api.store.enqueue_start(
            target=str(self.wf_dir / "inbox" / "demo_985.zip"),
            sha256="1" * 64,
            video_id="985",
            original_filename="demo_985.zip",
            saved_filename="demo_985.zip",
            batch_tag="retry_unit",
        )
        self.api.store.update_task(int(t1["id"]), status="failed", workflow_job_id=wf1)

        st, r1 = self._req("POST", "/api/video/985/retry", {"models": ["gemini-4-neon"]})
        self.assertEqual(st, 200, r1)
        self.assertEqual(r1["mode"], "resume_retry")
        self.assertEqual(r1["status"], "queued")
        self.assertEqual(r1["models"], ["gemini-4-neon"])

        # 2nd retry while already queued must be idempotent (already_active=True)
        st, r1_dup = self._req("POST", "/api/video/985/retry", {"models": ["gemini-4-neon"]})
        self.assertEqual(st, 200, r1_dup)
        self.assertTrue(r1_dup.get("already_active"))

        # 3) HTTP POST /api/video/<vid>/retry on preflight-failed job (partial run/ without run.json) -> archives partial run/ and enqueues resume
        wf2 = "20261130_110002_000002_22222222"
        jdir2 = self.wf_dir / "jobs" / wf2
        (jdir2 / "run" / "media").mkdir(parents=True)
        (jdir2 / "run" / "media" / "partial.mp4").write_bytes(b"PARTIAL")
        (jdir2 / "job.json").write_text(
            json.dumps({"id": wf2, "input_sha256": "2" * 64, "input_filename": "demo_986.zip", "state": "blocked", "error": "SSIM < 0.93"}),
            encoding="utf-8",
        )
        t2, _ = self.api.store.enqueue_start(
            target=str(self.wf_dir / "inbox" / "demo_986.zip"),
            sha256="2" * 64,
            video_id="986",
            original_filename="demo_986.zip",
            saved_filename="demo_986.zip",
            batch_tag="retry_unit",
        )
        self.api.store.update_task(int(t2["id"]), status="failed", workflow_job_id=wf2)

        st, r2 = self._req("POST", "/api/video/986/retry", {})
        self.assertEqual(st, 200, r2)
        self.assertEqual(r2["mode"], "reprepare_resume")
        self.assertTrue(r2["archived_partial_run"].startswith("run.partial_retry_"))
        self.assertFalse((jdir2 / "run").exists())
        self.assertTrue((jdir2 / r2["archived_partial_run"] / "media" / "partial.mp4").is_file())
        j2_after = json.loads((jdir2 / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(j2_after["state"], "received")

    def test_delivery_zip_model_matrix_and_drive_sync_mismatch(self) -> None:
        from dashboard.delivery_review import inspect_delivery_summary

        good_zip = make_pi_delivery_zip(self.tmp / "reviewer_demo_020_cloud.zip", video_id="020", archive_key="020")
        audit = inspect_delivery_summary(good_zip)
        self.assertIsNotNone(audit)
        assert audit is not None
        self.assertIn("gemini-4-argon", audit["model_rounds"])

        matrix, meta = build_video_model_matrix(
            None,
            None,
            None,
            {"models": ["gemini-4-neon", "claude-opus-5-5"], "rounds": 2},
            delivery_audit=audit,
        )
        self.assertTrue(meta["from_delivery_zip"])
        self.assertFalse(meta["inherited_global"])
        by_m = {m["model"]: m for m in matrix}
        self.assertTrue(by_m["gemini-4-argon"]["invoked"])
        self.assertEqual(by_m["gemini-4-argon"]["source"], "delivery_zip")
        self.assertEqual(by_m["gemini-4-argon"]["total_correct"], 1)
        self.assertFalse(by_m["gemini-4-neon"]["invoked"])
        self.assertEqual(by_m["gemini-4-neon"]["state"], "skipped")
        self.assertIn("交付包未包含", by_m["gemini-4-neon"]["state_label"])

        # Drive sync: fuzzy title match with different size + pending local items must NOT be synced
        local_d = {"output_name": "reviewer_demo_020_cloud.zip", "zip_path": str(good_zip), "size": 22_000_000}
        drive_other = {"name": "Tech & Science_Demo_1130.zip", "size": 24_000_000}
        sync_bad = classify_drive_sync(
            local_d,
            {"zip_name": local_d["output_name"], "zip_size": 22_000_000, "pending_count": 22},
            drive_other,
            "title_fuzzy",
        )
        self.assertEqual(sync_bad["state"], "version_mismatch")
        self.assertFalse(sync_bad["synced"])

        # Exact name + same size + 0 pending must be synced
        drive_exact = {"name": "reviewer_demo_020_cloud.zip", "size": 22_000_000}
        sync_ok = classify_drive_sync(
            local_d,
            {"zip_name": local_d["output_name"], "zip_size": 22_000_000, "pending_count": 0},
            drive_exact,
            "exact_name",
        )
        self.assertEqual(sync_ok["state"], "synced")
        self.assertTrue(sync_ok["synced"])

    def test_scores_save_injects_ooxml_formula_cache_and_repairs_broken_str_cell(self) -> None:
        import xml.etree.ElementTree as ET
        from dashboard.delivery_review import _OOXML_MAIN_NS

        # Build a realistic scores.xlsx with full 8-column 汇总 sheet + broken <v>否</v> missing t="str"
        wb = openpyxl.Workbook()
        ws_sum = wb.active
        ws_sum.title = "汇总"
        ws_sum.cell(6, 1, "模型")
        ws_sum.cell(6, 2, "轮次")
        ws_sum.cell(6, 3, "应评作答项")
        ws_sum.cell(6, 4, "正确项数")
        ws_sum.cell(6, 5, "已评分项数")
        ws_sum.cell(6, 6, "逐题正确率")
        ws_sum.cell(6, 7, "整轮全对")
        ws_sum.cell(6, 8, "下一步")
        ws_sum.cell(7, 1, "claude-opus-5-5")
        ws_sum.cell(7, 2, "round-01")
        ws_sum.cell(7, 3, 2)
        ws_sum.cell(7, 4, "=COUNTIFS('逐题结果'!$A$7:$A$8,A7,'逐题结果'!$B$7:$B$8,B7,'逐题结果'!$E$7:$E$8,1)")
        ws_sum.cell(7, 5, '=COUNTIFS(\'逐题结果\'!$A$7:$A$8,A7,\'逐题结果\'!$B$7:$B$8,B7,\'逐题结果\'!$E$7:$E$8,"<>")')
        ws_sum.cell(7, 6, '=IF(E7=0,"",D7/E7)')
        ws_sum.cell(7, 7, '=IF(E7<>C7,"待评完",IF(D7=C7,"是","否"))')
        ws_sum.cell(7, 8, "继续下一轮")

        ws_det = wb.create_sheet("逐题结果")
        for ci, h in enumerate(["模型", "轮次", "题号", "判定", "得分", "证据评价", "判分理由"], 1):
            ws_det.cell(6, ci, h)
        ws_det.cell(7, 1, "claude-opus-5-5")
        ws_det.cell(7, 2, "round-01")
        ws_det.cell(7, 3, "Q01")
        ws_det.cell(7, 4, "正确")
        ws_det.cell(7, 5, 1)
        ws_det.cell(7, 6, "待评价")
        ws_det.cell(7, 7, "Good answer")

        ws_det.cell(8, 1, "claude-opus-5-5")
        ws_det.cell(8, 2, "round-01")
        ws_det.cell(8, 3, "Q02")
        ws_det.cell(8, 4, "错误")
        ws_det.cell(8, 5, 0)
        ws_det.cell(8, 6, "待评价")
        ws_det.cell(8, 7, "Missed detail")

        raw_buf = io.BytesIO()
        wb.save(raw_buf)
        # Deliberately corrupt G7 with untyped <v>否</v> (reproducing #020's openpyxl data_only crash)
        corrupt_buf = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(raw_buf.getvalue()), "r") as zin, zipfile.ZipFile(corrupt_buf, "w") as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "xl/worksheets/sheet1.xml":
                    root = ET.fromstring(data)
                    for cell in root.findall(f".//{{{_OOXML_MAIN_NS}}}c"):
                        if cell.attrib.get("r") == "G7":
                            cell.attrib.pop("t", None)
                            old_v = cell.find(f"{{{_OOXML_MAIN_NS}}}v")
                            if old_v is not None:
                                cell.remove(old_v)
                            v = ET.SubElement(cell, f"{{{_OOXML_MAIN_NS}}}v")
                            v.text = "否"
                    data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
                zout.writestr(item, data)

        # Confirm the corrupted workbook really crashes openpyxl(data_only=True)
        with self.assertRaises(ValueError):
            wb_bad = openpyxl.load_workbook(io.BytesIO(corrupt_buf.getvalue()), read_only=True, data_only=True)
            list(wb_bad["汇总"].iter_rows(values_only=True))

        # Package into a non-standard delivery ZIP with stray qc file
        card = {
            "video_id": "020",
            "video_category": "Tech & Science",
            "video_title": "Importing Excel conditional format",
            "video_file": "video.mp4",
            "duration_sec": 360.0,
            "questions": [
                {"question_id": "Q01", "question_text": "Q1?", "answer_text": "A1"},
                {"question_id": "Q02", "question_text": "Q2?", "answer_text": "A2"},
            ],
            "dialogues": [],
        }
        q_bytes = json.dumps(card, ensure_ascii=False, indent=2).encode("utf-8")
        inner_buf = io.BytesIO()
        with zipfile.ZipFile(inner_buf, "w") as izf:
            izf.writestr("video.mp4", b"FAKE_MP4_BYTES_020" * 40, compress_type=zipfile.ZIP_STORED)
            izf.writestr("questions.json", q_bytes, compress_type=zipfile.ZIP_DEFLATED)
        inner_bytes = inner_buf.getvalue()
        inner_sha = hashlib.sha256(inner_bytes).hexdigest()

        zp = self.deliveries_dir / "reviewer_表演1_020_cloud.zip"
        with zipfile.ZipFile(zp, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("020_VideoQA.zip", inner_bytes)
            zf.writestr("rollout/020/questions.json", q_bytes)
            zf.writestr("rollout/020/scores.xlsx", corrupt_buf.getvalue())
            zf.writestr("rollout/020/qc/qc-result.json", json.dumps({"outcome": "passed"}))
            zf.writestr("rollout/020/claude-opus-5-5/round-01/Q01.request.json", json.dumps({"model": "claude-opus-5-5"}))
            zf.writestr("rollout/020/claude-opus-5-5/round-01/Q01.response.json", json.dumps({"model": "claude-opus-5-5"}))
        (self.receipts_dir / "020_receipt.json").write_text(
            json.dumps({"video_id": "020", "output": str(zp)}), encoding="utf-8"
        )

        # 1) GET /api/delivery/020 detects broken cache, non-standard name, extra member, and 2 pending items
        st, rev = self._req("GET", "/api/delivery/020")
        self.assertEqual(st, 200, rev)
        self.assertEqual(rev["compliance"]["pending_count"], 2)
        self.assertFalse(rev["audit"]["scores_cache_ok"])
        self.assertFalse(rev["audit"]["is_standard_name"])
        self.assertTrue(rev["audit"]["standard_zip_name"].startswith("Tech & Science_Importing Excel conditional format_"))
        self.assertEqual(rev["audit"]["extra_members"], ["rollout/020/qc/qc-result.json"])

        # 2) POST /api/delivery/020/scores updates evidence & automatically injects valid OOXML <v> cache
        st, saved = self._req(
            "POST",
            "/api/delivery/020/scores",
            {
                "updates": [
                    {"row_index": 7, "evidence": "充分"},
                    {"row_index": 8, "evidence": "未提供"},
                ]
            },
        )
        self.assertEqual(st, 200, saved)
        self.assertTrue(saved["compliance"]["compliant"])
        self.assertTrue(saved["audit"]["scores_cache_ok"])

        # Verify BOTH data_only=False (live formulas) AND data_only=True (exact cached numbers & t="str" string)
        with zipfile.ZipFile(zp, "r") as zf:
            xbytes = zf.read("rollout/020/scores.xlsx")
            self.assertEqual(hashlib.sha256(zf.read("020_VideoQA.zip")).hexdigest(), inner_sha)
        wb_f = openpyxl.load_workbook(io.BytesIO(xbytes), data_only=False)
        self.assertTrue(str(wb_f["汇总"]["D7"].value).startswith("=COUNTIFS("))
        self.assertTrue(str(wb_f["汇总"]["G7"].value).startswith("=IF("))
        wb_v = openpyxl.load_workbook(io.BytesIO(xbytes), data_only=True)
        self.assertEqual(wb_v["汇总"]["D7"].value, 1)
        self.assertEqual(wb_v["汇总"]["E7"].value, 2)
        self.assertAlmostEqual(wb_v["汇总"]["F7"].value, 0.5, places=4)
        self.assertEqual(wb_v["汇总"]["G7"].value, "否")
        self.assertEqual(wb_v["逐题结果"]["F7"].value, "充分")
        self.assertEqual(wb_v["逐题结果"]["F8"].value, "未提供")

        # 3) Mock scripts/upload_delivery_gdrive.sh and test one-click pack & upload to Google Drive
        scripts_dir = self.tmp / "scripts"
        scripts_dir.mkdir(parents=True, exist_ok=True)
        uploaded_log = self.tmp / "uploaded_args.txt"
        mock_sh = scripts_dir / "upload_delivery_gdrive.sh"
        mock_sh.write_text(
            "#!/usr/bin/env bash\n"
            f'printf "%s\\n" "$@" > "{uploaded_log}"\n'
            'echo "Drive link (mock): https://drive.google.com/file/d/MOCKID123/view"\n'
            'echo "Drive folder link (VQA交付): https://drive.google.com/drive/folders/MOCKFOLDER"\n',
            encoding="utf-8",
        )
        mock_sh.chmod(0o755)

        st, up = self._req(
            "POST",
            "/api/delivery/020/upload-gdrive",
            {"notify_feishu": False, "auto_package": True, "standardize_name": True, "clean_extra_members": True},
        )
        self.assertEqual(st, 200, up)
        self.assertTrue(up["ok"])
        self.assertTrue(up["renamed"])
        self.assertEqual(up["original_zip_name"], "reviewer_表演1_020_cloud.zip")
        self.assertTrue(up["zip_name"].startswith("Tech & Science_Importing Excel conditional format_"))
        self.assertEqual(up["cleaned_members"], ["rollout/020/qc/qc-result.json"])
        self.assertEqual(up["drive_link"], "https://drive.google.com/file/d/MOCKID123/view")
        self.assertTrue(up["audit"]["audit_ready"])

        # Old non-standard file replaced by standard file, extra qc archived, inner ZIP SHA-256 unchanged, receipt synced
        std_path = self.deliveries_dir / up["zip_name"]
        self.assertTrue(std_path.is_file())
        self.assertFalse(zp.exists())
        self.assertTrue((self.receipts_dir / "020_qc" / "qc-result.json").is_file())
        with zipfile.ZipFile(std_path, "r") as zf:
            self.assertNotIn("rollout/020/qc/qc-result.json", zf.namelist())
            self.assertEqual(hashlib.sha256(zf.read("020_VideoQA.zip")).hexdigest(), inner_sha)
        receipt = json.loads((self.receipts_dir / "020_receipt.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["status"], "正式交付")
        self.assertEqual(Path(receipt["output"]).name, up["zip_name"])
        self.assertIn(str(std_path), uploaded_log.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
