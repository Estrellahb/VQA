#!/usr/bin/env python3
"""Feishu long-connection auto-upload & VideoQA Validation Workflow bridge.

Optimized for local Linux deployment (<VQA_ROOT>):
- Receives files/images via Feishu WebSocket long connection (no public callback URL needed).
- Streams downloads to hidden `.part` files with SHA-256 verification and atomic rename.
- Validates VQA reviewer ZIP structure before routing to `VideoQA_Validation_Workflow/inbox/`.
- Deduplicates by Feishu `message_id` and ZIP SHA-256 to prevent duplicate billing.
- Automatically queues `workflow.py start <zip>` with host-wide concurrency control.
- Replies in Feishu with intake status, completion summaries, and optional result ZIP upload.
- Supports text commands: /status, /resume <job_id>, /queue, /doctor, /help.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import signal
import sys
import urllib.request
from typing import Any

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateFileRequest,
    CreateFileRequestBody,
    GetMessageResourceRequest,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from feishu_bridge.config import BridgeConfig, load_config
from feishu_bridge.intake import (
    find_existing_job_by_sha256,
    format_size,
    inspect_reviewer_zip,
    redact_secrets,
    resolve_target_path,
    sanitize_filename,
    stream_to_temp_with_sha256,
)
from feishu_bridge.runner import (
    ValidationQueue,
    count_host_workflow_processes,
    format_job_summary_lines,
    list_workflow_jobs,
    read_job_detail,
    run_workflow_doctor,
)
from feishu_bridge.state import BridgeState


LOGGER = logging.getLogger("feishu_bridge")
MENTION_RE = re.compile(r"@_user_\d+\s*")
RECOGNIZED_COMMANDS = frozenset(
    {"/help", "help", "帮助", "/帮助", "/queue", "队列", "/status", "状态", "/resume", "续跑", "/doctor", "自检"}
)


def configure_logging(cfg: BridgeConfig) -> None:
    cfg.ensure_dirs()
    level = getattr(logging, cfg.log_level, logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    root = logging.getLogger("feishu_bridge")
    root.setLevel(level)
    root.handlers.clear()

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(fmt)
    root.addHandler(stream_handler)

    file_handler = RotatingFileHandler(
        cfg.log_dir / "bridge.log",
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)


def parse_command_text(raw_content: str) -> str:
    try:
        payload = json.loads(raw_content)
        text = str(payload.get("text") or "")
    except Exception:
        text = raw_content or ""
    text = MENTION_RE.sub("", text).strip()
    return text


def verify_feishu_credentials(cfg: BridgeConfig) -> dict[str, Any]:
    """Verify App ID / App Secret against Feishu tenant_access_token API."""
    url = f"{cfg.domain}/open-apis/auth/v3/tenant_access_token/internal"
    req = urllib.request.Request(
        url,
        data=json.dumps({"app_id": cfg.app_id, "app_secret": cfg.app_secret}).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if data.get("code") != 0:
        raise RuntimeError(f"Feishu auth failed: code={data.get('code')} msg={data.get('msg')}")
    return {
        "ok": True,
        "expire_seconds": data.get("expire"),
        "app_id_prefix": cfg.app_id[:8] + "..." if len(cfg.app_id) > 8 else cfg.app_id,
    }


class FeishuWorkflowBridge:
    def __init__(
        self,
        cfg: BridgeConfig,
        *,
        api_client: Any | None = None,
        state: BridgeState | None = None,
        queue: ValidationQueue | None = None,
    ):
        self.cfg = cfg
        self.cfg.ensure_dirs()
        self.state = state or BridgeState(cfg.state_db)
        self.api_client = api_client or (
            lark.Client.builder()
            .app_id(cfg.app_id)
            .app_secret(cfg.app_secret)
            .domain(cfg.domain)
            .timeout(cfg.download_timeout_sec)
            .log_level(getattr(lark.LogLevel, cfg.log_level, lark.LogLevel.INFO))
            .build()
        )
        self.queue = queue or ValidationQueue(cfg, self.state, on_update=self.on_task_update)
        self.download_pool = ThreadPoolExecutor(
            max_workers=cfg.download_workers,
            thread_name_prefix="feishu-dl",
        )

    def start_background(self) -> None:
        self.queue.start()

    def shutdown(self) -> None:
        self.queue.stop()
        self.download_pool.shutdown(wait=False, cancel_futures=False)
        self.state.close()

    def reply_text(self, message_id: str, text: str) -> None:
        if not self.cfg.reply_enabled or not message_id:
            return
        safe_text = redact_secrets(text, self.cfg.secret_values())
        try:
            body = (
                ReplyMessageRequestBody.builder()
                .msg_type("text")
                .content(json.dumps({"text": safe_text}, ensure_ascii=False))
                .build()
            )
            req = ReplyMessageRequest.builder().message_id(message_id).request_body(body).build()
            resp = self.api_client.im.v1.message.reply(req)
            if not resp.success():
                LOGGER.warning(
                    "Reply failed for %s: code=%s msg=%s",
                    message_id,
                    resp.code,
                    resp.msg,
                )
        except Exception:
            LOGGER.exception("Exception sending text reply to %s", message_id)

    def reply_file(self, message_id: str, file_path: Path) -> bool:
        if not self.cfg.reply_enabled or not self.cfg.upload_results or not message_id:
            return False
        if not file_path.is_file():
            return False
        size_bytes = file_path.stat().st_size
        if size_bytes > self.cfg.upload_max_mb * 1024 * 1024:
            LOGGER.info(
                "Result file %s (%s) exceeds Feishu upload limit (%d MiB); skipping attachment upload.",
                file_path.name,
                format_size(size_bytes),
                self.cfg.upload_max_mb,
            )
            return False
        try:
            with file_path.open("rb") as fh:
                upload_body = (
                    CreateFileRequestBody.builder()
                    .file_type("stream")
                    .file_name(file_path.name)
                    .file(fh)
                    .build()
                )
                upload_req = CreateFileRequest.builder().request_body(upload_body).build()
                upload_resp = self.api_client.im.v1.file.create(upload_req)
            if not upload_resp.success() or not upload_resp.data or not upload_resp.data.file_key:
                LOGGER.warning(
                    "Feishu file upload failed for %s: code=%s msg=%s",
                    file_path.name,
                    getattr(upload_resp, "code", None),
                    getattr(upload_resp, "msg", None),
                )
                return False

            file_key = upload_resp.data.file_key
            reply_body = (
                ReplyMessageRequestBody.builder()
                .msg_type("file")
                .content(json.dumps({"file_key": file_key}, ensure_ascii=False))
                .build()
            )
            reply_req = ReplyMessageRequest.builder().message_id(message_id).request_body(reply_body).build()
            reply_resp = self.api_client.im.v1.message.reply(reply_req)
            if not reply_resp.success():
                LOGGER.warning(
                    "Feishu file reply failed for %s: code=%s msg=%s",
                    file_path.name,
                    reply_resp.code,
                    reply_resp.msg,
                )
                return False
            return True
        except Exception:
            LOGGER.exception("Exception uploading result file %s to Feishu", file_path)
            return False

    def handle_event(self, data: lark.im.v1.P2ImMessageReceiveV1) -> None:
        """Fast, non-blocking Feishu WebSocket event handler."""
        try:
            msg = data.event.message
            message_id = str(msg.message_id or "").strip()
            chat_id = str(msg.chat_id or "").strip()
            msg_type = str(msg.message_type or "").strip()
            if not message_id:
                return
            if self.cfg.allowed_chat_ids and chat_id not in self.cfg.allowed_chat_ids:
                LOGGER.debug("Ignoring message %s from non-allowed chat %s", message_id, chat_id)
                return

            if msg_type == "file":
                content = json.loads(msg.content or "{}")
                file_key = str(content.get("file_key") or "").strip()
                raw_name = str(content.get("file_name") or f"{file_key}.bin")
                if not file_key:
                    return
                if not self.state.claim_message(message_id, chat_id, "file", file_key, raw_name):
                    LOGGER.info("Duplicate file message ignored: %s (%s)", message_id, raw_name)
                    return
                self.download_pool.submit(
                    self.process_resource, message_id, chat_id, file_key, raw_name, "file"
                )
            elif msg_type == "image":
                content = json.loads(msg.content or "{}")
                image_key = str(content.get("image_key") or "").strip()
                if not image_key:
                    return
                raw_name = f"{image_key}.png"
                if not self.state.claim_message(message_id, chat_id, "image", image_key, raw_name):
                    LOGGER.info("Duplicate image message ignored: %s", message_id)
                    return
                self.download_pool.submit(
                    self.process_resource, message_id, chat_id, image_key, raw_name, "image"
                )
            elif msg_type == "text":
                text = parse_command_text(msg.content or "")
                parts = text.split()
                if not parts or parts[0].lower() not in RECOGNIZED_COMMANDS:
                    return
                if not self.state.claim_message(message_id, chat_id, "text", "", text[:120]):
                    return
                self.download_pool.submit(self.process_text_command, message_id, chat_id, text)
        except Exception:
            LOGGER.exception("Failed handling Feishu message event")

    def process_resource(
        self,
        message_id: str,
        chat_id: str,
        file_key: str,
        raw_name: str,
        res_type: str,
    ) -> None:
        safe_name = sanitize_filename(raw_name, fallback=f"{file_key}.bin")
        is_zip = res_type == "file" and safe_name.lower().endswith(".zip")
        temp_dir = self.cfg.inbox_dir if is_zip else (self.cfg.download_dir / ("images" if res_type == "image" else "files"))
        temp_path = temp_dir / f".feishu_{message_id}_{safe_name}.part"

        LOGGER.info("Downloading %s (%s) from message %s...", safe_name, res_type, message_id)
        try:
            req = (
                GetMessageResourceRequest.builder()
                .message_id(message_id)
                .file_key(file_key)
                .type(res_type)
                .build()
            )
            resp = self.api_client.im.v1.message_resource.get(req)
            if not resp.success() or resp.file is None:
                err = f"code={getattr(resp, 'code', '?')}, msg={getattr(resp, 'msg', 'unknown')}"
                LOGGER.error("Download failed for %s: %s", safe_name, err)
                self.state.update_message(message_id, status="download_failed", category="error", error=err)
                hint = ""
                if self.cfg.http_upload_hint:
                    hint = f"\n如文件超过飞书机器人下载上限，请改用本机上传入口：{self.cfg.http_upload_hint}"
                elif "234" in str(getattr(resp, "code", "")) or "size" in str(getattr(resp, "msg", "")).lower():
                    hint = "\n提示：飞书机器人单文件下载通常有体积上限（大返修包可直接上传到本机 inbox 或 HTTP 上传入口）。"
                self.reply_text(message_id, f"❌ 下载失败：{safe_name}\n原因：{err}{hint}")
                return

            try:
                sha256, size_bytes = stream_to_temp_with_sha256(resp.file, temp_path)
            finally:
                try:
                    resp.file.close()
                except Exception:
                    pass
                del resp

            if res_type == "image":
                dest, reused = resolve_target_path(self.cfg.download_dir / "images", safe_name, sha256, size_bytes)
                if reused:
                    temp_path.unlink(missing_ok=True)
                else:
                    os.replace(temp_path, dest)
                self.state.update_message(
                    message_id,
                    sha256=sha256,
                    size_bytes=size_bytes,
                    saved_path=str(dest),
                    category="image",
                    status="synced",
                )
                LOGGER.info("Synced image: %s (%s)", dest, format_size(size_bytes))
                self.reply_text(message_id, f"🖼️ 图片已同步到本机：\n{dest}\n大小：{format_size(size_bytes)}")
                return

            if not is_zip:
                dest, reused = resolve_target_path(self.cfg.download_dir / "files", safe_name, sha256, size_bytes)
                if reused:
                    temp_path.unlink(missing_ok=True)
                else:
                    os.replace(temp_path, dest)
                self.state.update_message(
                    message_id,
                    sha256=sha256,
                    size_bytes=size_bytes,
                    saved_path=str(dest),
                    category="file",
                    status="synced",
                )
                LOGGER.info("Synced non-ZIP file: %s (%s)", dest, format_size(size_bytes))
                self.reply_text(
                    message_id,
                    f"📄 文件已同步（非 ZIP，不自动触发 VideoQA 评测）：\n{dest}\n大小：{format_size(size_bytes)}",
                )
                return

            # Inspect ZIP before moving into VideoQA_Validation_Workflow/inbox
            inspection = inspect_reviewer_zip(temp_path)
            if not inspection.is_vqa_package:
                dest, reused = resolve_target_path(self.cfg.download_dir / "other_zips", safe_name, sha256, size_bytes)
                if reused:
                    temp_path.unlink(missing_ok=True)
                else:
                    os.replace(temp_path, dest)
                self.state.update_message(
                    message_id,
                    sha256=sha256,
                    size_bytes=size_bytes,
                    saved_path=str(dest),
                    category="other_zip",
                    status="rejected_non_vqa",
                    error=inspection.reason,
                )
                LOGGER.warning("ZIP %s rejected from inbox: %s", safe_name, inspection.reason)
                self.reply_text(
                    message_id,
                    f"⚠️ ZIP 已保存到 {dest}，但未入队 VideoQA 验收：\n"
                    f"原因：{inspection.reason}\n"
                    f"要求：同层需含 video.mp4、questions.bilingual.json（仅 1 份）、questions.json、audit.production.json。",
                )
                return

            # Check existing job by SHA-256 to prevent duplicate billing (per AGENTS.md)
            existing_job = find_existing_job_by_sha256(self.cfg.jobs_dir, sha256)
            dest, reused = resolve_target_path(self.cfg.inbox_dir, safe_name, sha256, size_bytes)
            if reused:
                temp_path.unlink(missing_ok=True)
            else:
                os.replace(temp_path, dest)

            if existing_job is not None:
                job_id = str(existing_job.get("id") or "")
                job_detail = read_job_detail(self.cfg.workflow_dir, job_id) or existing_job
                self.state.update_message(
                    message_id,
                    sha256=sha256,
                    size_bytes=size_bytes,
                    saved_path=str(dest),
                    category="duplicate",
                    status=job_detail.get("state", "existing"),
                    job_id=job_id,
                )
                lines = [
                    f"♻️ 检测到同哈希（{sha256[:8]}）返修包，不重复新建计费任务：",
                    *format_job_summary_lines(job_detail, self.cfg.workflow_dir),
                ]
                if job_detail.get("state") in ("prepared", "partial", "stopped", "blocked", "awaiting_review_or_completion"):
                    lines.append(f"如需续跑原任务，请回复：/resume {job_id}")
                self.reply_text(message_id, "\n".join(lines))
                return

            self.state.update_message(
                message_id,
                sha256=sha256,
                size_bytes=size_bytes,
                saved_path=str(dest),
                category="vqa_zip",
                status="synced_to_inbox",
            )
            LOGGER.info(
                "Valid VQA ZIP synced to inbox: %s (video_id=%s, size=%s, sha=%s)",
                dest,
                inspection.video_id,
                format_size(size_bytes),
                sha256[:8],
            )

            if not self.cfg.auto_run:
                self.reply_text(
                    message_id,
                    f"📥 返修包已同步到 inbox（当前为仅同步模式，未自动启动评测）：\n"
                    f"文件：{dest.name}\n视频 ID：{inspection.video_id}\n大小：{format_size(size_bytes)}\nSHA-256：{sha256[:12]}",
                )
                return

            task, created, pos = self.queue.enqueue_start(
                dest,
                sha256=sha256,
                video_id=inspection.video_id,
                file_name=dest.name,
                message_id=message_id,
                chat_id=chat_id,
            )
            host_active = count_host_workflow_processes(self.cfg.workflow_dir)
            mode_label = "仅预检准备 (--prepare-only)" if self.cfg.prepare_only else "自动评测并归档 (workflow.py start)"
            if not created:
                self.reply_text(
                    message_id,
                    f"⏳ 同哈希包已在队列中（队列任务 #{task['id']}，状态：{task['status']}）。",
                )
                return

            qc_note = "含 qc-report.md" if inspection.has_qc_report else "不含 qc-report.md"
            slot_note = (
                f"当前本机运行中 {host_active}/{self.cfg.max_total_workflows}，排队位次 #{pos}"
                if host_active >= self.cfg.max_total_workflows or pos > 1
                else f"当前本机运行中 {host_active}/{self.cfg.max_total_workflows}，即将开始"
            )
            self.reply_text(
                message_id,
                f"📥 返修包已同步并加入本机评测队列（#{task['id']}）\n"
                f"文件：{dest.name}（{format_size(size_bytes)}，{qc_note}）\n"
                f"视频 ID：{inspection.video_id} | SHA：{sha256[:8]}\n"
                f"模式：{mode_label}\n"
                f"调度：{slot_note}",
            )
        except Exception as exc:
            temp_path.unlink(missing_ok=True)
            err = redact_secrets(str(exc), self.cfg.secret_values())
            LOGGER.exception("Failed processing resource %s", safe_name)
            self.state.update_message(message_id, status="error", category="error", error=err[:500])
            self.reply_text(message_id, f"❌ 处理文件 {safe_name} 出错：{err}")

    def on_task_update(self, event: str, task: dict[str, Any], job: dict[str, Any] | None) -> None:
        message_id = str(task.get("message_id") or "")
        if not message_id:
            return
        if event == "started":
            self.reply_text(
                message_id,
                f"🚀 队列任务 #{task['id']} 已开始执行（{task['action']}）：{task.get('file_name') or task['target']}",
            )
            return

        if event == "finished":
            if job:
                lines = [
                    f"📌 队列任务 #{task['id']} 执行结束（{task['action']}）：",
                    *format_job_summary_lines(job, self.cfg.workflow_dir),
                ]
                out_rel = job.get("result_output") or job.get("output")
                uploaded = False
                if out_rel:
                    out_file = (self.cfg.workflow_dir / out_rel).resolve()
                    uploaded = self.reply_file(message_id, out_file)
                    if uploaded:
                        lines.append(f"📎 已附带回传结果包：{out_file.name}")
                if job.get("state") in ("blocked", "partial", "stopped"):
                    lines.append(f"续跑指令：/resume {job['id']}")
                self.reply_text(message_id, "\n".join(lines))
            else:
                self.reply_text(
                    message_id,
                    f"⚠️ 队列任务 #{task['id']} 结束（状态：{task['status']}）\n"
                    f"目标：{task.get('file_name') or task['target']}\n"
                    f"详情：{task.get('error') or '请查看日志'}\n"
                    f"日志：{task.get('log_path', '-')}",
                )

    def process_text_command(self, message_id: str, chat_id: str, text: str) -> None:
        parts = text.split()
        if not parts:
            return
        cmd = parts[0].lower()
        if cmd in ("/help", "help", "帮助", "/帮助"):
            self.reply_text(
                message_id,
                "🤖 VQA 飞书自动上传与验收助手（本机版）\n"
                "• 直接发送返修 ZIP：自动校验并同步到 inbox，按本机槽位自动排队执行 workflow.py\n"
                "• 发送图片/其他文件：同步到 feishu_downloads/\n"
                "• /status [任务ID]：查看最近任务或指定任务详情\n"
                "• /queue：查看飞书桥接队列与本机并发槽位\n"
                "• /resume <任务ID>：续跑已有任务（不重复新建计费）\n"
                "• /doctor：检查本机 Python / FFmpeg / 网关与密钥就绪状态",
            )
            return

        if cmd in ("/queue", "队列"):
            counts = self.state.count_by_status()
            host_active = count_host_workflow_processes(self.cfg.workflow_dir)
            recent = self.state.list_tasks(statuses=("queued", "running"), limit=10)
            lines = [
                f"📊 本机任务槽位：{host_active}/{self.cfg.max_total_workflows}（飞书桥接活跃：{self.queue.active_count()}/{self.cfg.max_workers}）",
                f"队列统计：排队 {counts.get('queued', 0)} | 运行中 {counts.get('running', 0)} | 已完成 {counts.get('done', 0)} | 失败 {counts.get('failed', 0)}",
            ]
            for row in reversed(recent):
                lines.append(
                    f"- #{row['id']} [{row['status']}] {row['action']} {row['file_name'] or row['target']}"
                )
            if not recent:
                lines.append("- 当前飞书队列空闲")
            self.reply_text(message_id, "\n".join(lines))
            return

        if cmd in ("/status", "状态"):
            if len(parts) >= 2:
                job_id = parts[1].strip()
                detail = read_job_detail(self.cfg.workflow_dir, job_id)
                if not detail:
                    self.reply_text(message_id, f"未找到任务：{job_id}")
                else:
                    self.reply_text(message_id, "\n".join(format_job_summary_lines(detail, self.cfg.workflow_dir)))
                return
            jobs = list_workflow_jobs(self.cfg.workflow_dir, limit=8)
            host_active = count_host_workflow_processes(self.cfg.workflow_dir)
            lines = [f"📋 本机最近任务（活跃进程 {host_active}/{self.cfg.max_total_workflows}）："]
            for j in jobs:
                lines.append(f"- {j.get('id')} | {j.get('input_filename')} | {j.get('state')}")
            if not jobs:
                lines.append("- 暂无任务记录")
            self.reply_text(message_id, "\n".join(lines))
            return

        if cmd in ("/resume", "续跑"):
            if len(parts) < 2:
                self.reply_text(message_id, "用法：/resume <任务ID>")
                return
            job_id = parts[1].strip()
            detail = read_job_detail(self.cfg.workflow_dir, job_id)
            if not detail:
                self.reply_text(message_id, f"未找到任务：{job_id}，请先用 /status 查看准确任务 ID。")
                return
            if detail.get("state") in ("ready", "result_pass", "result_fail"):
                self.reply_text(
                    message_id,
                    f"任务 {job_id} 已处于终态（{detail.get('state')}），无需续跑。",
                )
                return
            task, created, pos = self.queue.enqueue_resume(job_id, message_id=message_id, chat_id=chat_id)
            if not created:
                self.reply_text(message_id, f"任务 {job_id} 已在队列中（#{task['id']}，状态：{task['status']}）。")
            else:
                self.reply_text(message_id, f"🔁 已将续跑任务 {job_id} 加入队列（#{task['id']}，排队位次 #{pos}）。")
            return

        if cmd in ("/doctor", "自检"):
            try:
                doc = run_workflow_doctor(self.cfg)
                tools = doc.get("tools") or {}
                roles = doc.get("effective_roles") or {}
                lines = [
                    f"🩺 workflow.py doctor（Python {doc.get('python')}）",
                    f"- ffmpeg: {'OK' if tools.get('ffmpeg') else '缺失'} | ffprobe: {'OK' if tools.get('ffprobe') else '缺失'}",
                ]
                for role, info in roles.items():
                    if info.get("error"):
                        lines.append(f"- {role}: ❌ {info['error']}")
                    else:
                        backup = "（含备用路由）" if info.get("backup_ready") else ""
                        lines.append(
                            f"- {role}: {'✅' if info.get('key_present') else '❌缺Key'} {info.get('url')}{backup}"
                        )
                self.reply_text(message_id, "\n".join(lines))
            except Exception as exc:
                self.reply_text(message_id, f"❌ doctor 检查失败：{redact_secrets(str(exc), self.cfg.secret_values())}")
            return

    def run_forever(self) -> None:
        if not self.cfg.app_id or not self.cfg.app_secret:
            raise SystemExit(
                "Missing FEISHU_APP_ID / FEISHU_APP_SECRET. Configure feishu_bridge/.env.local first."
            )

        self.start_background()
        event_handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self.handle_event)
            .build()
        )
        ws_client = lark.ws.Client(
            self.cfg.app_id,
            self.cfg.app_secret,
            event_handler=event_handler,
            log_level=getattr(lark.LogLevel, self.cfg.log_level, lark.LogLevel.INFO),
            domain=self.cfg.domain,
            auto_reconnect=True,
        )

        def _handle_sigterm(signum: int, _frame: Any) -> None:
            LOGGER.info("Received signal %s, shutting down gracefully...", signum)
            self.shutdown()
            raise SystemExit(0)

        signal.signal(signal.SIGTERM, _handle_sigterm)
        signal.signal(signal.SIGINT, _handle_sigterm)

        LOGGER.info(
            "Starting Feishu WebSocket long connection (inbox=%s, downloads=%s, auto_run=%s)...",
            self.cfg.inbox_dir,
            self.cfg.download_dir,
            self.cfg.auto_run,
        )
        try:
            ws_client.start()
        finally:
            self.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(description="Feishu auto-upload & VideoQA Validation Workflow bridge")
    parser.add_argument("--env", type=Path, default=None, help="Path to .env.local config file")
    parser.add_argument("--check", action="store_true", help="Verify Feishu credentials and workflow.py doctor, then exit")
    args = parser.parse_args()

    cfg = load_config(args.env)
    configure_logging(cfg)

    if args.check:
        if not cfg.app_id or not cfg.app_secret:
            raise SystemExit("FEISHU_APP_ID / FEISHU_APP_SECRET not configured.")
        auth_res = verify_feishu_credentials(cfg)
        doctor_res = run_workflow_doctor(cfg)
        host_active = count_host_workflow_processes(cfg.workflow_dir)
        out = {
            "feishu_auth": auth_res,
            "inbox_dir": str(cfg.inbox_dir),
            "download_dir": str(cfg.download_dir),
            "auto_run": cfg.auto_run,
            "prepare_only": cfg.prepare_only,
            "max_workers": cfg.max_workers,
            "max_total_workflows": cfg.max_total_workflows,
            "current_host_active_workflows": host_active,
            "workflow_doctor": {
                "python": doctor_res.get("python"),
                "python_ok": doctor_res.get("python_ok"),
                "tools": doctor_res.get("tools"),
                "effective_roles": doctor_res.get("effective_roles"),
            },
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return

    bridge = FeishuWorkflowBridge(cfg)
    bridge.run_forever()


if __name__ == "__main__":
    main()
