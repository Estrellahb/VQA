"""Local configuration loader for the Feishu -> VideoQA Validation bridge."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import sys


BRIDGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = Path(os.environ.get("VQA_WORKFLOW_ROOT") or BRIDGE_DIR.parent).resolve()
DEFAULT_ENV_FILE = BRIDGE_DIR / ".env.local"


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
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def _bool_val(raw: str | None, default: bool) -> bool:
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _int_val(raw: str | None, default: int, minimum: int = 1, maximum: int = 64) -> int:
    if raw is None or raw.strip() == "":
        return default
    try:
        parsed = int(raw.strip())
    except ValueError:
        return default
    return max(minimum, min(maximum, parsed))


def _csv_set(raw: str | None) -> frozenset[str]:
    if not raw:
        return frozenset()
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


@dataclass(frozen=True)
class BridgeConfig:
    project_root: Path
    bridge_dir: Path
    workflow_dir: Path
    inbox_dir: Path
    jobs_dir: Path
    results_dir: Path
    ready_dir: Path
    download_dir: Path
    state_db: Path
    log_dir: Path
    python_bin: str

    app_id: str
    app_secret: str
    domain: str
    log_level: str

    auto_run: bool
    prepare_only: bool
    max_workers: int
    max_total_workflows: int
    download_workers: int
    download_timeout_sec: int
    slot_poll_sec: float

    allowed_chat_ids: frozenset[str]
    reply_enabled: bool
    upload_results: bool
    upload_max_mb: int
    http_upload_hint: str

    def ensure_dirs(self) -> None:
        for directory in (
            self.inbox_dir,
            self.jobs_dir,
            self.results_dir,
            self.ready_dir,
            self.download_dir,
            self.download_dir / "files",
            self.download_dir / "images",
            self.download_dir / "other_zips",
            self.log_dir,
            self.state_db.parent,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    def secret_values(self) -> tuple[str, ...]:
        secrets: list[str] = []
        if self.app_secret:
            secrets.append(self.app_secret)
        wf_env = parse_env_file(self.workflow_dir / ".env.local")
        for key, value in (*os.environ.items(), *wf_env.items()):
            if key.endswith(("_API_KEY", "_SECRET", "_TOKEN")) and value and len(value) >= 8:
                if value not in secrets:
                    secrets.append(value)
        return tuple(secrets)


def load_config(env_file: Path | None = None) -> BridgeConfig:
    env_path = (env_file or Path(os.environ.get("FEISHU_BRIDGE_ENV") or DEFAULT_ENV_FILE)).expanduser()
    file_env = parse_env_file(env_path)

    def get(name: str, default: str = "") -> str:
        val = os.environ.get(name)
        if val is not None and val != "":
            return val
        return file_env.get(name, default)

    project_root = Path(get("VQA_WORKFLOW_ROOT") or str(PROJECT_ROOT)).expanduser().resolve()
    workflow_dir = Path(
        get("VQA_VALIDATION_DIR") or str(project_root / "VideoQA_Validation_Workflow")
    ).expanduser().resolve()
    inbox_dir = Path(get("FEISHU_INBOX_DIR") or str(workflow_dir / "inbox")).expanduser().resolve()
    download_dir = Path(get("FEISHU_DOWNLOAD_DIR") or str(project_root / "feishu_downloads")).expanduser().resolve()
    state_db = Path(get("FEISHU_STATE_DB") or str(BRIDGE_DIR / "state.db")).expanduser().resolve()
    log_dir = Path(get("FEISHU_LOG_DIR") or str(BRIDGE_DIR / "logs")).expanduser().resolve()

    venv_python = project_root / ".venv" / "bin" / "python"
    python_bin = get("FEISHU_PYTHON_BIN") or (str(venv_python) if venv_python.is_file() else sys.executable)

    max_total = _int_val(get("FEISHU_MAX_TOTAL_WORKFLOWS"), default=3, minimum=1, maximum=8)
    max_workers = _int_val(get("FEISHU_MAX_WORKERS"), default=2, minimum=1, maximum=max_total)

    return BridgeConfig(
        project_root=project_root,
        bridge_dir=BRIDGE_DIR,
        workflow_dir=workflow_dir,
        inbox_dir=inbox_dir,
        jobs_dir=workflow_dir / "jobs",
        results_dir=workflow_dir / "results",
        ready_dir=workflow_dir / "ready",
        download_dir=download_dir,
        state_db=state_db,
        log_dir=log_dir,
        python_bin=python_bin,
        app_id=get("FEISHU_APP_ID").strip(),
        app_secret=get("FEISHU_APP_SECRET").strip(),
        domain=get("FEISHU_DOMAIN", "https://open.feishu.cn").strip().rstrip("/"),
        log_level=get("FEISHU_LOG_LEVEL", "INFO").strip().upper(),
        auto_run=_bool_val(get("FEISHU_AUTO_RUN"), default=True),
        prepare_only=_bool_val(get("FEISHU_PREPARE_ONLY"), default=False),
        max_workers=max_workers,
        max_total_workflows=max_total,
        download_workers=_int_val(get("FEISHU_DOWNLOAD_WORKERS"), default=3, minimum=1, maximum=8),
        download_timeout_sec=_int_val(get("FEISHU_DOWNLOAD_TIMEOUT_SEC"), default=300, minimum=15, maximum=1800),
        slot_poll_sec=float(get("FEISHU_SLOT_POLL_SEC", "5.0") or "5.0"),
        allowed_chat_ids=_csv_set(get("FEISHU_ALLOWED_CHAT_IDS")),
        reply_enabled=_bool_val(get("FEISHU_REPLY_ENABLED"), default=True),
        upload_results=_bool_val(get("FEISHU_UPLOAD_RESULTS"), default=True),
        upload_max_mb=_int_val(get("FEISHU_UPLOAD_MAX_MB"), default=29, minimum=1, maximum=30),
        http_upload_hint=get("FEISHU_HTTP_UPLOAD_HINT", "").strip(),
    )
