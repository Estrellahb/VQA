#!/usr/bin/env python3
"""Shared local-machine configuration for Astra QC scripts (no proxy, dynamic workspace paths)."""
from __future__ import annotations

import getpass
import json
import os
import shutil
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = Path(os.environ.get("VQA_WORKFLOW_ROOT") or SCRIPTS_DIR.parent).resolve()
ASTRA_ROOT = Path(os.environ.get("ASTRA_ROOT") or (PROJECT_ROOT / "astra_qc")).resolve()
STATE_FILE = ASTRA_ROOT / "state.json"
STATE_LOCK = ASTRA_ROOT / ".state.lock"
RUNTIME_CONFIG = ASTRA_ROOT / "runtime_config.json"

RESULTS_FOR_REVIEW = Path(
    os.environ.get("ASTRA_RESULTS_FOR_REVIEW")
    or (PROJECT_ROOT / "authoring" / "VideoQA_同事交接_20261127" / "results_for_review")
).resolve()
PREFLIGHT_SCRIPT = (PROJECT_ROOT / "videoqa-gemini-preflight" / "scripts" / "preflight.py").resolve()
BUNDLED_AUDIT_SKILL_DIR = (
    PROJECT_ROOT / "authoring" / "VideoQA_同事交接_20261127" / "workflow" / "vendor" / "videoqa-answer-audit"
).resolve()
BUNDLED_PREFLIGHT_SKILL_MD = (PROJECT_ROOT / "videoqa-gemini-preflight" / "SKILL.md").resolve()
LAUNCHER = (SCRIPTS_DIR / "launch_astra_qc.sh").resolve()
QC_MANAGER = (SCRIPTS_DIR / "qc_manager.py").resolve()

VENV_BIN = (PROJECT_ROOT / ".venv" / "bin").resolve()
PYTHON_BIN = str(VENV_BIN / "python") if (VENV_BIN / "python").is_file() else sys.executable

CURRENT_USER = getpass.getuser()
DEFAULT_PROFILE = "local"
DEFAULT_CODEX_TIMEOUT_SEC = 1800
DEFAULT_CODEX_IDLE_TIMEOUT_SEC = 300
DEFAULT_TIMEOUT_POLL_SEC = 2.0

PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


def load_runtime_config() -> dict:
    if RUNTIME_CONFIG.is_file():
        try:
            data = json.loads(RUNTIME_CONFIG.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _resolve_codex_bin(home: Path) -> Path:
    env_bin = os.environ.get("CODEX_BIN")
    if env_bin and Path(env_bin).is_file():
        return Path(env_bin).resolve()
    which_bin = shutil.which("codex")
    if which_bin:
        return Path(which_bin).resolve()
    for cand in (home / ".local" / "bin" / "codex", Path("/usr/local/bin/codex"), Path("/usr/bin/codex")):
        if cand.is_file():
            return cand
    return home / ".local" / "bin" / "codex"


def _resolve_skill_dir(codex_home: Path) -> Path:
    installed = codex_home / "skills" / "videoqa-answer-audit"
    if (installed / "SKILL.md").is_file():
        return installed
    return BUNDLED_AUDIT_SKILL_DIR


def _resolve_preflight_skill_md(codex_home: Path) -> Path:
    installed = codex_home / "skills" / "videoqa-gemini-preflight" / "SKILL.md"
    if installed.is_file():
        return installed
    return BUNDLED_PREFLIGHT_SKILL_MD


def resolve_profile(explicit: str | None = None) -> tuple[str, dict[str, str]]:
    cfg = load_runtime_config()
    profile = (explicit or os.environ.get("ASTRA_CODEX_PROFILE") or cfg.get("codex_profile") or DEFAULT_PROFILE).strip()
    if not profile:
        profile = DEFAULT_PROFILE

    home = Path.home().resolve()
    codex_home = Path(os.environ.get("CODEX_HOME") or cfg.get("codex_home") or (home / ".codex")).resolve()
    codex_bin = Path(cfg["codex_bin"]).expanduser().resolve() if cfg.get("codex_bin") else _resolve_codex_bin(home)
    audit_skill_dir = (
        Path(cfg["audit_skill_dir"]).expanduser().resolve()
        if cfg.get("audit_skill_dir")
        else _resolve_skill_dir(codex_home)
    )
    preflight_skill_md = (
        Path(cfg["preflight_skill_md"]).expanduser().resolve()
        if cfg.get("preflight_skill_md")
        else _resolve_preflight_skill_md(codex_home)
    )

    return profile, {
        "user": CURRENT_USER,
        "home": str(home),
        "codex_home": str(codex_home),
        "codex_bin": str(codex_bin),
        "audit_skill_dir": str(audit_skill_dir),
        "preflight_skill_md": str(preflight_skill_md),
    }


def resolve_timeouts(
    explicit_total: int | None = None,
    explicit_idle: int | None = None,
) -> tuple[int, int]:
    cfg = load_runtime_config()
    total_raw = (
        explicit_total
        if explicit_total is not None
        else os.environ.get("ASTRA_CODEX_TIMEOUT_SEC")
        or cfg.get("codex_timeout_sec")
        or DEFAULT_CODEX_TIMEOUT_SEC
    )
    idle_raw = (
        explicit_idle
        if explicit_idle is not None
        else os.environ.get("ASTRA_CODEX_IDLE_TIMEOUT_SEC")
        or cfg.get("codex_idle_timeout_sec")
        or DEFAULT_CODEX_IDLE_TIMEOUT_SEC
    )
    return max(0, int(total_raw)), max(0, int(idle_raw))


def build_clean_env(pcfg: dict[str, str]) -> dict[str, str]:
    """Build subprocess env for local execution without any HTTP/HTTPS/ALL proxy variables."""
    env = os.environ.copy()
    for key in PROXY_ENV_KEYS:
        env.pop(key, None)
    env["HOME"] = pcfg["home"]
    env["CODEX_HOME"] = pcfg["codex_home"]

    path_parts: list[str] = []
    if VENV_BIN.is_dir():
        path_parts.append(str(VENV_BIN))
    codex_dir = str(Path(pcfg["codex_bin"]).parent)
    if codex_dir and codex_dir not in path_parts:
        path_parts.append(codex_dir)
    for part in (env.get("PATH") or "/usr/local/bin:/usr/bin:/bin").split(os.pathsep):
        if part and part not in path_parts:
            path_parts.append(part)
    env["PATH"] = os.pathsep.join(path_parts)
    return env
