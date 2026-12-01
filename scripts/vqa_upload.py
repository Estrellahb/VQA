#!/usr/bin/env python3
"""VQA 出题包 / 交付包纯命令行上传与进度查询客户端（零第三方依赖，仅用 Python 3 标准库）。

支持：
  - 单文件、多文件、整个目录批量上传（默认走 /api/upload/* 收件箱通道并自动入队跑测试）
  - SHA-256 秒传去重（已上传/已测过的包自动跳过传输）
  - 4 MiB 并发分片上传 + 失败自动重试（支持最高 10 GiB 大包）
  - 兼容 inbox（出完题目的测试包）、pi_delivery（pi 审核完的交付包）、general（普通文件）三通道
  - 查询任务进度 / 批次列表 / 下载评测结果包

快速用法：
  export VQA_SERVER="http://127.0.0.1:34832"
  export VQA_TOKEN="<你的token>"

  python3 vqa_upload.py ./reviewer_日常生活_001.zip
  python3 vqa_upload.py ./finished_zips/ --batch-tag batch_1130
  python3 vqa_upload.py --list --batch-tag batch_1130
  python3 vqa_upload.py --status <job_id>
  python3 vqa_upload.py --download <job_id> -o result.zip
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


DEFAULT_SERVER = os.environ.get("VQA_SERVER", "http://127.0.0.1:34832").rstrip("/")
DEFAULT_TOKEN = os.environ.get("VQA_TOKEN", "").strip()

CHANNEL_PREFIX = {
    "inbox": "/api/upload",
    "pi_delivery": "/api/delivery/upload",
    "general": "/api/files/upload",
}


def fmt_size(n: int) -> str:
    val = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{n} B"


def calc_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            buf = fh.read(4 * 1024 * 1024)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


class VqaClient:
    def __init__(self, server: str, token: str, timeout: int = 180) -> None:
        self.server = server.rstrip("/")
        self.token = token.strip()
        self.timeout = timeout

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        hdrs = {"User-Agent": "vqa-upload-cli/1.0"}
        if self.token:
            hdrs["X-Upload-Token"] = self.token
        if extra:
            hdrs.update(extra)
        return hdrs

    def request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        raw_body: bytes | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: int | None = None,
    ) -> tuple[int, dict[str, Any]]:
        url = f"{self.server}{path}"
        headers = self._headers(extra_headers)
        data = raw_body
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if data is not None:
            headers["Content-Length"] = str(len(data))
        req = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=timeout or self.timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                return resp.status, (json.loads(body) if body.strip() else {})
        except HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw.strip() else {}
            except Exception:
                parsed = {"error": raw.strip() or f"HTTP {exc.code}"}
            return exc.code, parsed
        except URLError as exc:
            raise RuntimeError(f"连接服务器失败 ({url}): {exc.reason}") from exc

    def upload_file(
        self,
        file_path: Path,
        *,
        channel: str = "inbox",
        auto_start: bool = True,
        batch_tag: str = "",
        chunk_bytes: int = 4 * 1024 * 1024,
        concurrency: int = 4,
        max_retries: int = 5,
    ) -> dict[str, Any]:
        if not file_path.is_file():
            raise RuntimeError(f"文件不存在: {file_path}")
        size = file_path.stat().st_size
        if channel in ("inbox", "pi_delivery") and file_path.suffix.lower() != ".zip":
            raise RuntimeError(f"通道 {channel} 仅支持 .zip 文件: {file_path.name}")
        if size <= 0 and channel != "general":
            raise RuntimeError(f"文件为空: {file_path}")

        prefix = CHANNEL_PREFIX[channel]
        sha = calc_sha256(file_path) if channel == "inbox" else ""
        print(f"[上传] {file_path.name} ({fmt_size(size)}, channel={channel})")

        init_payload: dict[str, Any] = {
            "filename": file_path.name,
            "size": size,
            "parallel": True,
        }
        if channel == "inbox":
            init_payload["sha256"] = sha
            init_payload["auto_start"] = auto_start
            if batch_tag:
                init_payload["batch_tag"] = batch_tag

        status, init_res = self.request_json("POST", f"{prefix}/init", json_body=init_payload)
        if status != 200 or not init_res.get("ok"):
            raise RuntimeError(f"初始化上传失败 (HTTP {status}): {init_res.get('error') or init_res}")

        # SHA-256 fast-path dedup
        if init_res.get("upload_required") is False:
            print(
                f"  -> 秒传/已存在: job_id={init_res.get('job_id') or '-'} "
                f"status={init_res.get('status') or '-'} video_id={init_res.get('video_id') or '-'}"
            )
            return init_res

        upload_id = str(init_res["upload_id"])
        offsets = list(range(0, size, chunk_bytes)) if size > 0 else []
        sent_bytes = 0
        progress_lock = threading.Lock()
        t0 = time.monotonic()

        def _upload_one(off: int) -> None:
            nonlocal sent_bytes
            length = min(chunk_bytes, size - off)
            with file_path.open("rb") as fh:
                fh.seek(off)
                chunk = fh.read(length)
            last_err = ""
            for attempt in range(1, max_retries + 1):
                try:
                    code, res = self.request_json(
                        "POST",
                        f"{prefix}/chunk/{quote(upload_id)}?offset={off}",
                        raw_body=chunk,
                        extra_headers={
                            "Content-Type": "application/octet-stream",
                            "X-Chunk-Offset": str(off),
                        },
                        timeout=180,
                    )
                    if code == 200 and res.get("ok"):
                        with progress_lock:
                            sent_bytes += length
                            pct = sent_bytes * 100.0 / size if size else 100.0
                            elapsed = max(time.monotonic() - t0, 0.001)
                            speed = fmt_size(int(sent_bytes / elapsed))
                            sys.stdout.write(
                                f"\r  -> 进度: {pct:5.1f}% ({fmt_size(sent_bytes)} / {fmt_size(size)}, {speed}/s)   "
                            )
                            sys.stdout.flush()
                        return
                    last_err = f"HTTP {code}: {res.get('error') or res}"
                    if 400 <= code < 500 and code not in (408, 429):
                        break
                except Exception as exc:
                    last_err = str(exc)
                if attempt < max_retries:
                    time.sleep(min(2 ** (attempt - 1), 10))
            raise RuntimeError(f"分片 offset={off} 上传失败: {last_err}")

        if offsets:
            workers = max(1, min(concurrency, len(offsets)))
            try:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futs = [pool.submit(_upload_one, off) for off in offsets]
                    for fut in as_completed(futs):
                        fut.result()
            finally:
                sys.stdout.write("\n")
                sys.stdout.flush()

        complete_payload: dict[str, Any] = {}
        if channel == "inbox":
            complete_payload = {
                "sha256": sha,
                "auto_start": auto_start,
            }
            if batch_tag:
                complete_payload["batch_tag"] = batch_tag

        print("  -> 正在服务端校验并入库...")
        code, comp_res = self.request_json(
            "POST",
            f"{prefix}/complete/{quote(upload_id)}",
            json_body=complete_payload,
            timeout=300,
        )
        if code != 200 or not comp_res.get("ok"):
            raise RuntimeError(f"完成上传/校验失败 (HTTP {code}): {comp_res.get('error') or comp_res}")

        if channel == "inbox":
            print(
                f"  -> 成功! saved={comp_res.get('saved_name')} "
                f"video_id={comp_res.get('video_id') or '-'} "
                f"job_id={comp_res.get('job_id') or '-'} "
                f"status={comp_res.get('status') or 'in_inbox'} "
                f"auto_started={comp_res.get('auto_started')}"
            )
        else:
            print(f"  -> 成功! {json.dumps(comp_res, ensure_ascii=False)}")
        return comp_res

    def get_job(self, job_id: str) -> dict[str, Any]:
        code, data = self.request_json("GET", f"/api/job/{quote(job_id)}")
        if code != 200:
            raise RuntimeError(f"查询失败 (HTTP {code}): {data.get('error') or data}")
        return data

    def list_jobs(self, batch_tag: str = "", limit: int = 50) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if batch_tag:
            params["batch_tag"] = batch_tag
        code, data = self.request_json("GET", f"/api/jobs?{urlencode(params)}")
        if code != 200:
            raise RuntimeError(f"获取任务列表失败 (HTTP {code}): {data.get('error') or data}")
        return data

    def download_result(self, job_id: str, out_path: Path | None = None) -> Path:
        url = f"{self.server}/api/job/{quote(job_id)}/result.zip"
        req = Request(url, headers=self._headers(), method="GET")
        try:
            with urlopen(req, timeout=600) as resp:
                dest = out_path or Path(f"{job_id}_results.zip")
                dest.parent.mkdir(parents=True, exist_ok=True)
                total = 0
                with dest.open("wb") as fh:
                    while True:
                        buf = resp.read(1024 * 1024)
                        if not buf:
                            break
                        fh.write(buf)
                        total += len(buf)
                print(f"[下载完成] {dest} ({fmt_size(total)})")
                return dest
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"下载失败 (HTTP {exc.code}): {body}") from exc


def collect_targets(paths: list[str], channel: str) -> list[Path]:
    files: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            pattern = "*.zip" if channel in ("inbox", "pi_delivery") else "*"
            for child in sorted(p.glob(pattern)):
                if child.is_file() and not child.name.startswith("."):
                    files.append(child)
        elif p.is_file():
            files.append(p)
        else:
            raise RuntimeError(f"路径不存在: {raw}")
    return files


def main() -> int:
    parser = argparse.ArgumentParser(description="VQA 出题包纯命令行上传/查询工具")
    parser.add_argument("paths", nargs="*", help="待上传的 ZIP 文件或包含 ZIP 的目录（可传多个）")
    parser.add_argument("--server", default=DEFAULT_SERVER, help=f"服务地址（默认 {DEFAULT_SERVER}，或环境变量 VQA_SERVER）")
    parser.add_argument("--token", default=DEFAULT_TOKEN, help="访问 token（也可通过环境变量 VQA_TOKEN 设置）")
    parser.add_argument("--channel", choices=("inbox", "pi_delivery", "general"), default="inbox", help="上传通道，默认 inbox（出题测试包）")
    parser.add_argument("--batch-tag", default="", help="可选批次标签（便于后续 --list --batch-tag 查询）")
    parser.add_argument("--no-auto-start", action="store_true", help="仅上传到 inbox，不自动入队跑 Opus 5.5 测试")
    parser.add_argument("--chunk-mb", type=int, default=4, help="分片大小 MB（默认 4，最大 64）")
    parser.add_argument("--concurrency", type=int, default=4, help="并发分片数（默认 4）")
    parser.add_argument("--status", metavar="JOB_ID", help="查询单个任务状态")
    parser.add_argument("--list", action="store_true", help="列出近期任务（可配合 --batch-tag）")
    parser.add_argument("--limit", type=int, default=30, help="--list 返回条数（默认 30）")
    parser.add_argument("--download", metavar="JOB_ID", help="下载指定任务的结果包 result.zip")
    parser.add_argument("-o", "--output", help="配合 --download 指定保存路径")
    args = parser.parse_args()

    if not args.token:
        print("错误：请通过 --token 或环境变量 VQA_TOKEN 提供访问令牌", file=sys.stderr)
        return 2

    client = VqaClient(args.server, args.token)

    try:
        if args.status:
            data = client.get_job(args.status)
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0

        if args.list:
            data = client.list_jobs(batch_tag=args.batch_tag, limit=args.limit)
            jobs = data.get("jobs") or []
            print(f"共 {len(jobs)} 条任务（total={data.get('total', len(jobs))}）：")
            for j in jobs:
                print(
                    f"  {j.get('job_id')} | vid={j.get('video_id') or '-'} | "
                    f"status={j.get('status')} | file={j.get('input_filename') or '-'}"
                )
            return 0

        if args.download:
            out = Path(args.output) if args.output else None
            client.download_result(args.download, out_path=out)
            return 0

        if not args.paths:
            parser.print_help()
            return 2

        targets = collect_targets(args.paths, args.channel)
        if not targets:
            print("未找到可上传的文件。", file=sys.stderr)
            return 1

        chunk_bytes = max(1, min(args.chunk_mb, 64)) * 1024 * 1024
        ok_count = 0
        fail_count = 0
        for fpath in targets:
            try:
                client.upload_file(
                    fpath,
                    channel=args.channel,
                    auto_start=not args.no_auto_start,
                    batch_tag=args.batch_tag,
                    chunk_bytes=chunk_bytes,
                    concurrency=args.concurrency,
                )
                ok_count += 1
            except Exception as exc:
                fail_count += 1
                print(f"  [失败] {fpath.name}: {exc}", file=sys.stderr)

        print(f"\n完成：成功 {ok_count} 个，失败 {fail_count} 个。")
        return 0 if fail_count == 0 else 1
    except Exception as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
