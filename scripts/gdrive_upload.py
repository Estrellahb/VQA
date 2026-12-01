#!/usr/bin/env python3
"""Upload an archive/file to Google Drive via Drive API v3 (stdlib only) and optionally prune old copies.

Copied and adapted from science-source-curator (script/gdrive_upload.py).
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
DRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
OAUTH_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"
CHUNK_SIZE = 16 * 1024 * 1024  # 16 MiB

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_TOKEN_FILE = SCRIPT_DIR / ".gdrive_token.json"


def _guess_content_type(file_path: Path) -> str:
    name = file_path.name.lower()
    if name.endswith((".tar.gz", ".tgz", ".gz")):
        return "application/gzip"
    if name.endswith((".tar.zst", ".zst")):
        return "application/zstd"
    if name.endswith(".zip"):
        return "application/zip"
    guessed, _ = mimetypes.guess_type(str(file_path))
    return guessed or "application/octet-stream"


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: int = 60,
) -> dict:
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {method} {url}: {err_body}") from exc


def run_oauth_setup(client_secrets_path: Path, token_file: Path) -> None:
    """Interactive one-time OAuth2 Desktop App setup; stores refresh_token locally."""
    data = json.loads(client_secrets_path.read_text(encoding="utf-8"))
    cfg = data.get("installed") or data.get("web") or data
    client_id = cfg["client_id"]
    client_secret = cfg["client_secret"]
    redirect_uri = "urn:ietf:wg:oauth:2.0:oob"
    if isinstance(cfg.get("redirect_uris"), list) and cfg["redirect_uris"]:
        for uri in cfg["redirect_uris"]:
            if "localhost" in uri or "127.0.0.1" in uri:
                redirect_uri = uri
                break

    params = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": DRIVE_SCOPE,
            "access_type": "offline",
            "prompt": "consent",
        }
    )
    print("1. Open this URL in your browser and authorize Google Drive access:\n")
    print(f"   {OAUTH_AUTH_URL}?{params}\n")
    print(
        "2. If redirected to localhost, paste either the full browser URL or just the 'code' value (including '4/')."
    )
    raw_input_val = input("Enter authorization code or full redirect URL: ").strip()
    if raw_input_val.startswith("http://") or raw_input_val.startswith("https://"):
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(raw_input_val).query)
        code = qs.get("code", [""])[0].strip()
    else:
        code = urllib.parse.unquote(raw_input_val)
    if not code:
        raise SystemExit("Aborted: empty authorization code.")

    form = urllib.parse.urlencode(
        {
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }
    ).encode("utf-8")
    tok = _http_json(
        OAUTH_TOKEN_URL,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        body=form,
    )
    if "refresh_token" not in tok:
        raise RuntimeError(f"No refresh_token returned: {tok}")

    payload = {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": tok["refresh_token"],
    }
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.chmod(token_file, 0o600)
    print(f"Saved OAuth credentials to {token_file}")


def get_access_token(token_file: Path) -> str:
    """Resolve an OAuth2 access token from env vars, token file, or gcloud ADC."""
    direct = os.environ.get("GDRIVE_ACCESS_TOKEN", "").strip()
    if direct:
        return direct

    client_id = os.environ.get("GDRIVE_CLIENT_ID", "").strip()
    client_secret = os.environ.get("GDRIVE_CLIENT_SECRET", "").strip()
    refresh_token = os.environ.get("GDRIVE_REFRESH_TOKEN", "").strip()

    if not (client_id and client_secret and refresh_token) and token_file.is_file():
        saved = json.loads(token_file.read_text(encoding="utf-8"))
        client_id = saved.get("client_id", "")
        client_secret = saved.get("client_secret", "")
        refresh_token = saved.get("refresh_token", "")

    if client_id and client_secret and refresh_token:
        form = urllib.parse.urlencode(
            {
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            }
        ).encode("utf-8")
        tok = _http_json(
            OAUTH_TOKEN_URL,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=form,
        )
        return tok["access_token"]

    if os.environ.get("USE_GCLOUD_ADC") == "1" and shutil.which("gcloud"):
        out = subprocess.check_output(
            ["gcloud", "auth", "application-default", "print-access-token"],
            text=True,
        ).strip()
        if out:
            return out

    raise RuntimeError(
        f"Google Drive credentials not configured. Run:\n"
        f"  python3 {Path(__file__)} --auth /path/to/client_secret.json\n"
        f"or set GDRIVE_CLIENT_ID, GDRIVE_CLIENT_SECRET, and GDRIVE_REFRESH_TOKEN."
    )


def ensure_folder(token: str, folder_name: str, folder_id: str | None) -> str:
    """Return existing folder ID or create the target folder in My Drive."""
    if folder_id:
        return folder_id

    escaped = folder_name.replace("'", "\\'")
    q = (
        f"name = '{escaped}' and "
        "mimeType = 'application/vnd.google-apps.folder' and "
        "trashed = false"
    )
    url = f"{DRIVE_FILES_URL}?{urllib.parse.urlencode({'q': q, 'fields': 'files(id,name)', 'pageSize': 10})}"
    res = _http_json(url, headers={"Authorization": f"Bearer {token}"})
    files = res.get("files", [])
    if files:
        return files[0]["id"]

    meta = json.dumps(
        {
            "name": folder_name,
            "mimeType": "application/vnd.google-apps.folder",
        }
    ).encode("utf-8")
    created = _http_json(
        f"{DRIVE_FILES_URL}?fields=id",
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=UTF-8",
        },
        body=meta,
    )
    return created["id"]


def resumable_upload(token: str, file_path: Path, folder_id: str) -> str:
    """Upload a potentially multi-GB file using Google Drive resumable upload."""
    file_size = file_path.stat().st_size
    content_type = _guess_content_type(file_path)
    meta = json.dumps({"name": file_path.name, "parents": [folder_id]}).encode("utf-8")

    init_req = urllib.request.Request(
        f"{DRIVE_UPLOAD_URL}?uploadType=resumable&fields=id,name,size",
        data=meta,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": content_type,
            "X-Upload-Content-Length": str(file_size),
        },
    )
    with urllib.request.urlopen(init_req, timeout=60) as resp:
        upload_uri = resp.headers["Location"]

    if file_size == 0:
        req = urllib.request.Request(
            upload_uri,
            data=b"",
            method="PUT",
            headers={"Content-Length": "0"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read().decode("utf-8")
            result = json.loads(body) if body else {}
            return result.get("id", "")

    offset = 0
    with file_path.open("rb") as fh:
        while offset < file_size:
            fh.seek(offset)
            chunk = fh.read(CHUNK_SIZE)
            if not chunk:
                break
            end = offset + len(chunk) - 1
            headers = {
                "Content-Length": str(len(chunk)),
                "Content-Range": f"bytes {offset}-{end}/{file_size}",
            }

            for attempt in range(5):
                req = urllib.request.Request(
                    upload_uri, data=chunk, method="PUT", headers=headers
                )
                try:
                    with urllib.request.urlopen(req, timeout=300) as resp:
                        body = resp.read().decode("utf-8")
                        result = json.loads(body) if body else {}
                        return result.get("id", "")
                except urllib.error.HTTPError as exc:
                    if exc.code == 308:
                        range_hdr = exc.headers.get("Range", "")
                        if range_hdr.startswith("bytes=0-"):
                            offset = int(range_hdr.split("-", 1)[1]) + 1
                        else:
                            offset = end + 1
                        break
                    if exc.code in (429, 500, 502, 503, 504) and attempt < 4:
                        time.sleep(2**attempt)
                        continue
                    err = exc.read().decode("utf-8", errors="replace")
                    raise RuntimeError(
                        f"Upload failed at offset {offset} (HTTP {exc.code}): {err}"
                    ) from exc

    raise RuntimeError("Resumable upload ended without final response.")


def prune_old_files(
    token: str, folder_id: str, prefix: str, keep: int
) -> list[str]:
    """Keep the newest `keep` files matching `prefix` by name descending; delete older."""
    if keep <= 0 or not prefix:
        return []

    escaped_prefix = prefix.replace("'", "\\'")
    q = f"'{folder_id}' in parents and name contains '{escaped_prefix}' and trashed = false"
    files: list[dict] = []
    page_token: str | None = None

    while True:
        params: dict[str, str | int] = {
            "q": q,
            "fields": "nextPageToken,files(id,name)",
            "pageSize": 100,
        }
        if page_token:
            params["pageToken"] = page_token
        res = _http_json(
            f"{DRIVE_FILES_URL}?{urllib.parse.urlencode(params)}",
            headers={"Authorization": f"Bearer {token}"},
        )
        for item in res.get("files", []):
            if item["name"].startswith(prefix):
                files.append(item)
        page_token = res.get("nextPageToken")
        if not page_token:
            break

    files.sort(key=lambda f: f["name"], reverse=True)
    deleted: list[str] = []
    for old in files[keep:]:
        _http_json(
            f"{DRIVE_FILES_URL}/{old['id']}",
            method="DELETE",
            headers={"Authorization": f"Bearer {token}"},
        )
        deleted.append(old["name"])
    return deleted


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--auth",
        type=Path,
        metavar="CLIENT_SECRET_JSON",
        help="Run interactive OAuth2 setup and save refresh_token.",
    )
    parser.add_argument(
        "--token-file",
        type=Path,
        default=Path(os.environ.get("GDRIVE_TOKEN_FILE", str(DEFAULT_TOKEN_FILE))),
        help="Path to saved OAuth2 token JSON.",
    )
    parser.add_argument(
        "--file",
        type=Path,
        help="Archive or delivery file to upload.",
    )
    parser.add_argument(
        "--folder-name",
        default=os.environ.get("GDRIVE_DIR", "VQA交付"),
        help="Target folder name in Google Drive (default: VQA交付).",
    )
    parser.add_argument(
        "--folder-id",
        default=os.environ.get("GDRIVE_FOLDER_ID") or None,
        help="Optional explicit Google Drive folder ID.",
    )
    parser.add_argument(
        "--prefix",
        default=os.environ.get("ARCHIVE_PREFIX", ""),
        help="Filename prefix for retention pruning (empty disables pruning).",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=int(os.environ.get("KEEP_COUNT", "0")),
        help="Number of newest matching files to retain in the Drive folder (0 disables pruning).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate configuration and print planned actions without network calls.",
    )
    args = parser.parse_args()

    if args.auth:
        run_oauth_setup(args.auth, args.token_file)
        return 0

    if not args.file:
        parser.error("--file is required unless --auth is used.")
    if not args.dry_run and not args.file.is_file():
        print(f"Error: file not found: {args.file}", file=sys.stderr)
        return 1

    if args.dry_run:
        prune_msg = (
            f"and keep newest {args.keep} files matching '{args.prefix}*'"
            if args.keep > 0 and args.prefix
            else "(no remote pruning)"
        )
        print(
            f"[DRY-RUN] Would upload {args.file} ({_guess_content_type(args.file)}) "
            f"to Google Drive folder '{args.folder_name}' "
            f"(folder_id={args.folder_id or 'auto'}) {prune_msg}."
        )
        return 0

    token = get_access_token(args.token_file)
    folder_id = ensure_folder(token, args.folder_name, args.folder_id)
    file_id = resumable_upload(token, args.file, folder_id)
    print(f"Uploaded {args.file.name} (file_id={file_id}, folder_id={folder_id})")

    if args.keep > 0 and args.prefix:
        deleted = prune_old_files(token, folder_id, args.prefix, args.keep)
        for name in deleted:
            print(f"Deleted old remote archive: {name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
