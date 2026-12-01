#!/usr/bin/env python3
"""Send a VQA delivery notification (with Google Drive link) to Feishu group chat.

Uses existing credentials from feishu_bridge/.env.local (FEISHU_APP_ID, FEISHU_APP_SECRET,
FEISHU_DOMAIN). Defaults to the active group chat discovered in feishu_bridge or
FEISHU_DELIVERY_CHAT_ID.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILE = PROJECT_ROOT / "feishu_bridge" / ".env.local"
DEFAULT_CHAT_ID = os.environ.get("FEISHU_DELIVERY_CHAT_ID", "")


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k:
            values[k] = v
    return values


def _http_json(url: str, *, method: str = "GET", headers: dict[str, str] | None = None, payload: dict | None = None) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    hdrs = dict(headers or {})
    if data is not None:
        hdrs.setdefault("Content-Type", "application/json; charset=utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {url}: {body}") from exc


def get_tenant_token(domain: str, app_id: str, app_secret: str) -> str:
    res = _http_json(
        f"{domain}/open-apis/auth/v3/tenant_access_token/internal",
        method="POST",
        payload={"app_id": app_id, "app_secret": app_secret},
    )
    if res.get("code") != 0 or not res.get("tenant_access_token"):
        raise RuntimeError(f"Feishu auth failed: {res}")
    return res["tenant_access_token"]


def resolve_chat_id(domain: str, token: str, explicit: str | None, env_vals: dict[str, str]) -> str:
    for candidate in (
        explicit,
        os.environ.get("FEISHU_DELIVERY_CHAT_ID"),
        env_vals.get("FEISHU_DELIVERY_CHAT_ID"),
        DEFAULT_CHAT_ID,
    ):
        if candidate and candidate.strip():
            return candidate.strip()
    res = _http_json(
        f"{domain}/open-apis/im/v1/chats?page_size=20",
        headers={"Authorization": f"Bearer {token}"},
    )
    items = (res.get("data") or {}).get("items") or []
    if not items:
        raise RuntimeError("No Feishu chat_id configured or discoverable.")
    return items[0]["chat_id"]


def send_text_message(domain: str, token: str, chat_id: str, text: str) -> dict:
    res = _http_json(
        f"{domain}/open-apis/im/v1/messages?receive_id_type=chat_id",
        method="POST",
        headers={"Authorization": f"Bearer {token}"},
        payload={
            "receive_id": chat_id,
            "msg_type": "text",
            "content": json.dumps({"text": text}, ensure_ascii=False),
        },
    )
    if res.get("code") != 0:
        raise RuntimeError(f"Feishu send message failed: {res}")
    return res


def send_card_message(domain: str, token: str, chat_id: str, card: dict) -> dict:
    res = _http_json(
        f"{domain}/open-apis/im/v1/messages?receive_id_type=chat_id",
        method="POST",
        headers={"Authorization": f"Bearer {token}"},
        payload={
            "receive_id": chat_id,
            "msg_type": "interactive",
            "content": json.dumps(card, ensure_ascii=False),
        },
    )
    if res.get("code") != 0:
        raise RuntimeError(f"Feishu send interactive card failed: {res}")
    return res


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV_FILE)
    parser.add_argument("--chat-id", default=None, help="Target Feishu chat_id (default: FEISHU_DELIVERY_CHAT_ID or auto-discover)")
    parser.add_argument("--text", default=None, help="Raw message text (overrides structured fields)")
    parser.add_argument("--card-json", default=None, help="Raw Feishu interactive card JSON string")
    parser.add_argument("--card-file", type=Path, default=None, help="Path to Feishu interactive card JSON file")
    parser.add_argument("--fallback-text", default="", help="Fallback text message if sending interactive card fails")
    parser.add_argument("--title", default="VQA 交付包已上传至 Google 云盘")
    parser.add_argument("--file-name", action="append", default=[], help="Uploaded file name (repeatable)")
    parser.add_argument("--drive-link", action="append", default=[], help="Direct Google Drive link for file (repeatable)")
    parser.add_argument("--folder-name", default="VQA交付")
    parser.add_argument("--folder-link", default="")
    parser.add_argument("--note", default="", help="Optional extra summary lines")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    card_payload: dict | None = None
    if args.card_file is not None:
        card_payload = json.loads(args.card_file.read_text(encoding="utf-8"))
    elif args.card_json is not None:
        card_payload = json.loads(args.card_json)

    message = ""
    if card_payload is None:
        if args.text:
            message = args.text
        else:
            lines = [f"✅ {args.title}"]
            if args.file_name:
                for idx, name in enumerate(args.file_name):
                    link = args.drive_link[idx] if idx < len(args.drive_link) else ""
                    if link:
                        lines.append(f"• 文件：{name}\n  云盘链接：{link}")
                    else:
                        lines.append(f"• 文件：{name}")
            elif args.drive_link:
                for link in args.drive_link:
                    lines.append(f"• 云盘链接：{link}")
            if args.folder_link:
                lines.append(f"• 云盘目录（{args.folder_name}）：{args.folder_link}")
            elif args.folder_name:
                lines.append(f"• 云盘目录：gdrive:{args.folder_name}")
            if args.note.strip():
                lines.append(args.note.strip())
            message = "\n".join(lines)

    env_vals = parse_env_file(args.env_file)
    app_id = os.environ.get("FEISHU_APP_ID") or env_vals.get("FEISHU_APP_ID", "")
    app_secret = os.environ.get("FEISHU_APP_SECRET") or env_vals.get("FEISHU_APP_SECRET", "")
    domain = (os.environ.get("FEISHU_DOMAIN") or env_vals.get("FEISHU_DOMAIN") or "https://open.feishu.cn").rstrip("/")

    if args.dry_run:
        target = args.chat_id or os.environ.get("FEISHU_DELIVERY_CHAT_ID") or env_vals.get("FEISHU_DELIVERY_CHAT_ID") or DEFAULT_CHAT_ID
        if card_payload is not None:
            print(f"[DRY-RUN] Would send Feishu interactive card to chat_id={target}:")
            print(json.dumps(card_payload, ensure_ascii=False, indent=2))
            if args.fallback_text.strip():
                print("\n[DRY-RUN] Fallback text:\n" + args.fallback_text.strip())
        else:
            print(f"[DRY-RUN] Would send Feishu message to chat_id={target}:\n{message}")
        return 0

    if not app_id or not app_secret:
        raise SystemExit(f"Missing FEISHU_APP_ID / FEISHU_APP_SECRET in {args.env_file}")

    token = get_tenant_token(domain, app_id, app_secret)
    chat_id = resolve_chat_id(domain, token, args.chat_id, env_vals)
    if card_payload is not None:
        try:
            res = send_card_message(domain, token, chat_id, card_payload)
            msg_id = (res.get("data") or {}).get("message_id", "")
            print(f"Sent Feishu interactive card to chat_id={chat_id} (message_id={msg_id})")
            return 0
        except Exception as exc:
            if args.fallback_text.strip():
                print(f"[WARN] Interactive card send failed ({exc}); falling back to text message.", file=sys.stderr)
                res = send_text_message(domain, token, chat_id, args.fallback_text.strip())
                msg_id = (res.get("data") or {}).get("message_id", "")
                print(f"Sent Feishu fallback text notification to chat_id={chat_id} (message_id={msg_id})")
                return 0
            raise
    res = send_text_message(domain, token, chat_id, message)
    msg_id = (res.get("data") or {}).get("message_id", "")
    print(f"Sent Feishu notification to chat_id={chat_id} (message_id={msg_id})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
