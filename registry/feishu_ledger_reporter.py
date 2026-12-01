#!/usr/bin/env python3
"""Scheduled Feishu group reporter for server-local VQA master & sub-table registry.

- Refreshes <VQA_ROOT>/vqa_master_registry.csv and project sub-tables via server_ledger.sync_all().
- Computes a meaningful state snapshot (ignoring transient .PARTIAL byte-size jitter).
- Sends a Feishu interactive card ONLY when state changes (or --force is passed).
- Reuses /etc/vqa-notifier/config.env credentials and target chat_id without modifying vqa-notifier.service.
"""
import argparse
import datetime
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import server_ledger  # noqa: E402

CONFIG_FILE = Path(os.environ.get("VQA_NOTIFIER_ENV", "/etc/vqa-notifier/config.env"))
STATE_FILE = Path(os.environ.get("VQA_NOTIFIER_STATE", "/var/lib/vqa-notifier/ledger_report_state.json"))
CN_TZ = datetime.timezone(datetime.timedelta(hours=8))
HTTP_ROOT = os.environ.get("VQA_LEDGER_HTTP_ROOT", "https://vqa.example.invalid")


def now_cn() -> str:
    return datetime.datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S (UTC+8)")


def load_env():
    if CONFIG_FILE.is_file():
        for line in CONFIG_FILE.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip("\"'"))


def get_tenant_token(app_id: str, app_secret: str) -> str:
    req = urllib.request.Request(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        data=json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    resp = json.loads(urllib.request.urlopen(req, timeout=15).read().decode("utf-8"))
    if resp.get("code") != 0:
        raise RuntimeError(f"Feishu auth failed: {resp}")
    return resp["tenant_access_token"]


def send_feishu_card(
    token: str,
    receive_id_type: str,
    receive_id: str,
    title: str,
    template: str,
    elements: list[dict],
):
    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": template,
        },
        "elements": elements,
    }
    payload = {
        "receive_id": receive_id,
        "msg_type": "interactive",
        "content": json.dumps(card, ensure_ascii=False),
    }
    url = f"https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type={receive_id_type}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        },
        method="POST",
    )
    try:
        resp = json.loads(urllib.request.urlopen(req, timeout=20).read().decode("utf-8"))
        if resp.get("code") != 0:
            raise RuntimeError(f"Feishu send_card failed: {resp}")
        return resp
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Feishu HTTP {e.code}: {body[:400]}") from None


def build_snapshot(conn) -> dict:
    """Build deterministic snapshot of meaningful business states (no transient upload-size noise)."""
    authoring = {}
    for r in conn.execute("SELECT * FROM authoring_items ORDER BY item_key").fetchall():
        eff = r["manual_status"] or r["auto_status"]
        # Normalize label for in-progress uploads so byte-size growth doesn't trigger noisy diffs
        label = r["batch_name"] if eff == "传输中" else f"{r['batch_name']} / {r['video_name']}"
        authoring[r["item_key"]] = {
            "label": label,
            "category": r["category"],
            "batch": r["batch_name"],
            "video_id": r["video_id"] or "",
            "status": eff,
            "owner": r["owner"] or "",
        }

    validation = {}
    for r in conn.execute("SELECT * FROM validation_items ORDER BY item_key").fetchall():
        eff = r["manual_status"] or r["auto_status"]
        validation[r["item_key"]] = {
            "label": r["package_name"],
            "category": r["category"] or "",
            "batch": r["batch_group"] or "",
            "video_id": r["video_id"] or "",
            "status": eff,
            "rounds": f"A:{r['argon_rounds']}/C:{r['carbon_rounds']}/N:{r['neon_rounds']}",
            "review_rows": r["review_rows"],
            "owner": r["owner"] or "",
            "error": (r["error_summary"] or "")[:100],
        }

    snap = {"authoring": authoring, "validation": validation}
    canonical = json.dumps(snap, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {"digest": digest, "snapshot": snap}


def compute_changes(prev_snap: dict | None, curr_snap: dict) -> list[str]:
    if not prev_snap:
        return ["首次建立本机总台账基线快照"]

    changes = []
    for section, tag in (("authoring", "出题"), ("validation", "Gemini测试")):
        old_map = prev_snap.get(section) or {}
        new_map = curr_snap.get(section) or {}

        for k, nv in new_map.items():
            if k not in old_map:
                changes.append(f"➕ [{tag}] 新增 `{nv['label']}` → **{nv['status']}**")
            else:
                ov = old_map[k]
                diffs = []
                if ov.get("status") != nv.get("status"):
                    diffs.append(f"状态 `{ov.get('status')}` → **{nv.get('status')}**")
                if section == "validation" and ov.get("rounds") != nv.get("rounds"):
                    diffs.append(f"轮次 `{ov.get('rounds')}` → `{nv.get('rounds')}`")
                if ov.get("owner") != nv.get("owner"):
                    diffs.append(f"负责人 `{ov.get('owner') or '无'}` → `{nv.get('owner') or '无'}`")
                if diffs:
                    changes.append(f"🔄 [{tag}] `{nv['label']}`：" + "；".join(diffs))

        for k, ov in old_map.items():
            if k not in new_map:
                # Avoid noise when an uploading placeholder expands into individual videos
                if not k.startswith("authoring_batch::"):
                    changes.append(f"➖ [{tag}] 移除 `{ov['label']}`（原状态：{ov.get('status')}）")

    return changes


def count_by_status(items: dict) -> list[tuple[str, int]]:
    counts = {}
    for v in items.values():
        st = v["status"]
        counts[st] = counts.get(st, 0) + 1
    return sorted(counts.items(), key=lambda x: (-x[1], x[0]))


def build_card(curr_snap: dict, changes: list[str], forced: bool = False) -> tuple[str, str, list[dict]]:
    a_items = curr_snap["authoring"]
    v_items = curr_snap["validation"]

    a_counts = count_by_status(a_items)
    v_counts = count_by_status(v_items)

    blocked = [v["label"] for v in v_items.values() if "阻塞" in v["status"]]
    pending_test = [v["video_id"] or v["label"] for v in v_items.values() if v["status"] == "已审查待测试"]
    uploading_a = [v["label"] for v in a_items.values() if v["status"] == "传输中"]
    uploading_v = [v["video_id"] or v["label"] for v in v_items.values() if v["status"] == "传输中"]

    title = "📊 VQA 服务器总台账定时播报"
    if forced:
        title += "（手动触发）"
    template = "orange" if blocked else "blue"

    summary_lines = [
        f"**总条目数：{len(a_items) + len(v_items)}**（出题 `{len(a_items)}` · Gemini测试 `{len(v_items)}`）",
        "",
        "**1) 出题分表（authoring）**",
    ]
    for st, cnt in a_counts:
        summary_lines.append(f"- {st}：**{cnt}**")
    if uploading_a:
        summary_lines.append(f"- 正在上传批次：{', '.join(uploading_a)}")

    summary_lines.append("")
    summary_lines.append("**2) Gemini 测试分表（validation）**")
    for st, cnt in v_counts:
        summary_lines.append(f"- {st}：**{cnt}**")
    if pending_test:
        summary_lines.append(f"- 待入队测试编号：`{', '.join(sorted(pending_test))}`")
    if uploading_v:
        summary_lines.append(f"- 正在上传编号：`{', '.join(sorted(uploading_v))}`")
    if blocked:
        summary_lines.append(f"- ⚠️ 当前阻塞：`{', '.join(sorted(blocked))}`")

    change_lines = ["**本次状态变化**"]
    if changes:
        for c in changes[:12]:
            change_lines.append(c)
        if len(changes) > 12:
            change_lines.append(f"... 其余 {len(changes) - 12} 条变更请查看台账 CSV")
    else:
        change_lines.append("- 无状态变化（手动触发汇总）")

    link_lines = [
        "**台账下载（实时同步）**",
        f"- [总表 vqa_master_registry.csv]({HTTP_ROOT}/vqa_master_registry.csv)",
        f"- [出题分表 authoring_registry.csv]({HTTP_ROOT}/authoring/authoring_registry.csv)",
        f"- [Gemini测试分表 validation_registry.csv]({HTTP_ROOT}/VideoQA_Validation_Workflow/validation_registry.csv)",
    ]

    elements = [
        {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(summary_lines)}},
        {"tag": "hr"},
        {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(change_lines)}},
        {"tag": "hr"},
        {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(link_lines)}},
        {
            "tag": "note",
            "elements": [
                {"tag": "plain_text", "content": f"vqa 服务器整点巡检（09:00-23:00 有变化推送） · {now_cn()}"}
            ],
        },
    ]
    return title, template, elements


def load_prev_state() -> dict:
    if not STATE_FILE.is_file():
        return {}
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: dict):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def main():
    p = argparse.ArgumentParser(description="Scheduled Feishu reporter for VQA server ledger")
    p.add_argument("--force", action="store_true", help="Send card even if state has not changed")
    p.add_argument("--dry-run", action="store_true", help="Sync and render card without sending or saving state")
    args = p.parse_args()

    load_env()
    conn = server_ledger.connect()
    try:
        sync_res = server_ledger.sync_all(conn)
        curr = build_snapshot(conn)
    finally:
        conn.close()

    prev = load_prev_state()
    prev_digest = prev.get("digest")
    prev_snap = prev.get("snapshot")
    changed = prev_digest != curr["digest"]

    if not changed and not args.force:
        print(f"[{now_cn()}] synced={sync_res} | no state change (digest={curr['digest'][:12]}), silent exit.")
        return

    changes = compute_changes(prev_snap, curr["snapshot"])
    title, template, elements = build_card(curr["snapshot"], changes, forced=(args.force and not changed))

    if args.dry_run:
        print(f"[DRY-RUN] changed={changed} | title={title} | template={template}")
        for el in elements:
            if el.get("tag") == "div":
                print(el["text"]["content"])
                print("---")
        return

    app_id = os.environ.get("FEISHU_APP_ID", "").strip()
    app_secret = os.environ.get("FEISHU_APP_SECRET", "").strip()
    receive_id_type = os.environ.get("FEISHU_RECEIVE_ID_TYPE", "chat_id").strip()
    receive_id = os.environ.get("FEISHU_RECEIVE_ID", "").strip()
    if not (app_id and app_secret and receive_id):
        raise SystemExit("Missing FEISHU_APP_ID / FEISHU_APP_SECRET / FEISHU_RECEIVE_ID in /etc/vqa-notifier/config.env")

    token = get_tenant_token(app_id, app_secret)
    resp = send_feishu_card(token, receive_id_type, receive_id, title, template, elements)
    msg_id = (resp.get("data") or {}).get("message_id", "")

    save_state({
        "digest": curr["digest"],
        "snapshot": curr["snapshot"],
        "last_sent_at": now_cn(),
        "last_message_id": msg_id,
    })
    print(f"[{now_cn()}] SENT Feishu card msg_id={msg_id} | changes={len(changes)} | digest={curr['digest'][:12]}")


if __name__ == "__main__":
    main()
