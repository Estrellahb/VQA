"""Offline unit tests for feishu_bridge."""
from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import zipfile

from feishu_bridge.bot import FeishuWorkflowBridge, parse_command_text
from feishu_bridge.config import BridgeConfig
from feishu_bridge.intake import (
    inspect_reviewer_zip,
    redact_secrets,
    resolve_target_path,
    sanitize_filename,
    sha256_file,
)
from feishu_bridge.state import BridgeState


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _valid_vqa_zip_bytes(video_id: str = "168", with_qc: bool = False) -> bytes:
    prefix = f"reviewer_{video_id}"
    entries = {
        f"{prefix}/video.mp4": b"fake-mp4-data",
        f"{prefix}/questions.bilingual.json": json.dumps({"video_id": video_id, "questions": []}).encode("utf-8"),
        f"{prefix}/questions.json": json.dumps({"video_id": video_id, "questions": []}).encode("utf-8"),
        f"{prefix}/audit.production.json": json.dumps({"ok": True}).encode("utf-8"),
    }
    if with_qc:
        entries[f"{prefix}/qc-report.md"] = b"# QC OK\n"
    return _make_zip_bytes(entries)


class _FakeResp:
    def __init__(self, ok: bool = True, data: bytes | None = None, code: int = 0, msg: str = "ok"):
        self._ok = ok
        self.code = code
        self.msg = msg
        self.file = io.BytesIO(data) if data is not None else None

    def success(self) -> bool:
        return self._ok


class _FakeApiClient:
    def __init__(self, payloads: dict[str, bytes]):
        self.payloads = payloads
        self.replies: list[tuple[str, str, str]] = []

        outer = self

        class _MessageResource:
            def get(self, req):
                data = outer.payloads.get(req.file_key)
                if data is None:
                    return _FakeResp(ok=False, code=234037, msg="file size exceeds limit")
                return _FakeResp(ok=True, data=data)

        class _Message:
            def reply(self, req):
                body = req.request_body
                outer.replies.append((req.message_id, body.msg_type, body.content))
                return _FakeResp(ok=True)

        self.im = SimpleNamespace(
            v1=SimpleNamespace(
                message_resource=_MessageResource(),
                message=_Message(),
            )
        )


class _FakeQueue:
    def __init__(self, state: BridgeState):
        self.state = state
        self.enqueued: list[tuple[str, str]] = []

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def active_count(self) -> int:
        return 0

    def enqueue_start(self, zip_path: Path, **kwargs):
        task, created = self.state.enqueue_task("start", str(zip_path), **kwargs)
        if created:
            self.enqueued.append(("start", str(zip_path)))
        return task, created, 1

    def enqueue_resume(self, job_id: str, **kwargs):
        task, created = self.state.enqueue_task("resume", job_id, job_id=job_id, **kwargs)
        if created:
            self.enqueued.append(("resume", job_id))
        return task, created, 1


class BridgeUnitTests(unittest.TestCase):
    def _make_cfg(self, root: Path, *, auto_run: bool = True) -> BridgeConfig:
        wf = root / "VideoQA_Validation_Workflow"
        return BridgeConfig(
            project_root=root,
            bridge_dir=root / "feishu_bridge",
            workflow_dir=wf,
            inbox_dir=wf / "inbox",
            jobs_dir=wf / "jobs",
            results_dir=wf / "results",
            ready_dir=wf / "ready",
            download_dir=root / "feishu_downloads",
            state_db=root / "feishu_bridge" / "state.db",
            log_dir=root / "feishu_bridge" / "logs",
            python_bin="python3",
            app_id="cli_test",
            app_secret="super_secret_token_12345",
            domain="https://open.feishu.cn",
            log_level="INFO",
            auto_run=auto_run,
            prepare_only=False,
            max_workers=2,
            max_total_workflows=3,
            download_workers=2,
            download_timeout_sec=30,
            slot_poll_sec=0.1,
            allowed_chat_ids=frozenset(),
            reply_enabled=True,
            upload_results=False,
            upload_max_mb=29,
            http_upload_hint="",
        )

    def test_sanitize_filename_preserves_chinese_and_strips_traversal(self) -> None:
        self.assertEqual(sanitize_filename("../../reviewer_日常生活_168.zip"), "reviewer_日常生活_168.zip")
        self.assertEqual(sanitize_filename("a\\b\\c:bad?.zip"), "c_bad_.zip")
        self.assertEqual(sanitize_filename(".."), "file.bin")

    def test_parse_command_text_strips_mentions(self) -> None:
        raw = json.dumps({"text": "@_user_1 /status 20261129_1234"})
        self.assertEqual(parse_command_text(raw), "/status 20261129_1234")

    def test_inspect_reviewer_zip_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            valid = root / "ok.zip"
            valid.write_bytes(_valid_vqa_zip_bytes("168", with_qc=True))
            res = inspect_reviewer_zip(valid)
            self.assertTrue(res.is_valid_zip)
            self.assertTrue(res.is_vqa_package)
            self.assertEqual(res.video_id, "168")
            self.assertTrue(res.has_qc_report)

            missing = root / "missing.zip"
            missing.write_bytes(_make_zip_bytes({"questions.bilingual.json": b'{"video_id":"168"}'}))
            res_missing = inspect_reviewer_zip(missing)
            self.assertTrue(res_missing.is_valid_zip)
            self.assertFalse(res_missing.is_vqa_package)
            self.assertIn("video.mp4", res_missing.reason)

            corrupt = root / "corrupt.zip"
            corrupt.write_bytes(b"not-a-zip")
            res_corrupt = inspect_reviewer_zip(corrupt)
            self.assertFalse(res_corrupt.is_valid_zip)
            self.assertFalse(res_corrupt.is_vqa_package)

    def test_resolve_target_path_dedup_and_collision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            inbox = Path(tmp)
            first = inbox / "reviewer_168.zip"
            first.write_bytes(b"version-1")
            sha1 = sha256_file(first)

            # Same hash reuses existing file
            dest, reused = resolve_target_path(inbox, "renamed_168.zip", sha1, len(b"version-1"))
            self.assertTrue(reused)
            self.assertEqual(dest, first)

            # Different hash with same filename gets a suffixed path without overwriting
            dest2, reused2 = resolve_target_path(inbox, "reviewer_168.zip", "deadbeef" * 8, 99)
            self.assertFalse(reused2)
            self.assertNotEqual(dest2, first)
            self.assertTrue(dest2.name.startswith("reviewer_168__"))
            self.assertTrue(dest2.name.endswith("_deadbeef.zip"))

    def test_state_claim_and_stale_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            st = BridgeState(Path(tmp) / "state.db")
            try:
                self.assertTrue(st.claim_message("msg_1", "chat_1", "file", "fk_1", "a.zip"))
                self.assertFalse(st.claim_message("msg_1", "chat_1", "file", "fk_1", "a.zip"))

                task, created = st.enqueue_task("start", "/tmp/a.zip", sha256="abc123")
                self.assertTrue(created)
                _, created2 = st.enqueue_task("start", "/tmp/a.zip", sha256="abc123")
                self.assertFalse(created2)

                popped = st.pop_next_queued()
                self.assertIsNotNone(popped)
                assert popped is not None
                self.assertEqual(popped["id"], task["id"])
                self.assertEqual(st.mark_stale_running_interrupted(), 1)
            finally:
                st.close()

    def test_bridge_routes_valid_duplicate_invalid_and_image(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_cfg(root, auto_run=True)
            cfg.ensure_dirs()

            valid_bytes = _valid_vqa_zip_bytes("168", with_qc=False)
            dup_bytes = _valid_vqa_zip_bytes("156", with_qc=False)
            invalid_zip_bytes = _make_zip_bytes({"readme.txt": b"hello"})

            # Pre-seed an existing job for dup_bytes
            dup_file = root / "tmp_dup.zip"
            dup_file.write_bytes(dup_bytes)
            dup_sha = sha256_file(dup_file)
            existing_job_dir = cfg.jobs_dir / "20261129_224859_existing"
            existing_job_dir.mkdir(parents=True)
            (existing_job_dir / "job.json").write_text(
                json.dumps(
                    {
                        "id": "20261129_224859_existing",
                        "input_sha256": dup_sha,
                        "input_filename": "reviewer_日常生活_156.zip",
                        "state": "prepared",
                    }
                ),
                encoding="utf-8",
            )

            api = _FakeApiClient(
                {
                    "fk_valid": valid_bytes,
                    "fk_dup": dup_bytes,
                    "fk_bad_zip": invalid_zip_bytes,
                    "ik_img": b"\x89PNG\r\n\x1a\nfake",
                }
            )
            state = BridgeState(cfg.state_db)
            queue = _FakeQueue(state)
            bridge = FeishuWorkflowBridge(cfg, api_client=api, state=state, queue=queue)
            try:
                # 1. Valid VQA ZIP -> inbox + enqueued
                state.claim_message("m_valid", "c1", "file", "fk_valid", "reviewer_日常生活_168.zip")
                bridge.process_resource("m_valid", "c1", "fk_valid", "reviewer_日常生活_168.zip", "file")
                self.assertTrue((cfg.inbox_dir / "reviewer_日常生活_168.zip").is_file())
                self.assertEqual(len(queue.enqueued), 1)
                self.assertIn("加入本机评测队列", api.replies[-1][2])

                # 2. Duplicate SHA-256 -> NOT enqueued, replies with existing job + /resume hint
                state.claim_message("m_dup", "c1", "file", "fk_dup", "reviewer_日常生活_156.zip")
                bridge.process_resource("m_dup", "c1", "fk_dup", "reviewer_日常生活_156.zip", "file")
                self.assertEqual(len(queue.enqueued), 1)
                self.assertIn("20261129_224859_existing", api.replies[-1][2])
                self.assertIn("/resume 20261129_224859_existing", api.replies[-1][2])

                # 3. Non-VQA ZIP -> routed to other_zips, NOT inbox
                state.claim_message("m_bad", "c1", "file", "fk_bad_zip", "random.zip")
                bridge.process_resource("m_bad", "c1", "fk_bad_zip", "random.zip", "file")
                self.assertFalse((cfg.inbox_dir / "random.zip").exists())
                self.assertTrue((cfg.download_dir / "other_zips" / "random.zip").is_file())
                self.assertEqual(len(queue.enqueued), 1)

                # 4. Image -> routed to images/
                state.claim_message("m_img", "c1", "image", "ik_img", "ik_img.png")
                bridge.process_resource("m_img", "c1", "ik_img", "ik_img.png", "image")
                self.assertTrue((cfg.download_dir / "images" / "ik_img.png").is_file())

                # 5. Redaction never leaks app_secret
                bridge.reply_text("m_sec", f"oops {cfg.app_secret} leaked")
                self.assertNotIn(cfg.app_secret, api.replies[-1][2])
                self.assertIn("[REDACTED]", api.replies[-1][2])
                self.assertEqual(redact_secrets("abcXYZ123", ["XYZ"]), "abc[REDACTED]123")
            finally:
                bridge.shutdown()


if __name__ == "__main__":
    unittest.main()
