"""Configuration, .env.local loading, and Mihomo proxy auto-detection."""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = PROJECT_ROOT / "config"
DEFAULT_DATA_DIR = PROJECT_ROOT / "data"


def load_dotenv_local(root: Path = PROJECT_ROOT) -> None:
    """Load key=value pairs from .env.local into os.environ without overriding existing env."""
    env_path = root / ".env.local"
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ and v != "":
            os.environ[k] = v


def _tcp_port_open(host: str, port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def detect_mihomo_proxy(explicit: str | None = None) -> str | None:
    """Return configured proxy from explicit arg/env or auto-detect local proxy port."""
    if explicit is not None:
        return explicit.strip() or None
    for env_key in ("YTDLP_PROXY", "HTTP_PROXY_FOR_API", "HTTPS_PROXY", "HTTP_PROXY"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val
    # Optional auto-probe of common local proxy ports (configurable via SOURCING_PROXY_PORTS)
    raw_ports = os.environ.get('SOURCING_PROXY_PORTS', '7890,7897')
    ports = [int(p.strip()) for p in raw_ports.split(',') if p.strip().isdigit()]
    for port in ports:
        if _tcp_port_open("127.0.0.1", port):
            return f"http://127.0.0.1:{port}"
    return None


def get_db_path(override: str | None = None) -> Path:
    if override:
        return Path(override)
    env_p = os.environ.get("SOURCING_DB_PATH", "").strip()
    if env_p:
        return Path(env_p)
    return DEFAULT_DATA_DIR / "sourcing_registry.db"


def get_download_dir(override: str | None = None) -> Path:
    if override:
        return Path(override)
    env_p = os.environ.get("SOURCING_DOWNLOAD_DIR", "").strip()
    if env_p:
        return Path(env_p)
    return DEFAULT_DATA_DIR / "downloads"


def load_json_config(filename: str) -> dict[str, Any]:
    path = CONFIG_DIR / filename
    return json.loads(path.read_text(encoding="utf-8"))


def load_quotas() -> dict[str, Any]:
    return load_json_config("quotas_subcategories.json")


def load_redlines() -> dict[str, Any]:
    return load_json_config("redlines.json")


def load_playbooks() -> dict[str, Any]:
    return load_json_config("search_playbooks.json")
