import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from zipfile import ZipFile

import remote_eval_sync as mod


class FakeRemoteState:
    def __init__(self, expected_token: str = "secret-token"):
        self.expected_token = expected_token
        self.uploads: dict[str, dict] = {}
        self.jobs_by_sha: dict[str, dict] = {}
        self.fail_chunk_once = True
        self.result_bytes = b"PK\x03\x04fake-result-zip-content"
        self.result_sha = hashlib.sha256(self.result_bytes).hexdigest()
        self.seen_user_agents: list[str] = []


def make_handler(state: FakeRemoteState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send_json(self, code: int, obj: dict):
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            if self.headers.get("X-Upload-Token") != state.expected_token:
                self._send_json(401, {"error": "unauthorized"})
                return False
            return True

        def do_GET(self):
            state.seen_user_agents.append(self.headers.get("User-Agent", ""))
            if self.path == "/health":
                self._send_json(200, {"status": "ok", "remote_api": True})
                return
            if not self._check_auth():
                return
            if self.path.startswith("/api/upload/status/"):
                uid = self.path.rsplit("/", 1)[-1]
                up = state.uploads[uid]
                self._send_json(200, {"upload_id": uid, "received": len(up["buf"]), "next_offset": len(up["buf"])})
                return
            if self.path.endswith("/result.zip"):
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(len(state.result_bytes)))
                self.send_header("X-File-SHA256", state.result_sha)
                self.send_header("X-Job-Status", "result_fail")
                self.send_header("X-Result-Status", "difficulty_failed")
                self.end_headers()
                self.wfile.write(state.result_bytes)
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self):
            state.seen_user_agents.append(self.headers.get("User-Agent", ""))
            if not self._check_auth():
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if self.path == "/api/upload/init":
                sha = body.get("sha256", "")
                if sha in state.jobs_by_sha:
                    job = state.jobs_by_sha[sha]
                    self._send_json(200, {
                        "deduplicated": True,
                        "upload_required": False,
                        "job_id": job["job_id"],
                        "status": job["status"],
                        "can_resume": job["status"] == "blocked",
                    })
                    return
                uid = f"u_{len(state.uploads) + 1}"
                state.uploads[uid] = {"meta": body, "buf": bytearray()}
                self._send_json(200, {"upload_required": True, "upload_id": uid, "next_offset": 0, "chunk_max_bytes": 64 * 1024 * 1024})
                return
            if self.path.startswith("/api/upload/complete/"):
                uid = self.path.rsplit("/", 1)[-1]
                up = state.uploads[uid]
                actual_sha = hashlib.sha256(up["buf"]).hexdigest()
                if actual_sha != up["meta"]["sha256"]:
                    self._send_json(400, {"error": "sha mismatch"})
                    return
                job = {"job_id": f"job_{uid}", "status": "queued"}
                state.jobs_by_sha[actual_sha] = job
                self._send_json(200, {"job_id": job["job_id"], "task_id": "task_1", "status": "queued"})
                return
            self._send_json(404, {"error": "not found"})

        def do_PUT(self):
            if not self._check_auth():
                return
            if self.path.startswith("/api/upload/chunk/"):
                uid = self.path.rsplit("/", 1)[-1]
                length = int(self.headers.get("Content-Length", "0"))
                chunk = self.rfile.read(length)
                offset = int(self.headers.get("X-Chunk-Offset", "0"))
                up = state.uploads[uid]
                if state.fail_chunk_once and offset > 0:
                    state.fail_chunk_once = False
                    self._send_json(500, {"error": "simulated transient failure"})
                    return
                if offset == len(up["buf"]):
                    up["buf"].extend(chunk)
                elif offset < len(up["buf"]):
                    pass
                else:
                    self._send_json(409, {"error": "gap", "next_offset": len(up["buf"])})
                    return
                self._send_json(200, {"received": len(up["buf"])})
                return
            self._send_json(404, {"error": "not found"})

    return Handler


class RemoteGeminiSyncTests(unittest.TestCase):
    def test_discover_prefers_latest_round_and_unique_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "sample_batch_hardened"
            for rnd in ("out", "out_r2"):
                d = root / rnd / "science-086"
                d.mkdir(parents=True)
                (d / "reviewer.zip").write_bytes(b"x")
            items = mod.discover_latest_packages([root], [])
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["round"], "out_r2")
            self.assertEqual(items[0]["upload_filename"], "hardened_sample_batch_hardened_science-086_out_r2.zip")

    def test_refuses_directory_scan_on_raw_unhardened_authored(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_root = Path(tmp) / "raw_unhardened_authored"
            bad_root.mkdir()
            with self.assertRaises(ValueError):
                mod.discover_latest_packages([bad_root], [])

    def test_authority_manifest_loads_and_requires_valid_sha(self):
        with tempfile.TemporaryDirectory() as tmp:
            mpath = Path(tmp) / "auth.json"
            sha = "a" * 64
            mpath.write_text(json.dumps([{"path": "/tmp/a.zip", "sha256": sha, "video_id": "b163_152"}]), encoding="utf-8")
            items = mod.discover_latest_packages([], [], authority_manifest=mpath)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["expected_sha256"], sha)
            self.assertEqual(items[0]["upload_filename"], "a.zip")

    def test_chunk_retry_dedup_and_result_download(self):
        state = FakeRemoteState()
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            self.assertTrue(mod.DEFAULT_REMOTE_URL.startswith("https://"))
            client = mod.RemoteVQAClient(base_url, token="secret-token")
            self.assertEqual(client.health()["status"], "ok")
            with tempfile.TemporaryDirectory() as tmp:
                payload = Path(tmp) / "sample.zip"
                payload.write_bytes(b"0123456789abcdef" * 20)
                meta = {"size": payload.stat().st_size, "sha256": mod.sha256_file(payload)}

                resp1 = mod.upload_with_resume(
                    client, payload, "sample.zip", meta, batch_tag="t1", chunk_size=64, max_retries=3
                )
                self.assertEqual(resp1["status"], "queued")

                resp2 = mod.upload_with_resume(
                    client, payload, "sample.zip", meta, batch_tag="t1", chunk_size=64, max_retries=3
                )
                self.assertTrue(resp2["deduplicated"])
                self.assertEqual(resp2["job_id"], resp1["job_id"])

                out_zip = Path(tmp) / "res.zip"
                dl = client.download_result(resp1["job_id"], out_zip)
                self.assertEqual(dl["sha256"], state.result_sha)
                self.assertEqual(out_zip.read_bytes(), state.result_bytes)
                self.assertTrue(state.seen_user_agents)
                self.assertTrue(all(ua == mod.DEFAULT_USER_AGENT for ua in state.seen_user_agents))
        finally:
            server.shutdown()
            server.server_close()


    def test_inspect_result_zip_dual_and_single(self):
        with tempfile.TemporaryDirectory() as tmp:
            zp = Path(tmp) / "r.zip"
            with ZipFile(zp, "w") as z:
                z.writestr("evaluation.json", json.dumps({"video_id": "v1", "status": "pass", "passing_models": ["claude-opus-5-5"]}))
                z.writestr("records/records.json", json.dumps({"records": [
                    {"model": "claude-opus-5-5", "status": "ok", "grade": {"verdict": "incorrect"}},
                    {"model": "gemini-4-neon", "status": "ok", "grade": {"verdict": "correct"}},
                ]}))
            info = mod.inspect_result_zip(zp)
            self.assertTrue(info["dual_model_complete"])
            self.assertEqual(info["missing_expected_models"], [])

            zp2 = Path(tmp) / "r_single.zip"
            with ZipFile(zp2, "w") as z:
                z.writestr("evaluation.json", json.dumps({"video_id": "v2", "status": "pass", "passing_models": ["claude-opus-5-5"]}))
                z.writestr("records/records.json", json.dumps({"records": [
                    {"model": "claude-opus-5-5", "status": "ok", "grade": {"verdict": "incorrect"}},
                ]}))
            info2 = mod.inspect_result_zip(zp2)
            self.assertFalse(info2["dual_model_complete"])
            self.assertEqual(info2["missing_expected_models"], ["gemini-4-neon"])


if __name__ == "__main__":
    unittest.main()
