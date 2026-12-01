"""Frozen per-model transport routing; secrets are read only at execution."""
import contextlib,fcntl,os,random,re,json,threading,time
from urllib.parse import urlsplit
from pathlib import Path
from gemini import Client

MODEL_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$')
MODEL_ROLE_PREFIX = {
    'gemini-4-argon': 'ARGON',
    'gemini-4-carbon': 'CARBON',
    'gemini-4-neon': 'NEON',
}
LEGACY_URL_ENV = {
    'ARGON': 'NEON_BASE_URL',
    'CARBON': 'GEMINI_BASE_URL',
    'NEON': 'NEON_BASE_URL',
    'JUDGE': 'GEMINI_BASE_URL',
}
LEGACY_KEY_ENV = {
    'ARGON': 'NEON_API_KEY',
    'CARBON': 'GEMINI_API_KEY',
    'NEON': 'NEON_API_KEY',
    'JUDGE': 'GEMINI_API_KEY',
}
SOLVER_ENV_VARS = frozenset({
    'SOLVER_MODELS',
    'SOLVER_BASE_URL',
    'SOLVER_API_KEY',
    'SOLVER_BACKUP_BASE_URL',
    'SOLVER_BACKUP_API_KEY',
    'SOLVER_PROTOCOL',
    'SOLVER_VIDEO_MODE',
    'SOLVER_FRAME_FPS',
    'SOLVER_MAX_FRAMES',
    'SOLVER_FRAME_WIDTH',
    'SOLVER_FRAME_QUALITY',
    'SOLVER_AUTH_MODE',
    'SOLVER_USE_PROXY',
    'SOLVER_MAX_REQUEST_BYTES',
    'SOLVER_MAX_OUTPUT_TOKENS',
    'SOLVER_IDENTITY_POLICY',
    'SOLVER_RESPONSE_FORMAT',
})
ENV_VAR_NAMES = frozenset(
    {
        'GEMINI_API_KEY', 'GEMINI_BASE_URL', 'ALT_GATEWAY_API_KEY', 'NEON_API_KEY', 'NEON_BASE_URL',
        *SOLVER_ENV_VARS,
        *{f'{p}_{s}' for p in ('ARGON', 'CARBON', 'NEON', 'JUDGE', 'SOLVER')
          for s in ('BASE_URL', 'API_KEY', 'BACKUP_BASE_URL', 'BACKUP_API_KEY')},
    }
)
SECRET_ENV_NAMES = frozenset(k for k in ENV_VAR_NAMES if k.endswith('_API_KEY'))
VALID_VIDEO_MODES = frozenset({'gemini_inline', 'video_url', 'image_frames'})
VALID_RESPONSE_FORMATS = frozenset({'json_object', 'none'})


def is_valid_model_id(value):
    return isinstance(value, str) and bool(MODEL_ID_RE.fullmatch(value)) and '..' not in value


def _parse_bool(raw, default):
    text = (raw or '').strip().lower()
    if not text:
        return default
    if text in ('1', 'true', 'yes', 'on'):
        return True
    if text in ('0', 'false', 'no', 'off'):
        return False
    raise ValueError('Invalid boolean env value: ' + raw)


def _parse_int(raw, default, name, minimum=1, maximum=None):
    text = (raw or '').strip()
    if not text:
        return default
    try:
        value = int(text)
    except ValueError:
        raise ValueError(f'Invalid integer for {name}: {raw}') from None
    if value < minimum or (maximum is not None and value > maximum):
        raise ValueError(f'{name} out of range: {value}')
    return value


def _parse_float(raw, default, name, minimum=0.0, maximum=None):
    text = (raw or '').strip()
    if not text:
        return default
    try:
        value = float(text)
    except ValueError:
        raise ValueError(f'Invalid number for {name}: {raw}') from None
    if not (value > minimum) or (maximum is not None and value > maximum):
        raise ValueError(f'{name} out of range: {value}')
    return value


def _build_env_solver_route(model, env, fallback_entry=None):
    """Build a SOLVER_* route dict from env vars for a non-Gemini or SOLVER_PROTOCOL-driven model."""
    fallback_entry = fallback_entry if isinstance(fallback_entry, dict) else {}
    base_url = (env.get('SOLVER_BASE_URL') or '').strip()
    protocol = (env.get('SOLVER_PROTOCOL') or 'anthropic_messages').strip()
    if protocol not in ('openai_chat', 'gemini_native', 'anthropic_messages'):
        raise ValueError('Invalid SOLVER_PROTOCOL: ' + protocol)
    default_video_mode = 'image_frames' if protocol in ('openai_chat', 'anthropic_messages') else 'gemini_inline'
    video_mode = (env.get('SOLVER_VIDEO_MODE') or default_video_mode).strip()
    if video_mode not in VALID_VIDEO_MODES:
        raise ValueError('Invalid SOLVER_VIDEO_MODE: ' + video_mode)
    auth_mode = (env.get('SOLVER_AUTH_MODE') or 'bearer').strip()
    if auth_mode not in ('dual', 'bearer'):
        raise ValueError('Invalid SOLVER_AUTH_MODE: ' + auth_mode)
    use_proxy = _parse_bool(env.get('SOLVER_USE_PROXY'), False)
    max_request_bytes = _parse_int(env.get('SOLVER_MAX_REQUEST_BYTES'), 67108864, 'SOLVER_MAX_REQUEST_BYTES', 1024)
    response_format = (env.get('SOLVER_RESPONSE_FORMAT') or 'json_object').strip().lower()
    if response_format not in VALID_RESPONSE_FORMATS:
        raise ValueError('Invalid SOLVER_RESPONSE_FORMAT: ' + response_format)
    frame_fps = _parse_float(env.get('SOLVER_FRAME_FPS'), 1.0, 'SOLVER_FRAME_FPS', 0.0, 30.0)
    max_frames = _parse_int(env.get('SOLVER_MAX_FRAMES'), 500, 'SOLVER_MAX_FRAMES', 1, 1000)
    frame_width = _parse_int(env.get('SOLVER_FRAME_WIDTH'), 768, 'SOLVER_FRAME_WIDTH', 256, 1920)
    frame_quality = _parse_int(env.get('SOLVER_FRAME_QUALITY'), 5, 'SOLVER_FRAME_QUALITY', 2, 31)

    model_url = base_url or str(fallback_entry.get('base_url') or '').strip()
    if not model_url:
        raise ValueError(f'Set SOLVER_BASE_URL in environment or .env.local for model: {model}')
    entry = {
        'base_url': model_url,
        'base_url_env': 'SOLVER_BASE_URL',
        'protocol': protocol,
        'key_env': 'SOLVER_API_KEY',
        'auth_mode': auth_mode,
        'allow_http': model_url.startswith('http://'),
        'max_request_bytes': max_request_bytes,
        'use_proxy': use_proxy,
        'video_mode': video_mode,
    }
    if protocol == 'openai_chat':
        entry['response_format'] = response_format
    if video_mode == 'image_frames':
        entry['frame_fps'] = frame_fps
        entry['max_frames'] = max_frames
        entry['frame_width'] = frame_width
        entry['frame_quality'] = frame_quality
    return entry


def resolve_solver_setup(routes_cfg=None, settings_cfg=None, env=None, env_file=None):
    """Resolve active solver models, routes, and overrides; SOLVER_MODELS env takes precedence."""
    env = read_env_vars(ENV_VAR_NAMES, env_file) if env is None else env
    routes_cfg = dict(routes_cfg or {})
    settings_cfg = dict(settings_cfg or {})
    raw_models = (env.get('SOLVER_MODELS') or '').strip()
    if not raw_models:
        models = list(settings_cfg.get('execution_models') or [])
        resolved_routes = dict(routes_cfg)
        # Synthesize SOLVER_* routes for non-Gemini models listed in settings.json when absent from routes.json
        for model in models:
            if model not in resolved_routes and model not in MODEL_ROLE_PREFIX and (env.get('SOLVER_BASE_URL') or '').strip():
                resolved_routes[model] = _build_env_solver_route(model, env)
        return {'source': 'config', 'models': models, 'routes': validate_routes(resolved_routes) if resolved_routes else resolved_routes, 'overrides': {}}

    models = [m.strip() for m in re.split(r'[,\s]+', raw_models) if m.strip()]
    if not models or len(set(models)) != len(models) or not all(is_valid_model_id(m) for m in models):
        raise ValueError('Invalid SOLVER_MODELS value: ' + raw_models)

    protocol = (env.get('SOLVER_PROTOCOL') or 'anthropic_messages').strip()
    if protocol not in ('openai_chat', 'gemini_native', 'anthropic_messages'):
        raise ValueError('Invalid SOLVER_PROTOCOL: ' + protocol)

    resolved_routes = {}
    for model in models:
        fallback_entry = routes_cfg.get(model, {})
        # Mixed-protocol support: preserve native Gemini role routes (gemini-4-argon/neon/carbon)
        # when SOLVER_MODELS combines them with a non-Gemini SOLVER_PROTOCOL (e.g. anthropic_messages for Opus 5.5).
        if (
            model in MODEL_ROLE_PREFIX
            and isinstance(fallback_entry, dict)
            and fallback_entry.get('protocol') == 'gemini_native'
            and protocol != 'gemini_native'
        ):
            resolved_routes[model] = dict(fallback_entry)
            continue

        resolved_routes[model] = _build_env_solver_route(model, env, fallback_entry=fallback_entry)

    overrides = {}
    policy = (env.get('SOLVER_IDENTITY_POLICY') or '').strip()
    if policy:
        if policy not in ('strict', 'requested', 'report_only'):
            raise ValueError('Invalid SOLVER_IDENTITY_POLICY: ' + policy)
        overrides['solver_identity_policy'] = policy
    max_out = (env.get('SOLVER_MAX_OUTPUT_TOKENS') or '').strip()
    if max_out:
        overrides['solver_max_output_tokens'] = _parse_int(max_out, 24576, 'SOLVER_MAX_OUTPUT_TOKENS', 1)

    return {'source': 'env', 'models': models, 'routes': validate_routes(resolved_routes), 'overrides': overrides}
FAILOVER_TIMEOUT_SEC = 15
FAILOVER_MAX_TIMEOUTS = 3
FAILOVER_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})
FAILOVER_CONN_REASON_TYPES = frozenset({'ConnectionResetError', 'ConnectionRefusedError', 'RemoteDisconnected', 'SSLError', 'gaierror'})
TRANSIENT_RETRY_DELAYS = (5.0, 15.0, 30.0)
DEFAULT_GEMINI_PROCESS_CONCURRENCY = 5
DEFAULT_GEMINI_GLOBAL_CONCURRENCY = 16
DEFAULT_GEMINI_TIMEOUT_SEC = 180


def _resolve_gemini_timeout_sec(env=None):
    source = os.environ if env is None else env
    raw = (source.get('VQA_GEMINI_TIMEOUT_SEC') or '').strip()
    if not raw:
        return DEFAULT_GEMINI_TIMEOUT_SEC
    try:
        val = float(raw)
        if val > 0:
            return int(val) if val.is_integer() else val
    except (TypeError, ValueError):
        pass
    return DEFAULT_GEMINI_TIMEOUT_SEC


class _GeminiSlotLimiter:
    """In-process + cross-process fcntl file-lock semaphore for large Gemini inline-video requests.

    Prevents both a single workflow (workers=14) and 6 concurrent workflows from flooding
    relay.example.invalid / backup-relay.example.invalid simultaneously, while leaving non-Gemini routes (e.g. Opus 5.5) unthrottled.
    """

    def __init__(self, *, per_process=None, global_max=None, slots_dir=None):
        def _env_int(name, default):
            raw = (os.environ.get(name) or '').strip()
            try:
                v = int(raw)
                return max(1, v)
            except (TypeError, ValueError):
                return default

        self.per_process = max(1, int(per_process)) if per_process is not None else _env_int('VQA_GEMINI_PROCESS_CONCURRENCY', DEFAULT_GEMINI_PROCESS_CONCURRENCY)
        self.global_max = max(1, int(global_max)) if global_max is not None else _env_int('VQA_GEMINI_GLOBAL_CONCURRENCY', DEFAULT_GEMINI_GLOBAL_CONCURRENCY)
        self.slots_dir = Path(slots_dir) if slots_dir is not None else (Path(__file__).resolve().parents[1] / 'jobs' / '.gemini_slots')
        self._sem = threading.Semaphore(self.per_process)

    @contextlib.contextmanager
    def acquire(self):
        self._sem.acquire()
        lock_fd = None
        try:
            try:
                self.slots_dir.mkdir(parents=True, exist_ok=True)
                indices = list(range(self.global_max))
                while lock_fd is None:
                    random.shuffle(indices)
                    for idx in indices:
                        slot_path = self.slots_dir / f'slot_{idx}.lock'
                        fd = os.open(str(slot_path), os.O_CREAT | os.O_RDWR, 0o644)
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            lock_fd = fd
                            break
                        except BlockingIOError:
                            os.close(fd)
                    if lock_fd is None:
                        time.sleep(0.25)
            except OSError:
                # Fall back to in-process semaphore if lock directory is unwritable
                lock_fd = None
            yield
        finally:
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(lock_fd)
                except OSError:
                    pass
            self._sem.release()


_SHARED_GEMINI_LIMITER_LOCK = threading.Lock()
_SHARED_GEMINI_LIMITER = None


def get_shared_gemini_limiter():
    global _SHARED_GEMINI_LIMITER
    with _SHARED_GEMINI_LIMITER_LOCK:
        if _SHARED_GEMINI_LIMITER is None:
            _SHARED_GEMINI_LIMITER = _GeminiSlotLimiter()
        return _SHARED_GEMINI_LIMITER

def read_env_vars(names=ENV_VAR_NAMES, env_file=None):
    env=dict(os.environ)
    if env_file and Path(env_file).is_file():
        for line in Path(env_file).read_text(encoding='utf-8').splitlines():
            k,sep,v=line.strip().removeprefix('export ').partition('=')
            if sep and k in names:env[k]=v.strip().strip('\"\'')
    return env

def _normalize_url(raw_url):
    raw=(raw_url or '').strip()
    u=urlsplit(raw)
    if u.scheme not in ('https','http') or not u.netloc or u.username or u.password or u.query or u.fragment or u.path not in ('','/','/v1','/v1beta'):
        raise ValueError('Invalid endpoint URL: ' + raw)
    return raw.rstrip('/').removesuffix('/v1beta').removesuffix('/v1')

def resolve_role_config(role, default_url, default_key_env=None, env=None, env_file=None):
    env=read_env_vars(ENV_VAR_NAMES, env_file) if env is None else env
    fallback_url_env=LEGACY_URL_ENV.get(role)
    fallback_key_env=default_key_env or LEGACY_KEY_ENV.get(role)
    url=(env.get(f'{role}_BASE_URL','').strip()
         or (env.get(fallback_url_env,'').strip() if fallback_url_env else '')
         or (default_url or '').strip())
    key=(env.get(f'{role}_API_KEY','').strip()
         or (env.get(fallback_key_env,'').strip() if fallback_key_env else ''))
    b_url=env.get(f'{role}_BACKUP_BASE_URL','').strip()
    b_key=env.get(f'{role}_BACKUP_API_KEY','').strip()
    backup=(b_url, b_key) if (b_url and b_key) else None
    return url, key, backup

def resolve_judge_credentials(default_endpoint, env_file=None):
    env=read_env_vars(ENV_VAR_NAMES, env_file)
    raw_url, key, backup = resolve_role_config('JUDGE', default_endpoint, 'GEMINI_API_KEY', env=env)
    endpoint = _normalize_url(raw_url)
    norm_backup = (_normalize_url(backup[0]), backup[1]) if backup else None
    return endpoint, key, norm_backup

def resolve_judge_endpoint(default_endpoint, env_file=None, env_name='GEMINI_BASE_URL'):
    endpoint, _, _ = resolve_judge_credentials(default_endpoint, env_file=env_file)
    return endpoint

def _is_timeout_error(err):
    if isinstance(err, TimeoutError):
        return True
    if _http_status_from_error(err) is not None:
        return False
    details = getattr(err, 'transport_details', None) or {}
    reason = str(details.get('reason', '')).lower()
    if details.get('reason_type') in ('TimeoutError', 'timeout') or 'timed out' in reason or 'timeout' in reason:
        return True
    msg = str(err).lower()
    return 'timed out' in msg or 'timeout' in msg

def _http_status_from_error(err):
    details = getattr(err, 'transport_details', None) or {}
    status = details.get('http_status')
    if isinstance(status, int):
        return status
    msg = str(err)
    if msg.startswith('Gemini HTTP '):
        head = msg.removeprefix('Gemini HTTP ').split()[0]
        if head.isdigit():
            return int(head)
    return None

def _classify_failover_error(err):
    """Return (eligible, reason_label, rescue_immediately) for failover-worthy primary errors."""
    if _is_timeout_error(err):
        return True, 'timeout', False
    status = _http_status_from_error(err)
    if status in FAILOVER_HTTP_STATUSES:
        return True, f'HTTP {status}', True
    details = getattr(err, 'transport_details', None) or {}
    reason_type = details.get('reason_type')
    if isinstance(err, ConnectionError) or reason_type in FAILOVER_CONN_REASON_TYPES:
        return True, reason_type or type(err).__name__, True
    return False, None, False

def _is_large_video_body(body):
    if not isinstance(body, dict):
        return False
    encoded = json.dumps(body, ensure_ascii=False)
    head = encoded[:4096]
    return ('inlineData' in head or 'video_url' in head or 'image_url' in head or '"type": "image"' in head or '"type":"image"' in head or len(encoded) > 200_000)


def _has_inline_video_body(body):
    if not isinstance(body, dict):
        return False
    encoded = json.dumps(body, ensure_ascii=False)
    head = encoded[:4096]
    return ('inlineData' in head) and ('"video/' in head or "'video/" in head or 'video/mp4' in head)


def _is_unsupported_inline_video_error(err):
    """Detect OpenAI-compatible backup gateways rejecting Gemini inlineData video/* with HTTP 400."""
    if _http_status_from_error(err) != 400:
        return False
    details = getattr(err, 'transport_details', None) or {}
    text = (str(err) + ' ' + str(details.get('error_body', ''))).lower()
    return 'inlinedata' in text and ('unsupported' in text or 'mime type' in text)

def _requested_model_from_path(path, body=None):
    if isinstance(path, str) and '/models/' in path:
        return path.split('/models/', 1)[1].split(':', 1)[0].strip()
    if isinstance(body, dict) and isinstance(body.get('model'), str) and body['model'].strip():
        return body['model'].strip()
    return None

def _inspect_primary_payload(requested, raw):
    """Inspect a HTTP-200 JSON payload from primary for failover-worthy defects.
    Returns (kind, label) or (None, None):
      - ('fake_model', reported): explicit modelVersion/model mismatch (e.g. downgraded to flash-lite)
      - ('missing_version', 'missing_modelVersion'): non-empty candidates/choices without version (would fail strict)
      - ('wrapped_error', label): HTTP 200 wrapping an upstream error dict (e.g. code 502/500/503/429)
    """
    if not isinstance(raw, dict):
        return None, None
    err = raw.get('error')
    if isinstance(err, dict):
        code = err.get('code') or err.get('status') or 'error'
        return 'wrapped_error', f"wrapped HTTP-200 error ({code})"
    if not requested:
        return None, None
    reported = raw.get('modelVersion') or raw.get('model')
    if isinstance(reported, str) and reported.strip():
        if reported == requested or re.fullmatch(re.escape(requested) + r'-\d{4}-\d{2}-\d{2}', reported) is not None:
            return None, None
        return 'fake_model', reported
    cands = raw.get('candidates')
    if isinstance(cands, list) and len(cands) > 0:
        return 'missing_version', 'missing_modelVersion'
    choices = raw.get('choices')
    if isinstance(choices, list) and len(choices) > 0:
        return 'missing_version', 'missing_model'
    content = raw.get('content')
    if isinstance(content, list) and len(content) > 0:
        return 'missing_version', 'missing_model'
    return None, None

def _record_fake_model_failover_event(role, primary_base, backup_base, requested, reported):
    """Best-effort append of non-secret failover telemetry so vqa-notifier can push a Feishu alert."""
    try:
        import datetime
        log_path = Path(__file__).resolve().parents[1] / 'jobs' / '.fake_model_failover_events.jsonl'
        log_path.parent.mkdir(parents=True, exist_ok=True)
        ev = {
            'ts': datetime.datetime.now(datetime.timezone.utc).isoformat(),
            'role': role,
            'primary_base': str(primary_base or ''),
            'backup_base': str(backup_base or ''),
            'requested': requested,
            'reported': reported,
        }
        with log_path.open('a', encoding='utf-8') as f:
            f.write(json.dumps(ev, ensure_ascii=False) + '\n')
    except Exception:
        pass

class FailoverClient:
    """Switches from primary to backup on timeouts/5xx/fake-model, with bounded jittered backoff retries and optional slot limiting."""
    def __init__(
        self,
        role,
        primary,
        backup=None,
        *,
        timeout_sec=FAILOVER_TIMEOUT_SEC,
        max_timeouts=FAILOVER_MAX_TIMEOUTS,
        retry_delays=TRANSIENT_RETRY_DELAYS,
        slot_limiter=None,
        sleep_fn=time.sleep,
    ):
        self.role = role
        self.primary = primary
        self.backup = backup
        self.timeout_sec = timeout_sec
        self.max_timeouts = max_timeouts
        self.retry_delays = tuple(retry_delays) if retry_delays is not None else ()
        self.slot_limiter = slot_limiter
        self._sleep = sleep_fn
        self._lock = threading.Lock()
        self._timeouts = 0
        self._using_backup = False
        self._primary_blacklisted = False
        self._backup_rejects_inline_video = False
        self._thread_local = threading.local()

    @property
    def base(self):
        if self._using_backup and self.backup is not None:
            return getattr(self.backup, 'base', None)
        return getattr(self.primary, 'base', None)

    @property
    def has_unused_backup(self):
        return self.backup is not None and not self._using_backup

    def _invoke(self, client, path, body, headers, method):
        self._thread_local.last_base = getattr(client, 'base', None)
        return client.request(path, body, headers, method) if (headers is not None or method is not None) else client.request(path, body)

    def _invoke_slotted(self, client, path, body, headers, method):
        if self.slot_limiter is not None and _is_large_video_body(body):
            with self.slot_limiter.acquire():
                return self._invoke(client, path, body, headers, method)
        return self._invoke(client, path, body, headers, method)

    def _invoke_with_transient_retries(
        self,
        initial_client,
        path,
        body,
        headers,
        method,
        *,
        alt_client=None,
        allow_timeout_retry=False,
        primary_same_line_retries=0,
        initial_err=None,
    ):
        """Execute initial_client and retry transient 5xx/429/connection (and optional large-video timeout) errors with jittered backoff (slot released during sleep)."""
        total_retries = len(self.retry_delays)
        current = initial_client
        last_err = initial_err
        inline_video = _has_inline_video_body(body)
        start_attempt = 1 if initial_err is not None else 0
        if start_attempt > total_retries:
            raise last_err
        for attempt in range(start_attempt, total_retries + 1):
            if attempt > 0:
                base_delay = float(self.retry_delays[attempt - 1])
                wait_sec = base_delay * random.uniform(0.8, 1.2) if base_delay > 0.1 else base_delay
                _, reason_label, _ = _classify_failover_error(last_err) if last_err else (False, 'transient', False)
                backup_blocked = inline_video and self._backup_rejects_inline_video
                if primary_same_line_retries > 0:
                    # Stay on initial_client for the first `primary_same_line_retries` retries before trying alt_client
                    use_alt = (
                        alt_client is not None
                        and alt_client is not initial_client
                        and attempt > primary_same_line_retries
                        and not (alt_client is self.primary and self._primary_blacklisted)
                        and not (alt_client is self.backup and backup_blocked)
                    )
                else:
                    # Alternate to alt_client on odd retries unless alt_client is a blacklisted primary/backup
                    use_alt = (
                        alt_client is not None
                        and alt_client is not initial_client
                        and (attempt % 2 == 1)
                        and not (alt_client is self.primary and self._primary_blacklisted)
                        and not (alt_client is self.backup and backup_blocked)
                    )
                current = alt_client if use_alt else initial_client
                if current is self.backup and backup_blocked and self.primary is not None and not self._primary_blacklisted:
                    current = self.primary
                target_base = getattr(current, 'base', '') or ''
                print(
                    f"[Retry] {self.role} 遇瞬态错误 ({reason_label or last_err})，{wait_sec:.1f}s 后第 {attempt}/{total_retries} 次重试"
                    + (f" ({target_base})" if target_base else "") + "。",
                    flush=True,
                )
                if wait_sec > 0:
                    self._sleep(wait_sec)
            try:
                res = self._invoke_slotted(current, path, body, headers, method)
                raw_obj = res[0] if isinstance(res, tuple) and res else res
                req_model = _requested_model_from_path(path, body)
                defect_kind, defect_label = _inspect_primary_payload(req_model, raw_obj)
                retryable_fake = (
                    defect_kind == 'fake_model'
                    and (
                        '-trial' in str(defect_label or '').lower()
                        or (self.backup is not None and self._primary_blacklisted)
                    )
                )
                if (defect_kind in ('wrapped_error', 'missing_version') or retryable_fake) and attempt < total_retries:
                    if defect_kind == 'fake_model':
                        err = RuntimeError(f'Gemini HTTP 502 (modelVersion mismatch: {defect_label})')
                        err.transport_details = {'http_status': 502, 'error_body': f'modelVersion={defect_label}'}
                    else:
                        err = RuntimeError(f'Gemini HTTP 502 ({defect_label})')
                        err.transport_details = {'http_status': 502, 'error_body': defect_label}
                    last_err = err
                    continue
                return res
            except Exception as err:
                if (
                    current is self.backup
                    and _is_unsupported_inline_video_error(err)
                    and self.primary is not None
                    and not self._primary_blacklisted
                ):
                    with self._lock:
                        self._backup_rejects_inline_video = True
                    print(
                        f"[Retry] {self.role} 备线不支持 inlineData 视频 (HTTP 400)，后续视频请求禁用备线并切回主线重试。",
                        flush=True,
                    )
                    initial_client = self.primary
                    alt_client = None
                    last_err = err
                    if attempt >= total_retries:
                        raise
                    continue
                eligible, _, rescue_immediately = _classify_failover_error(err)
                retryable_timeout = allow_timeout_retry and _is_timeout_error(err)
                if not ((eligible and rescue_immediately) or retryable_timeout):
                    raise
                last_err = err
                if attempt >= total_retries:
                    raise
        raise last_err

    def request(self, path, body=None, headers=None, method=None):
        large_video = _is_large_video_body(body)
        inline_video = _has_inline_video_body(body)
        with self._lock:
            backup_usable = self.backup is not None and not (inline_video and self._backup_rejects_inline_video)
            active = self.backup if (self._using_backup and backup_usable) else self.primary
            on_primary = active is self.primary
        if not on_primary or not backup_usable:
            alt = self.primary if (not on_primary and not self._primary_blacklisted) else None
            return self._invoke_with_transient_retries(
                active,
                path,
                body,
                headers,
                method,
                alt_client=alt,
                allow_timeout_retry=large_video,
            )

        # For non-video requests, enforce the 15s failover timeout; for large video payloads keep client's read timeout.
        orig_timeout = getattr(self.primary, 'timeout', None)
        short_mode = (orig_timeout is not None) and (not large_video)
        try:
            if short_mode:
                self.primary.timeout = self.timeout_sec
            res = self._invoke_slotted(self.primary, path, body, headers, method)
            raw_obj = res[0] if isinstance(res, tuple) and res else res
            requested_model = _requested_model_from_path(path, body)
            defect_kind, defect_label = _inspect_primary_payload(requested_model, raw_obj)
            if defect_kind == 'fake_model':
                with self._lock:
                    self._using_backup = True
                    self._primary_blacklisted = True
                print(
                    f"[Failover] {self.role} 主渠道返回不匹配 modelVersion={defect_label}（请求 {requested_model}），自动切换至备选渠道并重试。",
                    flush=True,
                )
                _record_fake_model_failover_event(
                    self.role,
                    getattr(self.primary, 'base', None),
                    getattr(self.backup, 'base', None),
                    requested_model,
                    defect_label,
                )
                return self._invoke_with_transient_retries(
                    self.backup,
                    path,
                    body,
                    headers,
                    method,
                    alt_client=None,
                    allow_timeout_retry=large_video,
                )
            if defect_kind in ('wrapped_error', 'missing_version'):
                with self._lock:
                    self._timeouts += 1
                    if self._timeouts >= self.max_timeouts:
                        first_switch = not self._using_backup
                        self._using_backup = True
                    else:
                        first_switch = False
                if first_switch:
                    print(
                        f"[Failover] {self.role} 主渠道连续 {self.max_timeouts} 次异常（最近：{defect_label}），自动切换至备选渠道并重试。",
                        flush=True,
                    )
                else:
                    print(
                        f"[Failover] {self.role} 主渠道返回 {defect_label}，本次请求自动切至备选渠道重试。",
                        flush=True,
                    )
                return self._invoke_with_transient_retries(
                    self.backup,
                    path,
                    body,
                    headers,
                    method,
                    alt_client=self.primary,
                    allow_timeout_retry=large_video,
                )
            with self._lock:
                self._timeouts = 0
            return res
        except Exception as err:
            eligible, reason, rescue_immediately = _classify_failover_error(err)
            if not eligible:
                raise
            # For large-video timeouts on primary, release the slot and retry on the SAME primary
            # without permanently flipping _using_backup. For Gemini inlineData video/* payloads,
            # keep ALL retries on primary so OpenAI-compatible backups (e.g. relay.example.invalid) never abort with HTTP 400.
            if large_video and _is_timeout_error(err):
                timeout_label = f"{orig_timeout}s" if orig_timeout is not None else "read"
                same_line_retries = len(self.retry_delays) if inline_video else 2
                retry_alt = None if inline_video else self.backup
                print(
                    f"[Retry] {self.role} 主渠道大视频请求超时 ({timeout_label})，释放槽位并在主渠道优先重试（不永久切备线）。",
                    flush=True,
                )
                res = self._invoke_with_transient_retries(
                    self.primary,
                    path,
                    body,
                    headers,
                    method,
                    alt_client=retry_alt,
                    allow_timeout_retry=True,
                    primary_same_line_retries=same_line_retries,
                    initial_err=err,
                )
                with self._lock:
                    self._timeouts = 0
                return res
            with self._lock:
                self._timeouts += 1
                if self._timeouts >= self.max_timeouts:
                    first_switch = not self._using_backup
                    self._using_backup = True
                else:
                    first_switch = False
                already_switched = self._using_backup
                use_backup_now = already_switched or rescue_immediately
            if first_switch:
                print(f"[Failover] {self.role} 主渠道连续 {self.max_timeouts} 次失败（最近：{reason}），自动切换至备选渠道。", flush=True)
            elif rescue_immediately and not already_switched:
                print(f"[Failover] {self.role} 主渠道返回 {reason}，本次请求临时切至备选渠道重试。", flush=True)
            if use_backup_now:
                return self._invoke_with_transient_retries(
                    self.backup,
                    path,
                    body,
                    headers,
                    method,
                    alt_client=self.primary,
                    allow_timeout_retry=large_video,
                )
            raise
        finally:
            if short_mode and orig_timeout is not None:
                self.primary.timeout = orig_timeout

ALLOWED_ROUTE_FIELDS = frozenset({
    'base_url', 'base_url_env', 'protocol', 'key_env', 'max_request_bytes',
    'allow_http', 'auth_mode', 'use_proxy',
    'video_mode', 'frame_fps', 'max_frames', 'frame_width', 'frame_quality', 'response_format',
})


def validate_routes(routes):
    if not isinstance(routes,dict): raise ValueError('routes must be an object')
    for model,r in routes.items():
        if not is_valid_model_id(model): raise ValueError('Unknown routed model')
        if set(r) - ALLOWED_ROUTE_FIELDS: raise ValueError('Unknown route fields; never place secrets in routes')
        u=urlsplit(r['base_url'])
        if u.scheme not in (('https','http') if r.get('allow_http') is True else ('https',)) or not u.netloc or u.username or u.password or u.query or u.fragment or u.path not in ('','/','/v1','/v1beta'): raise ValueError('Invalid route URL')
        if 'base_url_env' in r and not re.fullmatch('[A-Z][A-Z0-9_]*',r['base_url_env']): raise ValueError('Invalid base_url_env variable name')
        if r.get('auth_mode','dual') not in ('dual','bearer'): raise ValueError('Unsupported authentication mode')
        if 'allow_http' in r and not isinstance(r['allow_http'],bool): raise ValueError('allow_http must be boolean')
        if 'use_proxy' in r and not isinstance(r['use_proxy'],bool): raise ValueError('use_proxy must be boolean')
        if r['protocol'] not in ('gemini_native','openai_chat','anthropic_messages'): raise ValueError('Unsupported protocol')
        if 'video_mode' in r and r['video_mode'] not in VALID_VIDEO_MODES: raise ValueError('Unsupported video_mode')
        if 'response_format' in r and r['response_format'] not in VALID_RESPONSE_FORMATS: raise ValueError('Unsupported response_format')
        if 'frame_fps' in r and (not isinstance(r['frame_fps'],(int,float)) or isinstance(r['frame_fps'],bool) or not 0 < r['frame_fps'] <= 30): raise ValueError('Invalid frame_fps')
        if 'max_frames' in r and (not isinstance(r['max_frames'],int) or isinstance(r['max_frames'],bool) or not 1 <= r['max_frames'] <= 1000): raise ValueError('Invalid max_frames')
        if 'frame_width' in r and (not isinstance(r['frame_width'],int) or isinstance(r['frame_width'],bool) or not 256 <= r['frame_width'] <= 1920): raise ValueError('Invalid frame_width')
        if 'frame_quality' in r and (not isinstance(r['frame_quality'],int) or isinstance(r['frame_quality'],bool) or not 2 <= r['frame_quality'] <= 31): raise ValueError('Invalid frame_quality')
        if not re.fullmatch('[A-Z][A-Z0-9_]*',r['key_env']): raise ValueError('Use environment variable name, not key')
        if not isinstance(r.get('max_request_bytes'),int) or r['max_request_bytes']<1024: raise ValueError('Set request byte cap')
    return routes

class RoutedClient:
    def __init__(self,default,routes,env_file=None):
        self.default=default;self.clients={}
        allowed_keys=set(ENV_VAR_NAMES) | {'VQA_GEMINI_TIMEOUT_SEC'} | {r['key_env'] for r in routes.values()} | {r['base_url_env'] for r in routes.values() if 'base_url_env' in r}
        env=read_env_vars(allowed_keys, env_file)
        effective={}
        resolved_keys={}
        resolved_backups={}
        for m,r in routes.items():
            entry=dict(r)
            role=MODEL_ROLE_PREFIX.get(m)
            if not role and (r.get('key_env') == 'SOLVER_API_KEY' or r.get('base_url_env') == 'SOLVER_BASE_URL'):
                role='SOLVER'
            if role:
                url, key, backup = resolve_role_config(role, r['base_url'], r['key_env'], env=env)
                if url != r['base_url']:
                    entry['base_url']=url
                    entry['allow_http']=url.startswith('http://')
                    if url.startswith('http://gateway.example.invalid:18620'):
                        entry['auth_mode']='bearer'
                resolved_keys[m]=key
                resolved_backups[m]=backup
            else:
                if r.get('base_url_env') and env.get(r['base_url_env'], '').strip():
                    url=env[r['base_url_env']].strip()
                    entry['base_url']=url
                    entry['allow_http']=url.startswith('http://')
                resolved_keys[m]=env.get(r['key_env'],'')
            effective[m]=entry
        self.routes=validate_routes(effective)
        for m,r in self.routes.items():
            key=resolved_keys.get(m)
            if not key:
                role=MODEL_ROLE_PREFIX.get(m) or ('SOLVER' if r.get('key_env')=='SOLVER_API_KEY' else None)
                hint=f'{role}_API_KEY (or {r["key_env"]})' if (role and f'{role}_API_KEY' != r['key_env']) else r['key_env']
                raise ValueError('Missing credential variable: '+hint)
            base=r['base_url'].rstrip('/').removesuffix('/v1beta').removesuffix('/v1')
            is_gemini_native = r.get('protocol') == 'gemini_native'
            client_kwargs = {'timeout': _resolve_gemini_timeout_sec(env)} if is_gemini_native else {}
            primary=Client(key,base,allow_http=r.get('allow_http',False),auth_mode=r.get('auth_mode','dual'),use_proxy=r.get('use_proxy',True),**client_kwargs)
            backup_info=resolved_backups.get(m)
            # Only throttle large inline-video gemini_native routes; keep anthropic_messages (Opus 5.5) unthrottled.
            limiter = get_shared_gemini_limiter() if is_gemini_native else None
            role_label = MODEL_ROLE_PREFIX.get(m) or 'SOLVER'
            if backup_info:
                b_url, b_key = backup_info
                b_base=_normalize_url(b_url)
                b_auth='bearer' if b_url.startswith('http://gateway.example.invalid:18620') else r.get('auth_mode','dual')
                backup_client=Client(b_key,b_base,allow_http=b_url.startswith('http://'),auth_mode=b_auth,use_proxy=r.get('use_proxy',True),**client_kwargs)
                self.clients[m]=FailoverClient(role_label, primary, backup_client, slot_limiter=limiter)
            else:
                self.clients[m]=FailoverClient(role_label, primary, None, slot_limiter=limiter)
    def active_base_url(self,model):
        client=self.clients.get(model,self.default)
        tl=getattr(client,'_thread_local',None)
        last=getattr(tl,'last_base',None) if tl is not None else None
        if last:
            return last
        base=getattr(client,'base',None)
        if base:
            return base
        return self.routes.get(model,{}).get('base_url')
    def has_unused_backup(self,model):
        client=self.clients.get(model,self.default)
        return bool(getattr(client,'has_unused_backup',False))
    def request(self,path,body):
        model=body.get('model') if isinstance(body,dict) else None
        if path.startswith('/v1beta/models/'):model=path.split('/models/',1)[1].split(':',1)[0]
        r=self.routes.get(model)
        if r and len(json.dumps(body).encode())>r['max_request_bytes']:raise ValueError('Request exceeds the configured route limit; use validated media within the frozen limit')
        return self.clients.get(model,self.default).request(path,body)
