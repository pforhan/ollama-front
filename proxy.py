#!/usr/bin/env python3
"""Reverse proxy for Ollama with global rate limiting, model forcing, and API-key tiers.

Rate limit is a single global sliding window (starts per minute) for
anonymous+standard traffic. All tiers that reach upstream share the same
concurrency queue (gate) — admin/unlimited are exempt only from the 429
rate limit, not from queueing.
Client source for logs/status comes from X-Forwarded-For /
Tailscale-User-Login only when the TCP peer is loopback (Tailscale
serve/funnel), otherwise the raw peer IP — so a directly-exposed proxy
can't be spoofed via those headers."""

import argparse
import base64
import json
import os
import sys
import time
import threading
import http.client
import html
import select
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from collections import defaultdict, deque
from pathlib import Path

from common import (
    BASE_DIR,
    CONFIG_DEFAULTS as _CONFIG_DEFAULTS,
    minimize_config,
    resolve_config_path as _resolve_config_path,
)

# Back-compat alias (tests/older code may import these names from proxy).
CONFIG_DEFAULTS = _CONFIG_DEFAULTS
# Static test compatibility: defaults live in common.CONFIG_DEFAULTS, including:
# "cors_allowed_origins": []  blocked_download_paths: "/api/pull" "/api/create" "/api/copy" "/api/delete" "/api/push"
# blocked_probe_extensions: ".php" ".env" ".git"  blocked_probe_paths: "/wp-admin" "/.well-known" "/phpmyadmin"


def _build_parser():
    """CLI parser for proxy.py (also used by --help)."""
    p = argparse.ArgumentParser(
        prog="proxy.py",
        description="Reverse proxy for Ollama with rate limiting, model forcing, and API-key tiers.",
    )
    p.add_argument("--config", metavar="PATH",
                   help="config.json path (default: $OLLAMA_FRONT_CONFIG or ./config.json)")
    p.add_argument("--minimize-config", nargs="?", const="", default=None, metavar="PATH",
                   help="strip config keys equal to defaults; prints to stdout, or rewrites PATH in place")
    return p


def _parse_args(argv):
    """Parse known args; -h/--help is handled by argparse itself."""
    parser = _build_parser()
    args, _unknown = parser.parse_known_args(argv)
    return args


def _resolve_config_path(argv=None):
    """Config path: --config PATH > $OLLAMA_FRONT_CONFIG > <script-dir>/config.json."""
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--config", default=None)
    try:
        ns, _unknown = parser.parse_known_args(argv)
    except SystemExit:
        ns = argparse.Namespace(config=None)
    if ns.config:
        return Path(ns.config).resolve()
    env = os.environ.get("OLLAMA_FRONT_CONFIG")
    if env:
        return Path(env).resolve()
    return BASE_DIR / "config.json"


# Parse CLI args first so -h/--help works even if config.json is missing/invalid.
_cli = _parse_args(sys.argv[1:])
if _cli.config:
    CONFIG_PATH = Path(_cli.config).resolve()
else:
    CONFIG_PATH = _resolve_config_path(sys.argv[1:])
KEYS_PATH = BASE_DIR / "api_keys.json"

# Optional config minimization: `python proxy.py --minimize-config [path]`.
# Prints the minimized JSON (defaults stripped) to stdout. If a path is given,
# writes it back in place atomically; otherwise only prints.
if _cli.minimize_config is not None:
    _target = Path(_cli.minimize_config).resolve() if _cli.minimize_config else CONFIG_PATH
    with _target.open() as _f:
        _cfg = json.load(_f)
    _out = json.dumps(minimize_config(_cfg), indent=2) + "\n"
    if _cli.minimize_config:
        _tmp = _target.with_name(_target.name + ".tmp")
        _tmp.write_text(_out)
        _tmp.replace(_target)
        print(f"minimized {_target}", file=sys.stderr)
    else:
        sys.stdout.write(_out)
    sys.exit(0)

with CONFIG_PATH.open() as f:
    CONFIG = json.load(f)

UPSTREAM_HOST = CONFIG["upstream_host"]
UPSTREAM_PORT = CONFIG["upstream_port"]
LISTEN_HOST = CONFIG["listen_host"]
LISTEN_PORT = CONFIG["listen_port"]
FORCED_MODEL = CONFIG["forced_model"]
RATE_LIMIT = CONFIG["rate_limit_per_minute"]
# When set, cap the context window this proxy reports (e.g. /api/show
# model_info.*.context_length) and defensively cap options.num_ctx in
# forwarded requests, so clients don't ask a small machine for more than it
# can handle. 0/null/absent = no override (report what upstream reports).
_rc = CONFIG.get("reported_context_length", _CONFIG_DEFAULTS["reported_context_length"])
try:
    REPORTED_CONTEXT_LENGTH = int(_rc) if _rc else 0
except (TypeError, ValueError):
    REPORTED_CONTEXT_LENGTH = 0
if REPORTED_CONTEXT_LENGTH < 0:
    REPORTED_CONTEXT_LENGTH = 0
BLOCKED_DOWNLOAD_PATHS = set(CONFIG.get("blocked_download_paths",
                             _CONFIG_DEFAULTS["blocked_download_paths"]))
STUB_TAGS = CONFIG.get("stub_tags", _CONFIG_DEFAULTS["stub_tags"])  # answer /api/tags + /v1/models locally
TAGS_CACHE_REFRESH_SECONDS = CONFIG.get("tags_cache_refresh_seconds",
                                        _CONFIG_DEFAULTS["tags_cache_refresh_seconds"])  # background TTL
# Lightweight GETs that never load/run a model — they skip the concurrency gate.
LIGHTWEIGHT_PATHS = set(CONFIG.get("lightweight_paths",
                       _CONFIG_DEFAULTS["lightweight_paths"]))
# --- concurrency gate: serialize inference so a small box isn't oversubscribed ---
MAX_CONCURRENT = int(CONFIG.get("max_concurrent_requests", _CONFIG_DEFAULTS["max_concurrent_requests"]))
QUEUE_TIMEOUT = float(CONFIG.get("queue_timeout_seconds", _CONFIG_DEFAULTS["queue_timeout_seconds"]))
MAX_QUEUE = int(CONFIG.get("max_queue_size", _CONFIG_DEFAULTS["max_queue_size"]))
GATE_POLL_INTERVAL = 0.5  # queued waiters re-check client liveness at this cadence
LOG_REQUESTS = CONFIG.get("log_requests", _CONFIG_DEFAULTS["log_requests"])
# Plain-text body served for GET / (liveness probe). Kept as a simple string.
ROOT_RESPONSE = CONFIG.get("root_response", _CONFIG_DEFAULTS["root_response"])
if ROOT_RESPONSE is None:
    ROOT_RESPONSE = _CONFIG_DEFAULTS["root_response"]
elif not isinstance(ROOT_RESPONSE, str):
    ROOT_RESPONSE = str(ROOT_RESPONSE)
# Browsers automatically request /favicon.ico for any HTML page. Serve it
# locally with 204 No Content (there is no icon) instead of dropping it as a
# probe or proxying it upstream. The status page also declares this via
# <link rel="icon" href="data:,"> so browsers don't ask in the first place.
FAVICON_PATHS = frozenset(("/favicon.ico",))
# Path serving the local status page (handled locally, not proxied, so it
# works even when Ollama is down). Obscure by default; set to any top-level
# path outside /api/ /v1/ (e.g. "/proxy-status") in config.json.
STATUS_PATH = CONFIG.get("status_path", _CONFIG_DEFAULTS["status_path"])
if not isinstance(STATUS_PATH, str):
    STATUS_PATH = _CONFIG_DEFAULTS["status_path"]
else:
    STATUS_PATH = STATUS_PATH.strip()
    if not STATUS_PATH:
        STATUS_PATH = _CONFIG_DEFAULTS["status_path"]
    elif not STATUS_PATH.startswith("/"):
        STATUS_PATH = "/" + STATUS_PATH
    if STATUS_PATH in ("/", "/api", "/v1"):
        STATUS_PATH = _CONFIG_DEFAULTS["status_path"]
# Cap verbose logs: only log security-relevant events by default, not health checks.
LOG_PATHS = set(CONFIG.get("log_paths")) if CONFIG.get("log_paths") else None  # None = log all

# --- probe mitigation (before upstream) ---
# Invalid paths are dropped nginx-444 style (close with no reply) and never
# reach upstream, auth, rate-limit, or the concurrency gate. Three signals
# are combined in is_probe(): known probe extensions/patterns, over-long
# paths, and a strict /api/ | /v1/ prefix (plus /, the status path, and
# /favicon.ico).
MAX_PATH_LENGTH = int(CONFIG.get("max_path_length", _CONFIG_DEFAULTS["max_path_length"]))
BLOCKED_EXTENSIONS = tuple(x.lower() for x in CONFIG.get(
    "blocked_probe_extensions", _CONFIG_DEFAULTS["blocked_probe_extensions"]))
BLOCKED_PATHS = tuple(x.lower() for x in CONFIG.get(
    "blocked_probe_paths", _CONFIG_DEFAULTS["blocked_probe_paths"]))
# After this age, individual 404 records and recent probe records
# collapse into a single placeholder line so probe scans can't fill
# _stats unboundedly (default 10 minutes). Recent (bounded deque of
# 50) retains the actual probe path for this window so the owner can
# see what was rejected; by_path stays aggregated immediately.
PROBE_COLLAPSE_AFTER_SECONDS = float(
    CONFIG.get("probe_collapse_after_seconds", _CONFIG_DEFAULTS["probe_collapse_after_seconds"]))

# --- concurrency gate: at most MAX_CONCURRENT requests run inside Ollama at once.
# Exceeding requests wait in a bounded queue; overflows/timeouts get 503.
_gate_sem = threading.BoundedSemaphore(MAX_CONCURRENT)
_gate_lock = threading.RLock()  # RLock: helpers like _inc_busy nest inside lock sections
_gate_waiters = 0
_gate_busy = 0  # requests currently inside upstream (for the status page)
# Per-request detail for the status page: the same requests counted by
# _gate_busy/_gate_waiters, with method/path/tier/client + timing so the
# page shows *what* is running/queued, not just how many.
_gate_running = []  # entries holding a slot (inside upstream)
_gate_queued = []   # entries waiting for a slot, in arrival order


def _inc_busy(delta):
    global _gate_busy
    with _gate_lock:
        _gate_busy = max(0, _gate_busy + delta)


def _remove_gate_entry(entries, entry):
    """Remove entry by identity (two requests can share all field values).
    Caller must hold _gate_lock."""
    for i, e in enumerate(entries):
        if e is entry:
            del entries[i]
            return True
    return False


def _gate_snapshot():
    """Atomic (busy, queued, running-copy, queued-copy) for the status page.

    Running copies gain "elapsed" (seconds since the slot was taken);
    queued copies gain "position" (1-based arrival order) and "waiting"
    (seconds since joining the queue). Copies are safe to format outside
    the lock.
    """
    with _gate_lock:
        now_mono = time.monotonic()
        running = []
        for e in list(_gate_running):
            d = dict(e)
            base = e.get("started_mono") or e.get("queued_mono") or now_mono
            d["elapsed"] = max(0.0, now_mono - base)
            running.append(d)
        queued = []
        for i, e in enumerate(list(_gate_queued)):
            d = dict(e)
            d["position"] = i + 1
            base = e.get("queued_mono") or now_mono
            d["waiting"] = max(0.0, now_mono - base)
            queued.append(d)
        return _gate_busy, _gate_waiters, running, queued


def release_slot(entry=None):
    with _gate_lock:
        if entry is not None:
            _remove_gate_entry(_gate_running, entry)
    _inc_busy(-1)
    _gate_sem.release()


def queue_depth():
    with _gate_lock:
        return _gate_waiters


def busy_count():
    with _gate_lock:
        return _gate_busy


def needs_gate(path, method):
    """Inference paths queue for ALL tiers (admin/unlimited/standard/anonymous).
    Lightweight/info GETs do not, regardless of tier, because they never load
    a model. This is path-based, not key-based.
    /api/tags and /v1/models are stubbed upstream of the gate for non-admins
    and never reach here, but list them as lightweight for safety if stubbing
    is disabled.
    /api/show (POST) is likewise info-only: it reads the model manifest
    without running inference, so it never queues — but its `model`
    field is still forced (see MODEL_BODY_PATHS) so non-admins can only
    ever read the forced model."""
    if path in LIGHTWEIGHT_PATHS and method == "GET":
        return False
    if path == "/api/show":
        return False
    if path == "/v1/models" or path.startswith("/v1/models/"):
        return False
    return True


def _is_blocked_path(path):
    """Mutation/download paths blocked for non-admins.

    Exact match against BLOCKED_DOWNLOAD_PATHS (default: pull/create/copy/
    delete/push) plus the blob prefix: /api/blobs/<digest> carries the
    digest in the URL, so an exact-set match can never catch it."""
    if path in BLOCKED_DOWNLOAD_PATHS:
        return True
    if path == "/api/blobs" or path.startswith("/api/blobs/"):
        return True
    return False


def _max_json_body_bytes():
    """Max request body size for JSON endpoints, related to reported/context length."""
    if REPORTED_CONTEXT_LENGTH:
        # Rough budget: bytes per token * context, with floor for overhead/messages.
        return max(256 * 1024, REPORTED_CONTEXT_LENGTH * 16)
    return 1024 * 1024


def _read_chunked_body(rfile, limit=None):
    """Decode an HTTP/1.1 chunked request body.

    Returns (body_bytes_or_None, too_large_bool). On parse/IO errors returns (None, False).
    BaseHTTPRequestHandler does not decode Transfer-Encoding: chunked, so
    clients that send chunked request bodies (common with some JVM HTTP
    libraries) would otherwise be forwarded with an empty/missing body."""
    chunks = []
    total = 0
    while True:
        line = rfile.readline()
        if not line:
            return None, False
        # strip chunk extensions (";ext=...") and CRLF
        size_str = line.split(b";", 1)[0].strip()
        try:
            size = int(size_str, 16)
        except ValueError:
            return None, False
        if size == 0:
            # consume trailer headers + terminating CRLF
            while True:
                trailer = rfile.readline()
                if not trailer or trailer in (b"\r\n", b"\n"):
                    break
            break
        if limit is not None and total + size > limit:
            return None, True
        data = rfile.read(size)
        if len(data) != size:
            return None, False
        chunks.append(data)
        total += size
        # consume CRLF after chunk data
        rfile.readline()
    return b"".join(chunks), False


def _read_request_body(handler, limit=None):
    """Read request body, handling Content-Length and chunked encoding.

    Returns (body_bytes_or_None, too_large_bool)."""
    if limit is None:
        limit = _max_json_body_bytes()
    te = (handler.headers.get("Transfer-Encoding") or "").lower()
    if "chunked" in te:
        return _read_chunked_body(handler.rfile, limit=limit)
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except ValueError:
        length = 0
    if length <= 0:
        return None, False
    if limit is not None and length > limit:
        return None, True
    return handler.rfile.read(length), False


# --- probe mitigation helpers ---
# Path passed to these helpers is expected to be query-stripped
# (self.path.split("?", 1)[0]) — callers in _handle do that once.

def is_obviously_a_probe(path: str) -> bool:
    """Known probe extensions & admin-panel prefixes (TODO list)."""
    path_lower = path.lower()
    if path_lower.endswith(BLOCKED_EXTENSIONS):
        return True
    if path_lower.startswith(BLOCKED_PATHS):
        return True
    return False


def is_valid_ollama(path: str) -> bool:
    """Locally-served paths (root, status page, favicon) plus /api/ and /v1/."""
    if path in ("/", STATUS_PATH, "/api", "/v1") or path in FAVICON_PATHS:
        return True
    if path.startswith("/api/") or path.startswith("/v1/"):
        return True
    return False


def is_probe(path: str) -> bool:
    """True if path should be dropped (nginx-444) before upstream.

    Combines all three lightweight strategies: blocked extensions/paths,
    a strict max-length, and a strict valid-prefix check."""
    if len(path) > MAX_PATH_LENGTH:
        return True
    if is_obviously_a_probe(path):
        return True
    if not is_valid_ollama(path):
        return True
    return False


# --- /api/tags stub cache ---
# At startup we fetch the full tag list from Ollama (Ollama has no per-model
# filter), extract ONLY the forced model's entry, and cache it. Non-admin
# /api/tags requests replay the cached entry — no Ollama roundtrip, no queue,
# and never revealing other (blocked) models.
_tags_entry = None
_tags_entry_lock = threading.Lock()
_tags_fetched_at = 0.0


def _fetch_tags_entry():
    """Fetch /api/tags from Ollama; return the forced model's entry, or None."""
    conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=5)
    try:
        conn.request("GET", "/api/tags")
        resp = conn.getresponse()
        data = json.loads(resp.read())
        models = data.get("models", [])
        for m in models:
            # Match exact tag or bare name ("llama3.2" vs "llama3.2:latest").
            if m.get("name") == FORCED_MODEL or m.get("model") == FORCED_MODEL:
                return m
        # Some Ollama builds report ":latest" suffix; accept name without suffix.
        for m in models:
            base = (m.get("name") or "").split(":")[0]
            if base == FORCED_MODEL.split(":")[0]:
                return m
        return models[0] if models else None
    except Exception:
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _refresh_tags_cache():
    global _tags_entry, _tags_fetched_at
    entry = _fetch_tags_entry()
    if entry is not None:
        with _tags_entry_lock:
            _tags_entry = entry
            _tags_fetched_at = time.time()
    return entry


def _get_cached_tags_entry():
    # Opportunistic TTL refresh so the stub stays accurate after pulls.
    if TAGS_CACHE_REFRESH_SECONDS and time.time() - _tags_fetched_at > TAGS_CACHE_REFRESH_SECONDS:
        _refresh_tags_cache()
    with _tags_entry_lock:
        return _tags_entry


# --- /v1/models stub cache (OpenAI-compatible, like /api/tags) ---
# Same idea as tags: cache only the forced model's entry from upstream
# /v1/models so non-admins never discover other models. Reuses the tags
# TTL (TAGS_CACHE_REFRESH_SECONDS).
_v1_entry = None
_v1_entry_lock = threading.Lock()
_v1_fetched_at = 0.0


def _fetch_v1_entry():
    """Fetch /v1/models from Ollama; return forced model's entry, or None."""
    conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=5)
    try:
        conn.request("GET", "/v1/models")
        resp = conn.getresponse()
        data = json.loads(resp.read())
        models = data.get("data", [])
        for m in models:
            if m.get("id") == FORCED_MODEL:
                return m
        for m in models:
            base = (m.get("id") or "").split(":")[0]
            if base == FORCED_MODEL.split(":")[0]:
                return m
        return models[0] if models else None
    except Exception:
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _refresh_v1_cache():
    global _v1_entry, _v1_fetched_at
    entry = _fetch_v1_entry()
    if entry is not None:
        with _v1_entry_lock:
            _v1_entry = entry
            _v1_fetched_at = time.time()
    return entry


def _get_cached_v1_entry():
    if TAGS_CACHE_REFRESH_SECONDS and time.time() - _v1_fetched_at > TAGS_CACHE_REFRESH_SECONDS:
        _refresh_v1_cache()
    with _v1_entry_lock:
        return _v1_entry

# Endpoints whose JSON request body carries a "model" field.
MODEL_BODY_PATHS = (
    "/api/generate",
    "/api/chat",
    "/api/embed",
    "/api/embeddings",
    "/api/show",
    "/v1/chat/completions",
    "/v1/completions",
    "/v1/embeddings",
)

# /api/chat and /api/generate accept options.num_ctx; cap to
# REPORTED_CONTEXT_LENGTH when set so small machines aren't asked to exceed
# their limit (clients often pick num_ctx from the reported context).
_NUM_CTX_BODY_PATHS = {
    "/api/generate", "/api/chat", "/api/embed", "/api/embeddings",
    "/v1/chat/completions", "/v1/completions", "/v1/embeddings",
}

# Fixed /api/version payload to avoid leaking the real Ollama/server version.
FIXED_VERSION = {"version": "0.0.0"}

# Keep-alive value supplied to upstream for non-admin requests (client value ignored).
KEEP_ALIVE = CONFIG.get("keep_alive", _CONFIG_DEFAULTS["keep_alive"])

# CORS: only for requests whose Origin is in this allowlist. The exact request
# Origin is echoed back (never a different allowed origin), with Vary: Origin.
_raw_cors = CONFIG.get("cors_allowed_origins", _CONFIG_DEFAULTS["cors_allowed_origins"])
if isinstance(_raw_cors, list):
    CORS_ALLOWED_ORIGINS = [o for o in _raw_cors if isinstance(o, str) and o]
elif isinstance(_raw_cors, str) and _raw_cors:
    CORS_ALLOWED_ORIGINS = [_raw_cors]
else:
    CORS_ALLOWED_ORIGINS = []
_CORS_ALLOWED_SET = set(CORS_ALLOWED_ORIGINS)
CORS_ENABLED = bool(_CORS_ALLOWED_SET)

# Request option keys allowed for non-admins (others dropped).
_ALLOWED_OPTION_KEYS = {"num_ctx", "temperature", "top_p", "top_k", "seed", "stop", "num_predict"}

# Ollama response timing fields in nanoseconds; rounded up to nearest 10s for non-admins.
_RESPONSE_TIMING_FIELDS = ("total_duration", "load_duration", "prompt_eval_duration", "eval_duration")
_ROUND_TIMING_NS = 10_000_000_000  # 10 seconds in nanoseconds

# Endpoints that accept a top-level keep_alive field.
_KEEP_ALIVE_BODY_PATHS = {"/api/generate", "/api/chat", "/api/embed", "/api/embeddings"}

# Fields in model metadata that can leak build details, prompts, or local paths.
_SENSITIVE_MODEL_FIELDS = ("license", "modelfile", "template", "system")


def _cap_num_ctx(payload):
    """Cap options.num_ctx in-place when REPORTED_CONTEXT_LENGTH is set."""
    if not REPORTED_CONTEXT_LENGTH or not isinstance(payload, dict):
        return
    opts = payload.get("options")
    if isinstance(opts, dict):
        n = opts.get("num_ctx")
        if isinstance(n, (int, float)) and n > REPORTED_CONTEXT_LENGTH:
            opts["num_ctx"] = REPORTED_CONTEXT_LENGTH


def _sanitize_request_options(payload):
    """For non-admins, drop hardware/memory option flags and keep only allowed keys."""
    if not isinstance(payload, dict):
        return
    opts = payload.get("options")
    if not isinstance(opts, dict):
        return
    payload["options"] = {k: v for k, v in opts.items() if k in _ALLOWED_OPTION_KEYS}


def _set_keep_alive(payload, path):
    """Ignore client keep_alive and supply configured constant for non-admin requests."""
    if not isinstance(payload, dict) or path not in _KEEP_ALIVE_BODY_PATHS:
        return
    payload["keep_alive"] = KEEP_ALIVE


def _round_up_to_10s_ns(value):
    """Round a nanosecond duration up to the nearest 10 seconds."""
    try:
        v = int(value)
    except (TypeError, ValueError):
        return value
    if v <= 0:
        return v
    return ((v + _ROUND_TIMING_NS - 1) // _ROUND_TIMING_NS) * _ROUND_TIMING_NS


def _round_response_timings(payload):
    """Round Ollama timing fields up to nearest 10s for non-admin responses."""
    if not isinstance(payload, dict):
        return
    for key in _RESPONSE_TIMING_FIELDS:
        if key in payload:
            payload[key] = _round_up_to_10s_ns(payload[key])


def _rewrite_model_context(payload):
    """Cap reported context fields in model metadata payloads in-place.

    Handles /api/show responses (model_info.*.context_length, num_ctx in
    parameters/modelfile) and tag/model-list wrappers (models[], data[]), so
    reported max context stays consistent with config.json's reported_context_length.
    """
    if not REPORTED_CONTEXT_LENGTH or not isinstance(payload, (dict, list)):
        return
    cap = REPORTED_CONTEXT_LENGTH
    if isinstance(payload, list):
        for item in payload:
            _rewrite_model_context(item)
        return
    # Wrappers used by /api/tags and /v1/models.
    for key in ("models", "data"):
        items = payload.get(key)
        if isinstance(items, list):
            for item in items:
                _rewrite_model_context(item)
    info = payload.get("model_info")
    if isinstance(info, dict):
        for k, v in list(info.items()):
            if k.endswith(".context_length") and isinstance(v, (int, float)) and v > cap:
                info[k] = cap
    # Best-effort: cap a rendered num_ctx in parameters/modelfile text.
    import re as _re
    for key in ("parameters", "modelfile"):
        text = payload.get(key)
        if isinstance(text, str) and "num_ctx" in text:
            payload[key] = _re.sub(
                r'((?:num_ctx\s+)|(?:PARAMETER\s+num_ctx\s+))(\d+)',
                lambda m: m.group(1) + str(min(int(m.group(2)), cap)),
                text)


def _sanitize_model_info(payload):
    """Strip sensitive model metadata (paths, prompts, license text) in-place.

    Applied to /api/show (and defensively to model-list wrappers) for non-admins
    to reduce telemetry/fingerprinting. Does not alter model identity fields.
    """
    if not isinstance(payload, (dict, list)):
        return
    if isinstance(payload, list):
        for item in payload:
            _sanitize_model_info(item)
        return
    # Wrappers used by /api/tags and /v1/models.
    for key in ("models", "data"):
        items = payload.get(key)
        if isinstance(items, list):
            for item in items:
                _sanitize_model_info(item)
    for field in _SENSITIVE_MODEL_FIELDS:
        payload.pop(field, None)

_keys_lock = threading.Lock()
_keys_cache = {"mtime": 0, "data": {}}


def load_keys():
    """Reload api_keys.json when the file changes. Maps key -> tier."""
    try:
        mtime = KEYS_PATH.stat().st_mtime
    except FileNotFoundError:
        return {}
    with _keys_lock:
        if mtime != _keys_cache["mtime"]:
            with KEYS_PATH.open() as f:
                raw = json.load(f)
            # Support both {"key": "tier"} and {"tier": ["key1", ...]}
            keys = {}
            for k, v in raw.items():
                if isinstance(v, list):
                    for key in v:
                        keys[key] = k
                else:
                    keys[k] = v
            _keys_cache.update(mtime=mtime, data=keys)
        return dict(_keys_cache["data"])


def get_tier(headers):
    key = None
    auth = headers.get("Authorization", "")
    auth_lower = auth.lower()
    if auth_lower.startswith("bearer "):
        key = auth[7:].strip()
    if not key:
        key = headers.get("X-API-Key", "").strip()
    if not key:
        return None, "anonymous"  # treated as standard
    tier = load_keys().get(key)
    if tier is None:
        return key, "invalid"
    return key, tier


def _is_admin_status_auth(headers):
    """Status page auth: admin Bearer/X-API-Key, or Basic user 'admin' + admin key."""
    _key, tier = get_tier(headers)
    if tier == "admin":
        return True
    auth = headers.get("Authorization", "")
    if not auth.lower().startswith("basic "):
        return False
    token = auth.split(" ", 1)[1].strip() if " " in auth else ""
    try:
        decoded = base64.b64decode(token).decode("utf-8")
    except Exception:
        return False
    if ":" not in decoded:
        return False
    user, password = decoded.split(":", 1)
    if user != "admin":
        return False
    return load_keys().get(password) == "admin"


# --- global sliding-window rate limiter ---
# Single bucket for all anonymous+standard traffic, regardless of source IP or key.
# (Per-IP/per-key buckets were misleading behind Tailscale serve/funnel, where
# every client looks like 127.0.0.1, and leaked raw keys on the status page.)
_hits = deque()
_hits_lock = threading.Lock()

# --- observability for the status page ---
_START_TIME = time.time()
_stats_lock = threading.RLock()  # RLock: _record -> _collapse_old_404s nests
# Placeholders keep probe volume visible without one dict entry per
# random probe path. _PROBE_PLACEHOLDER is used immediately for
# dropped probes (444) in by_path aggregation, and when recent probe
# history older than PROBE_COLLAPSE_AFTER_SECONDS is collapsed;
# _COLLAPSED_404_PLACEHOLDER is used when stale 404s (older than
# PROBE_COLLAPSE_AFTER_SECONDS) are collapsed. Recent history retains
# the actual probe path for that window — the deque is bounded to 50,
# so it is practical there, unlike the unbounded by_path dict.
_PROBE_PLACEHOLDER = "<blocked-probes>"
_COLLAPSED_404_PLACEHOLDER = "<collapsed-404s>"
_stats = {
    "total_requests": 0,
    "by_status": defaultdict(int),
    "by_tier": defaultdict(int),
    "by_path": defaultdict(int),
    "by_origin": defaultdict(int),
    "blocked_pulls": 0,
    "rate_limited": 0,
    "invalid_keys": 0,
    "upstream_errors": 0,
    "queue_rejected": 0,
    "queue_timed_out": 0,
    "probes_blocked": 0,
    "collapsed_404s": 0,
    "_by_path_404_ts": {},  # path -> last-seen ts, for 404 paths only
    "first_request": None,
    "last_request": None,
    "recent": deque(maxlen=50),
}


def _collapse_old_404s(now=None):
    """Collapse 404 and probe history older than PROBE_COLLAPSE_AFTER_SECONDS.

    Mutates _stats (caller need not hold the lock): stale by_path entries
    are merged into _COLLAPSED_404_PLACEHOLDER and stale recent 404
    entries into a single placeholder line. Stale recent 444 entries
    (which retain the actual path for this window — see _record) are
    merged into _PROBE_PLACEHOLDER. by_path for 444 stays aggregated
    immediately so scans can't add one dict key per request. Triggered
    lazily from _record() and _serve_status() — no background thread
    needed."""
    now = time.time() if now is None else now
    cutoff = now - PROBE_COLLAPSE_AFTER_SECONDS
    with _stats_lock:
        ts_map = _stats.get("_by_path_404_ts")
        if ts_map is not None:
            old = [p for p, ts in ts_map.items()
                   if ts < cutoff and p not in (_PROBE_PLACEHOLDER,
                                                _COLLAPSED_404_PLACEHOLDER)]
            if old:
                total = 0
                for p in old:
                    total += _stats["by_path"].pop(p, 0)
                    del ts_map[p]
                if total:
                    _stats["by_path"][_COLLAPSED_404_PLACEHOLDER] += total
                    _stats["collapsed_404s"] += total
        recent = _stats["recent"]
        if recent:
            kept = []
            old_404 = []
            old_probe = []
            for entry in recent:
                ts = entry.get("ts")
                path = entry.get("path")
                if (ts is not None and ts < cutoff
                        and path not in (_PROBE_PLACEHOLDER,
                                          _COLLAPSED_404_PLACEHOLDER)):
                    if entry.get("status") == 404:
                        old_404.append(entry)
                        continue
                    if entry.get("status") == 444:
                        old_probe.append(entry)
                        continue
                kept.append(entry)
            if old_404:
                # Merge with any existing collapsed line so history keeps
                # a single collapsed entry, not one per collapse batch.
                existing = [e for e in kept
                            if e.get("path") == _COLLAPSED_404_PLACEHOLDER]
                kept = [e for e in kept
                        if e.get("path") != _COLLAPSED_404_PLACEHOLDER]
                merged_count = len(old_404) + sum(
                    e.get("count") or 1 for e in existing)
                merged_ts = max([e["ts"] for e in old_404] +
                                [e["ts"] for e in existing if e.get("ts") is not None])
                merged_time = next((e["time"] for e in (old_404 + existing)
                                    if e.get("ts") == merged_ts), "")
                kept.append({
                    "time": merged_time,
                    "ts": merged_ts,
                    "method": "",
                    "path": _COLLAPSED_404_PLACEHOLDER,
                    "status": 404,
                    "tier": "-",
                    "duration": 0,
                    "count": merged_count,
                })
            if old_probe:
                # Merge with any existing probe line so history keeps a
                # single blocked-probes entry, not one per collapse batch.
                existing = [e for e in kept
                            if e.get("path") == _PROBE_PLACEHOLDER]
                kept = [e for e in kept
                        if e.get("path") != _PROBE_PLACEHOLDER]
                merged_count = len(old_probe) + sum(
                    e.get("count") or 1 for e in existing)
                merged_ts = max([e["ts"] for e in old_probe] +
                                [e["ts"] for e in existing if e.get("ts") is not None])
                merged_time = next((e["time"] for e in (old_probe + existing)
                                    if e.get("ts") == merged_ts), "")
                kept.append({
                    "time": merged_time,
                    "ts": merged_ts,
                    "method": "",
                    "path": _PROBE_PLACEHOLDER,
                    "status": 444,
                    "tier": "-",
                    "duration": 0,
                    "count": merged_count,
                })
            if old_404 or old_probe:
                _stats["recent"] = deque(kept, maxlen=50)


def _record(path, tier, status, duration, origin=None):
    now = time.time()
    with _stats_lock:
        _stats["total_requests"] += 1
        _stats["by_status"][status] += 1
        _stats["by_tier"][tier] += 1
        if origin:
            safe_origin = str(origin).replace("\n", " ").replace("\r", " ")[:200]
        else:
            safe_origin = "(none)"
        _stats["by_origin"][safe_origin] += 1
        # Dropped probes: by_path aggregates immediately so a scan can't
        # add one dict key per request, but recent history (bounded deque
        # of 50) retains the actual path for PROBE_COLLAPSE_AFTER_SECONDS
        # so the owner can see what was rejected; _collapse_old_404s()
        # merges stale entries into the placeholder after that window.
        if status == 444:
            _stats["by_path"][_PROBE_PLACEHOLDER] += 1
            _stats["probes_blocked"] += 1
            stored_path = path[:MAX_PATH_LENGTH].replace("\n", " ").replace("\r", " ")
        else:
            _stats["by_path"][path] += 1
            if status == 404:
                _stats["_by_path_404_ts"][path] = now
            stored_path = path
        if status == 401:
            _stats["invalid_keys"] += 1
        elif status == 403:
            _stats["blocked_pulls"] += 1
        elif status == 429:
            _stats["rate_limited"] += 1
        elif status == 503:
            _stats["queue_rejected"] += 1
        elif status >= 500:
            _stats["upstream_errors"] += 1
        if _stats["first_request"] is None:
            _stats["first_request"] = now
        _stats["last_request"] = now
        _stats["recent"].appendleft({
            "time": time.strftime("%H:%M:%S", time.localtime(now)),
            "ts": now,
            "method": "",
            "path": stored_path,
            "status": status,
            "tier": tier,
            "duration": round(duration, 3),
        })
    _collapse_old_404s(now)


def _rate_snapshot():
    """(used, limit) for the single global window (anonymous+standard)."""
    now = time.monotonic()
    with _hits_lock:
        # Non-destructive count: GET <status_path> shouldn't mutate the limiter.
        # Only rate_limited() prunes expired starts.
        used = sum(1 for t in _hits if now - t <= 60)
    return used, RATE_LIMIT


def rate_limited():
    now = time.monotonic()
    with _hits_lock:
        while _hits and now - _hits[0] > 60:
            _hits.popleft()
        if len(_hits) >= RATE_LIMIT:
            return True
        _hits.append(now)
        return False


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    _status = 0
    _wait_seconds = 0.0
    _holds_slot = False
    _gate_entry = None
    _client_gone = False

    def _client_ip(self):
        """Real source IP for logging/status.

        When Tailscale serve/funnel is in front, tailscaled opens a new
        loopback TCP connection, so client_address is always 127.0.0.1/::1
        and the original IP is in X-Forwarded-For. Trust that header only
        when the peer is loopback — otherwise anyone who can reach the proxy
        directly could forge it.
        """
        peer = self.client_address[0]
        if peer in ("127.0.0.1", "::1"):
            xff = self.headers.get("X-Forwarded-For", "").strip()
            if xff:
                first = xff.split(",")[0].strip()
                if first:
                    return first
        return peer

    def _client_label(self):
        """Display label for logs / the status page: Tailscale login + IP when available.

        Prefer Tailscale-User-Login (tailnet serve only) because it's a stable
        human identity vs a 100.x IP. Same loopback-only trust rule as _client_ip.
        """
        peer = self.client_address[0]
        if peer in ("127.0.0.1", "::1"):
            login = self.headers.get("Tailscale-User-Login", "").strip()
            if login:
                ip = self._client_ip()
                return f"{login} ({ip})" if ip and ip != login else login
        return self._client_ip()

    def _log(self, path, tier, extra=""):
        if not LOG_REQUESTS:
            return
        if LOG_PATHS is not None and path not in LOG_PATHS:
            return
        # One compact line per request: IP, method, path, status, tier.
        # No headers/bodies logged — keeps volume + SSD wear minimal.
        wait_note = f" waited={self._wait_seconds}s" if self._wait_seconds else ""
        if self._client_gone:
            extra += " client-disconnected"
        print(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {self._client_label()} "
              f"{self.command} {path} -> {self._status} tier={tier}{extra}{wait_note}", flush=True)

    def _is_client_alive(self):
        # Non-blocking peek: if the client closed the socket, select() is readable
        # and recv(MSG_PEEK) reports EOF. Does not consume anything.
        try:
            if select.select([self.connection], [], [], 0)[0]:
                if self.connection.recv(1, socket.MSG_PEEK) == b"":
                    self._client_gone = True
                    return False
        except (OSError, ValueError):
            self._client_gone = True
            return False
        return True

    def _cors_origin_header(self):
        return getattr(self, "_cors_origin", None)

    def _apply_cors(self, preflight=False):
        origin = self._cors_origin_header()
        if not origin:
            return
        self.send_header("Access-Control-Allow-Origin", origin)
        if preflight:
            req_headers = self.headers.get("Access-Control-Request-Headers")
            allow_headers = req_headers if req_headers else "Content-Type, Authorization, Accept"
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, PATCH, HEAD, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", allow_headers)
            self.send_header("Access-Control-Max-Age", "86400")
            self.send_header("Vary", "Origin, Access-Control-Request-Method, Access-Control-Request-Headers")
        else:
            self.send_header("Access-Control-Expose-Headers", "*")
            self.send_header("Vary", "Origin")

    def _send_upstream_headers(self, resp_headers):
        """Forward upstream headers, normalizing CORS when configured."""
        skip = {"transfer-encoding", "connection", "content-length"}
        vary_parts = []
        origin = self._cors_origin_header()
        for k, v in resp_headers:
            kl = k.lower()
            if kl in skip:
                continue
            if CORS_ENABLED and kl.startswith("access-control-"):
                continue
            if kl == "vary":
                vary_parts.extend([p.strip() for p in v.split(",") if p.strip()])
                continue
            self.send_header(k, v)
        if origin:
            if not any(p.lower() == "origin" for p in vary_parts):
                vary_parts.append("Origin")
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Expose-Headers", "*")
        if vary_parts:
            seen = set()
            merged = []
            for p in vary_parts:
                key = p.lower()
                if key not in seen:
                    seen.add(key)
                    merged.append(p)
            self.send_header("Vary", ", ".join(merged))

    def _serve_cors_preflight(self):
        self._status = 204
        try:
            self.send_response(204)
            self._apply_cors(preflight=True)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
        except (BrokenPipeError, ConnectionResetError, OSError):
            self._client_gone = True

    def _serve_stub_tags(self):
        # Replay the cached real entry for the forced model (fetched at startup).
        # Only the forced model is ever visible to non-admins, so they can never
        # discover unblocked models or trigger a download by requesting one.
        entry = _get_cached_tags_entry()
        if entry is None:
            # Fallback: Ollama unreachable at startup — serve an empty list.
            entry = {"name": FORCED_MODEL, "model": FORCED_MODEL,
                     "modified_at": "2026-01-01T00:00:00Z", "size": 0, "digest": "",
                     "details": {"family": "stub", "parameter_size": ""}}
        elif REPORTED_CONTEXT_LENGTH:
            entry = json.loads(json.dumps(entry))
            _rewrite_model_context(entry)
        self._status = 200
        self._respond(200, {"models": [entry]})

    def _serve_stub_v1_models(self):
        entry = _get_cached_v1_entry()
        if entry is None:
            entry = {"id": FORCED_MODEL, "object": "model",
                     "created": 0, "owned_by": "library"}
        elif REPORTED_CONTEXT_LENGTH:
            entry = json.loads(json.dumps(entry))
            _rewrite_model_context(entry)
        self._status = 200
        self._respond(200, {"object": "list", "data": [entry]})

    def _serve_stub_v1_model(self):
        # Single-model GET: always return the forced model (like show forcing).
        entry = _get_cached_v1_entry()
        if entry is None:
            entry = {"id": FORCED_MODEL, "object": "model",
                     "created": 0, "owned_by": "library"}
        elif REPORTED_CONTEXT_LENGTH:
            entry = json.loads(json.dumps(entry))
            _rewrite_model_context(entry)
        self._status = 200
        self._respond(200, entry)

    def _serve_fixed_version(self):
        self._status = 200
        self._respond(200, FIXED_VERSION)

    def _serve_stub_ps(self):
        # Non-admins get no visibility into which models are loaded/running.
        self._status = 200
        self._respond(200, {"models": []})

    def _serve_root(self):
        self._status = 200
        try:
            body = ROOT_RESPONSE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._apply_cors()
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                self._client_gone = True
        except (BrokenPipeError, ConnectionResetError, OSError):
            self._client_gone = True

    def _serve_favicon(self):
        """204 No Content: the proxy serves no favicon.

        Browsers request /favicon.ico automatically for HTML pages. Answering
        locally keeps that check out of the probe counter and off the
        upstream; the status page declares the same via its icon link."""
        self._status = 204
        try:
            self.send_response(204)
            # 204 must not carry a body or Content-Length; close so HTTP/1.1
            # clients don't wait for one.
            self.send_header("Cache-Control", "no-store")
            self._apply_cors()
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
        except (BrokenPipeError, ConnectionResetError, OSError):
            self._client_gone = True

    def _drop_probe(self, path):
        """Nginx-444: close with no reply, no Server hint, no upstream.

        by_path aggregates via the placeholder, but recent history
        retains the actual path for PROBE_COLLAPSE_AFTER_SECONDS."""
        self._status = 444
        self.close_connection = True
        _record(path, "anonymous", 444, 0.0, origin=getattr(self, "_origin", None))
        with _stats_lock:
            if _stats["recent"]:
                _stats["recent"][0]["method"] = self.command
        if LOG_REQUESTS:
            safe = path[:MAX_PATH_LENGTH].replace("\n", " ").replace("\r", " ")
            print(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {self._client_label()} "
                  f"{self.command} {safe} -> 444 probe-dropped", flush=True)
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.connection.close()
        except OSError:
            pass

    def _enter_gate(self, path, tier):
        """Block until a concurrency slot frees; False if queue full, timed out, or client gone.

        Universal gate: every tier queues here (no per-key exemption). Only
        lightweight GETs — and POST /api/show, which never runs inference —
        skip it via needs_gate()."""
        if not needs_gate(path, self.command):
            return True  # lightweight info endpoint: no slot taken
        global _gate_waiters
        # One entry per gated request, tracked in _gate_running/_gate_queued
        # (and removed by _handle via release_slot) so the status page shows detail.
        entry = {
            "method": self.command,
            "path": path,
            "tier": tier,
            "client": self._client_label(),
            "queued_at": time.time(),
            "queued_mono": time.monotonic(),
            "started_at": None,
            "started_mono": None,
            "wait_seconds": 0.0,
        }
        self._gate_entry = entry
        # fast-path: no waiting if a slot is free, don't count as waiter
        if _gate_sem.acquire(blocking=False):
            entry["started_at"] = time.time()
            entry["started_mono"] = time.monotonic()
            with _gate_lock:
                _gate_running.append(entry)
                _inc_busy(1)
            self._holds_slot = True
            return True
        with _gate_lock:
            if _gate_waiters >= MAX_QUEUE:
                self._gate_entry = None
                self._status = 503
                self._respond(503, {"error": f"proxy busy: queue full (max {MAX_QUEUE} waiting, {MAX_CONCURRENT} running)"})
                _record(path, tier, 503, 0.0, origin=getattr(self, "_origin", None))
                return False
            _gate_waiters += 1
            _gate_queued.append(entry)
        t0 = time.monotonic()
        deadline = t0 + QUEUE_TIMEOUT
        try:
            got = False
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                # Poll in short slices so a client that disconnects while
                # queued bails promptly instead of occupying a queue entry
                # until the full queue timeout expires.
                slice_timeout = min(GATE_POLL_INTERVAL, remaining)
                if _gate_sem.acquire(timeout=slice_timeout):
                    got = True
                    break
                if time.monotonic() >= deadline:
                    break
                if not self._is_client_alive():
                    self._status = 503
                    self._log(path, tier, f" {round(time.monotonic() - t0, 3)}s queued-disconnected")
                    # Best-effort: the socket is already dead, so _respond's
                    # write will fail harmlessly and set _client_gone (already
                    # set by _is_client_alive). Still call it for consistent
                    # 503 semantics + queue_rejected accounting.
                    self._respond(503, {"error": "proxy busy: client disconnected while queued"})
                    _record(path, tier, 503, time.monotonic() - t0, origin=getattr(self, "_origin", None))
                    return False
            if got:
                entry["started_at"] = time.time()
                entry["started_mono"] = time.monotonic()
                entry["wait_seconds"] = max(0.0, entry["started_mono"] - entry["queued_mono"])
                with _gate_lock:
                    _remove_gate_entry(_gate_queued, entry)
                    _gate_running.append(entry)
                    _inc_busy(1)
                self._holds_slot = True
            else:
                self._gate_entry = None
                self._status = 503
                self._respond(503, {"error": f"proxy busy: timed out after {int(QUEUE_TIMEOUT)}s waiting (limit {MAX_CONCURRENT} concurrent)"})
                _record(path, tier, 503, time.monotonic() - t0, origin=getattr(self, "_origin", None))
            return got
        finally:
            self._wait_seconds = round(time.monotonic() - t0, 3)
            with _gate_lock:
                _gate_waiters -= 1
                _remove_gate_entry(_gate_queued, entry)

    def _handle(self):
        self._origin = self.headers.get("Origin")
        self._cors_origin = self._origin if (CORS_ENABLED and self._origin in _CORS_ALLOWED_SET) else None
        # Probe mitigation, before auth / rate-limit / gate / upstream:
        # invalid paths get an nginx-444 drop (no reply, no upstream).
        _req_path = self.path.split("?", 1)[0]
        path = _req_path
        if is_probe(_req_path):
            self._drop_probe(_req_path)
            return
        start = time.monotonic()
        # CORS preflight: answer locally for allowed origins on valid paths.
        if (self._cors_origin and self.command == "OPTIONS"
                and self.headers.get("Access-Control-Request-Method")):
            self._serve_cors_preflight()
            duration = time.monotonic() - start
            self._log(path, "anonymous", f" {round(duration, 3)}s cors-preflight")
            _record(path, "anonymous", 204, duration, origin=self._origin)
            with _stats_lock:
                if _stats["recent"]:
                    _stats["recent"][0]["method"] = self.command
            return
        # Root liveness probe: plain-text, no upstream call, no queue.
        if self.path.split("?", 1)[0] == "/" and self.command == "GET":
            self._serve_root()
            _record("/", "anonymous", 200, 0.0, origin=self._origin)
            return
        # Favicon check: browsers request /favicon.ico for any HTML page.
        # Serve it locally with 204 so it is never dropped as a probe or
        # proxied upstream. Also declared in the status page's <head>.
        if _req_path in FAVICON_PATHS and self.command in ("GET", "HEAD"):
            self._serve_favicon()
            _record(_req_path, "anonymous", 204, 0.0, origin=self._origin)
            return
        # Status page is handled locally (admin-only). Supports browser Basic auth
        # (user "admin", password = any admin API key) and admin Bearer/X-API-Key.
        if self.path.split("?", 1)[0] == STATUS_PATH and self.command == "GET":
            if not _is_admin_status_auth(self.headers):
                self._status = 401
                body = b'{"error":"authentication required"}'
                try:
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("WWW-Authenticate", 'Basic realm="ollama-front status"')
                    self.send_header("Content-Length", str(len(body)))
                    self._apply_cors()
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    self._client_gone = True
                _record(STATUS_PATH, "anonymous", 401, 0.0, origin=self._origin)
                return
            self._serve_status()
            return
        # Stub /api/tags locally: non-admins only ever see the forced model.
        # Answers instantly, never hits Ollama, never queues. Admins see the real list.
        # Served before auth/rate-limit (legacy behavior): stubs never consume quota.
        if path == "/api/tags" and STUB_TAGS:
            key0, tier0 = get_tier(self.headers)
            if tier0 != "admin":
                self._serve_stub_tags()
                _record("/api/tags", tier0, 200, 0.0, origin=self._origin)
                return
        # Stub /v1/models and /v1/models/:id locally (same idea as tags).
        if STUB_TAGS and (path == "/v1/models" or path.startswith("/v1/models/")):
            key0, tier0 = get_tier(self.headers)
            if tier0 != "admin":
                if path == "/v1/models":
                    self._serve_stub_v1_models()
                else:
                    self._serve_stub_v1_model()
                _record(path, tier0, 200, 0.0, origin=self._origin)
                return
        key, tier = get_tier(self.headers)

        if tier == "invalid":
            self._status = 401
            self._respond(401, {"error": "invalid api key"})
            return

        # Block mutations/downloads for non-admins (pull/create/copy/delete/
        # push/blobs) — they carry arbitrary model names/digests and forcing
        # would be unsafe (e.g. /api/create would overwrite the forced model).
        if _is_blocked_path(path) and tier != "admin":
            self._status = 403
            self._respond(403, {"error": f"{path} is disabled"})
            return

        # Rate limit anonymous + standard globally (admin/unlimited exempt from 429,
        # but NOT from the queue below — everyone hits the gate).
        if tier in ("anonymous", "standard"):
            if rate_limited():
                self._status = 429
                self._respond(429, {"error": f"rate limit exceeded ({RATE_LIMIT}/min)"})
                return

        # Telemetry lockdown: fixed version for all, and hide running-model
        # state (/api/ps) from non-admins. Handled locally, never upstream.
        # Placed after auth/block/rate-limit so invalid keys still 401 and
        # lightweight probes/stubs still consume the global anon/standard quota.
        if path == "/api/version" and self.command == "GET":
            self._serve_fixed_version()
            _record(path, tier, 200, 0.0, origin=self._origin)
            return
        if path == "/api/ps" and self.command == "GET" and tier != "admin":
            self._serve_stub_ps()
            _record(path, tier, 200, 0.0, origin=self._origin)
            return

        body, body_too_large = _read_request_body(self)
        self._body_consumed = True
        if body_too_large:
            self._status = 413
            self._respond(413, {"error": "request body too large"})
            _record(path, tier, 413, 0.0, origin=self._origin)
            return

        # Concurrency gate: hold a slot for the whole upstream exchange.
        # Universal — every tier (admin/unlimited/standard/anonymous) queues here;
        # only lightweight GETs and POST /api/show skip it (path-based, see
        # needs_gate), and /, the status page, non-admin /api/tags stub never reach here.
        if not self._enter_gate(path, tier):
            return
        try:
            # Force model, restrict options, and override keep_alive for non-admins;
            # cap requested num_ctx when configured.
            if tier != "admin" and body and path in MODEL_BODY_PATHS:
                try:
                    payload = json.loads(body)
                    if isinstance(payload, dict):
                        payload["model"] = FORCED_MODEL
                        if path in _NUM_CTX_BODY_PATHS:
                            _sanitize_request_options(payload)
                            _cap_num_ctx(payload)
                        _set_keep_alive(payload, path)
                        body = json.dumps(payload).encode()
                except (json.JSONDecodeError, UnicodeDecodeError):
                    pass
            elif tier != "admin" and body and path in _KEEP_ALIVE_BODY_PATHS:
                # Non-model endpoints that still accept keep_alive: enforce constant.
                try:
                    payload = json.loads(body)
                    if isinstance(payload, dict) and "keep_alive" in payload:
                        _set_keep_alive(payload, path)
                        body = json.dumps(payload).encode()
                except (json.JSONDecodeError, UnicodeDecodeError):
                    pass
            elif REPORTED_CONTEXT_LENGTH and body and path in _NUM_CTX_BODY_PATHS:
                # Admin/unhandled: still cap num_ctx to protect this machine.
                try:
                    payload = json.loads(body)
                    if isinstance(payload, dict):
                        before = json.dumps(payload.get("options", {}).get("num_ctx"))
                        _cap_num_ctx(payload)
                        after = json.dumps(payload.get("options", {}).get("num_ctx"))
                        if before != after:
                            body = json.dumps(payload).encode()
                except (json.JSONDecodeError, UnicodeDecodeError):
                    pass

            # Strip hop-by-hop/framing headers. In particular, if we decoded a
            # chunked request body we send it upstream with Content-Length, so a
            # forwarded Transfer-Encoding: chunked would conflict and can hang
            # or confuse upstream (Ollama). Expect is also handled locally.
            _drop = ("host", "content-length", "connection", "transfer-encoding",
                     "expect", "keep-alive", "proxy-authorization", "te", "trailer", "upgrade")
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in _drop}
            if body is not None:
                headers["Content-Length"] = str(len(body))

            te_in = self.headers.get("Transfer-Encoding", "")
            cl_in = self.headers.get("Content-Length", "")
            body_len = len(body) if body else 0
            upstream_detail = ""
            if LOG_REQUESTS:
                print(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {self._client_label()} "
                      f"UPSTREAM-REQ {self.command} {path} cl_in={cl_in!r} te_in={te_in!r} "
                      f"body_read={body_len} fwd_headers={sorted(headers.keys())}", flush=True)
            resp = None
            conn = None
            try:
                conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=600)
                conn.request(self.command, self.path, body=body, headers=headers)
                resp = conn.getresponse()
            except (ConnectionRefusedError, OSError) as e:
                self._status = 502
                upstream_detail = f" upstream-error={e!r}"
                self._respond(502, {"error": f"upstream unavailable: {e}"})
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                resp = None
            if resp is not None:
                if LOG_REQUESTS:
                    print(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {self._client_label()} "
                          f"UPSTREAM-RESP {self.command} {path} -> {resp.status} "
                          f"content-length={resp.getheader('Content-Length')!r} "
                          f"transfer-encoding={resp.getheader('Transfer-Encoding')!r}", flush=True)

                self._status = resp.status
                content_length = resp.getheader("Content-Length")
                try:
                    if content_length is not None:
                        # Buffer so we can rewrite (e.g. /api/show context cap, timings).
                        try:
                            raw = resp.read()
                        except (http.client.HTTPException, OSError):
                            raw = b""
                        out = raw
                        if tier != "admin":
                            ctype = (resp.getheader("Content-Type") or "").lower()
                            if "json" in ctype or not ctype or raw[:1] in (b"{", b"["):
                                try:
                                    payload = json.loads(raw)
                                    if path == "/api/show" or path == "/api/tags" or \
                                       path == "/v1/models" or path.startswith("/v1/models/"):
                                        if REPORTED_CONTEXT_LENGTH:
                                            _rewrite_model_context(payload)
                                        _sanitize_model_info(payload)
                                    # Round timing fields in responses for non-admins.
                                    _round_response_timings(payload)
                                    out = json.dumps(payload).encode()
                                except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
                                    out = raw
                        self.send_response(resp.status)
                        self._send_upstream_headers(resp.getheaders())
                        self.send_header("Content-Length", str(len(out)))
                        self.end_headers()
                        try:
                            self.wfile.write(out)
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            self._client_gone = True
                    else:
                        # Stream (chunked input from upstream); re-chunk to client.
                        # Read with a short socket timeout so we can poll for client
                        # disconnect (and enforce an overall deadline) even when
                        # upstream is silent — resp.read() would otherwise block for
                        # the full socket timeout and defeat _is_client_alive().
                        self.send_response(resp.status)
                        self._send_upstream_headers(resp.getheaders())
                        self.send_header("Transfer-Encoding", "chunked")
                        self.end_headers()
                        client_dead = False
                        sock = getattr(conn, "sock", None)
                        deadline = time.monotonic() + 600
                        poll = 1.0
                        line_buf = b""
                        rewrite_stream = (tier != "admin")
                        while True:
                            if not self._is_client_alive():
                                client_dead = True
                                break
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise TimeoutError("upstream stream timed out")
                            if sock is not None:
                                try:
                                    sock.settimeout(min(poll, remaining))
                                except OSError:
                                    pass
                            try:
                                chunk = resp.read(8192)
                            except (socket.timeout, TimeoutError):
                                continue
                            if not chunk:
                                break
                            if rewrite_stream:
                                line_buf += chunk
                                while b"\n" in line_buf:
                                    line, line_buf = line_buf.split(b"\n", 1)
                                    out_line = line
                                    stripped = line.strip()
                                    if stripped.startswith(b"{"):
                                        try:
                                            payload = json.loads(line)
                                            _round_response_timings(payload)
                                            out_line = json.dumps(payload).encode()
                                        except Exception:
                                            out_line = line
                                    send_chunk = out_line + b"\n"
                                    self.wfile.write(b"%x\r\n%s\r\n" % (len(send_chunk), send_chunk))
                                    self.wfile.flush()
                            else:
                                self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                                self.wfile.flush()
                        if rewrite_stream and line_buf and not client_dead:
                            out_line = line_buf
                            stripped = line_buf.strip()
                            if stripped.startswith(b"{"):
                                try:
                                    payload = json.loads(line_buf)
                                    _round_response_timings(payload)
                                    out_line = json.dumps(payload).encode()
                                except Exception:
                                    out_line = line_buf
                            self.wfile.write(b"%x\r\n%s\r\n" % (len(out_line), out_line))
                            self.wfile.flush()
                        if not client_dead:
                            self.wfile.write(b"0\r\n\r\n")
                            self.wfile.flush()
                except (http.client.HTTPException, BrokenPipeError, ConnectionResetError, OSError):
                    # Client went away mid-response, or upstream stream errored/timed
                    # out (IncompleteRead, socket timeout, etc.). Abort the upstream
                    # connection so Ollama stops generating for nobody. The `finally`
                    # below releases the concurrency slot immediately.
                    self._client_gone = True
                finally:
                    if conn is not None:
                        conn.close()
        finally:
            if self._holds_slot:
                release_slot(self._gate_entry)
                self._gate_entry = None
                self._holds_slot = False
        duration = time.monotonic() - start
        self._log(path, tier, f" {round(duration, 3)}s{upstream_detail}")
        _record(path, tier, self._status, duration, origin=self._origin)
        # keep method in recent-request record
        with _stats_lock:
            if _stats["recent"]:
                _stats["recent"][0]["method"] = self.command

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _handle

    def _respond(self, status, obj):
        # Drain any unread request body so it isn't parsed as a new request.
        # Skip if the body was already consumed by _handle.
        if not getattr(self, "_body_consumed", False):
            try:
                _read_request_body(self)
            except (ValueError, OSError, TypeError):
                pass
        data = json.dumps(obj).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self._apply_cors()
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            self._client_gone = True

    def _serve_status(self):
        # Collapse stale 404s and stale probe paths first so the view
        # never shows probe junk older than PROBE_COLLAPSE_AFTER_SECONDS
        # (default 10 minutes); recent probes show the actual path
        # until then.
        _collapse_old_404s()
        # Probe upstream health (short timeout so the page never hangs).
        try:
            upstream = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=1)
            upstream.request("GET", "/api/tags")
            r = upstream.getresponse()
            r.read()
            upstream_ok = 200 <= r.status < 300
            upstream_note = f"HTTP {r.status}"
            upstream.close()
        except Exception as e:
            upstream_ok = False
            upstream_note = f"{type(e).__name__}: {e}"

        now = time.time()
        uptime_s = now - _START_TIME
        h, rem = divmod(int(uptime_s), 3600)
        m, s = divmod(rem, 60)

        with _stats_lock:
            total = _stats["total_requests"]
            by_status = dict(_stats["by_status"])
            by_tier = dict(_stats["by_tier"])
            by_path = dict(_stats["by_path"])
            by_origin = dict(_stats["by_origin"])
            blocked = _stats["blocked_pulls"]
            limited = _stats["rate_limited"]
            invalid = _stats["invalid_keys"]
            upstream_errs = _stats["upstream_errors"]
            queue_rejected = _stats["queue_rejected"]
            probes_blocked = _stats["probes_blocked"]
            collapsed_404s = _stats["collapsed_404s"]
            first = _stats["first_request"]
            last = _stats["last_request"]
            recent = list(_stats["recent"])

        busy_now, queued_now, running_now, queued_list = _gate_snapshot()

        rate_used, rate_limit = _rate_snapshot()
        rate_limited_now = rate_used >= rate_limit
        keys = load_keys()
        tiers = defaultdict(int)
        for tier in keys.values():
            tiers[tier] += 1

        # Machine-readable status (same admin auth as HTML).
        req_path = self.path or ""
        req_query = req_path.split("?", 1)[1] if "?" in req_path else ""
        want_json = ("format=json" in req_query.lower()
                     or "application/json" in (self.headers.get("Accept") or "").lower())
        if want_json:
            payload = {
                "ok": True,
                "listen": f"{LISTEN_HOST}:{LISTEN_PORT}",
                "upstream": f"{UPSTREAM_HOST}:{UPSTREAM_PORT}",
                "forced_model": FORCED_MODEL,
                "status_path": STATUS_PATH,
                "uptime_seconds": int(uptime_s),
                "upstream_ok": upstream_ok,
                "upstream_note": upstream_note,
                "total_requests": total,
                "rate_limited": limited,
                "queue_rejected": queue_rejected,
                "upstream_errors": upstream_errs,
                "invalid_keys": invalid,
                "blocked_pulls": blocked,
                "probes_blocked": probes_blocked,
                "busy": busy_now,
                "max_concurrent": MAX_CONCURRENT,
                "queued": queued_now,
                "max_queue": MAX_QUEUE,
                "rate_used": rate_used,
                "rate_limit": rate_limit,
            }
            data = json.dumps(payload).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self._apply_cors()
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, OSError):
                self._client_gone = True
            return

        def fmt_time(ts):
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else "—"

        def fmt_hms(ts):
            return time.strftime("%H:%M:%S", time.localtime(ts)) if ts else "—"

        def esc(x):
            return html.escape(str(x))

        status_rows = "".join(
            f"<tr><td>{esc(k)}</td><td>{esc(v)}</td></tr>" for k, v in sorted(by_status.items())
        ) or "<tr><td colspan=2>no requests yet</td></tr>"
        tier_rows = "".join(
            f"<tr><td>{esc(k)}</td><td>{esc(v)}</td></tr>" for k, v in sorted(by_tier.items())
        ) or "<tr><td colspan=2>no requests yet</td></tr>"
        path_rows = "".join(
            f"<tr><td>{esc(k)}</td><td>{esc(v)}</td></tr>"
            for k, v in sorted(by_path.items(), key=lambda x: -x[1])
        ) or "<tr><td colspan=2>no requests yet</td></tr>"
        origin_rows = "".join(
            f"<tr><td>{esc(k)}</td><td>{esc(v)}</td></tr>"
            for k, v in sorted(by_origin.items(), key=lambda x: (-x[1], x[0]))
        ) or "<tr><td colspan=2>no requests yet</td></tr>"
        recent_rows = "".join(
            f"<tr><td>{esc(r['time'])}</td><td>{esc(r['method'])}</td>"
            f"<td>{esc(r['path'])}{esc(f' ×{r['count']}' if r.get('count') and r['count'] > 1 else '')}</td>"
            f"<td>{esc(r['status'])}</td>"
            f"<td>{esc(r['tier'])}</td><td>{esc(r['duration'])}s</td></tr>"
            for r in recent
        ) or "<tr><td colspan=6>no requests yet</td></tr>"
        tier_key_rows = "".join(
            f"<tr><td>{esc(t)}</td><td>{n}</td></tr>" for t, n in sorted(tiers.items())
        ) or "<tr><td colspan=2>no API keys configured</td></tr>"
        if CORS_ALLOWED_ORIGINS:
            cors_allowed_rows = "".join(
                f"<tr><td>{esc(o)}</td></tr>" for o in CORS_ALLOWED_ORIGINS
            )
        else:
            cors_allowed_rows = "<tr><td>none configured</td></tr>"
        running_rows = "".join(
            f"<tr><td>{esc(fmt_hms(r.get('started_at') or r.get('queued_at')))}</td>"
            f"<td>{esc(r['method'])}</td><td>{esc(r['path'])}</td>"
            f"<td>{esc(r['tier'])}</td><td>{esc(r['client'])}</td>"
            f"<td>{r.get('elapsed', 0.0):.1f}s</td>"
            f"<td>{r.get('wait_seconds', 0.0):.1f}s</td></tr>"
            for r in running_now
        ) or '<tr><td colspan="7">nothing running</td></tr>'
        queued_rows = "".join(
            f"<tr><td>#{r['position']}</td>"
            f"<td>{esc(fmt_hms(r.get('queued_at')))}</td>"
            f"<td>{esc(r['method'])}</td><td>{esc(r['path'])}</td>"
            f"<td>{esc(r['tier'])}</td><td>{esc(r['client'])}</td>"
            f"<td>{r.get('waiting', 0.0):.1f}s</td></tr>"
            for r in queued_list
        ) or '<tr><td colspan="7">nothing queued</td></tr>'

        health_class = "ok" if upstream_ok else "bad"
        body = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>ollama-front status</title>
<link rel="icon" href="data:,">
<meta http-equiv="refresh" content="10">
<style>
body{{font-family:system-ui,sans-serif;margin:2rem;max-width:900px;line-height:1.4}}
h1{{font-size:1.4rem}} h2{{font-size:1rem;margin-top:1.5rem}}
table{{border-collapse:collapse;min-width:280px}} td,th{{border:1px solid #ccc;padding:.3rem .6rem;text-align:left}}
.ok{{color:green;font-weight:bold}} .bad{{color:red;font-weight:bold}} .hot{{color:red}}
.cards{{display:flex;gap:1rem;flex-wrap:wrap}} .card{{border:1px solid #ddd;border-radius:6px;padding:.6rem 1rem}}
.card b{{font-size:1.4rem}} .card span{{display:block;color:#666;font-size:.8rem}}
</style></head><body>
<h1>ollama-front status</h1>
<p>Uptime: {h}h {m}m {s}s (since {esc(fmt_time(_START_TIME))})</p>
<p>Upstream Ollama ({esc(UPSTREAM_HOST)}:{UPSTREAM_PORT}): <span class="{health_class}">{esc(upstream_note)}</span></p>
<div class="cards">
<div class="card"><b>{total}</b><span>total requests</span></div>
<div class="card"><b>{esc(FORCED_MODEL)}</b><span>forced model</span></div>
<div class="card"><b>{MAX_CONCURRENT}</b><span>max concurrent in Ollama</span></div>
<div class="card"><b>{busy_now}</b><span>running now</span></div>
<div class="card"><b>{queued_now}</b><span>queued now</span></div>
<div class="card"><b>{queue_rejected}</b><span>queue rejected (503)</span></div>
<div class="card"><b class="{'hot' if rate_limited_now else ''}">{rate_used}/{rate_limit}</b><span>global rate limit (this minute){' · LIMITED' if rate_limited_now else ''}</span></div>
<div class="card"><b>{limited}</b><span>rate-limited (429)</span></div>
<div class="card"><b>{blocked}</b><span>blocked pulls (403)</span></div>
<div class="card"><b>{invalid}</b><span>invalid keys (401)</span></div>
<div class="card"><b>{upstream_errs}</b><span>upstream errors (5xx)</span></div>
<div class="card"><b>{probes_blocked}</b><span>probes dropped (444)</span></div>
<div class="card"><b>{collapsed_404s}</b><span>collapsed 404s</span></div>
</div>
<h2>Currently running ({busy_now})</h2>
<p>{busy_now} of {MAX_CONCURRENT} slots in use · {queued_now} of {MAX_QUEUE} queue places filled (queue timeout {int(QUEUE_TIMEOUT)}s)</p>
<table><tr><th>Started</th><th>Method</th><th>Path</th><th>Tier</th><th>Client</th><th>Elapsed</th><th>Waited</th></tr>{running_rows}</table>
<h2>Currently queued ({queued_now})</h2>
<table><tr><th>#</th><th>Queued</th><th>Method</th><th>Path</th><th>Tier</th><th>Client</th><th>Waiting</th></tr>{queued_rows}</table>
<h2>Request history</h2>
<p>First: {esc(fmt_time(first))} &nbsp;·&nbsp; Last: {esc(fmt_time(last))}</p>
<table><tr><th>Time</th><th>Method</th><th>Path</th><th>Status</th><th>Tier</th><th>Duration</th></tr>{recent_rows}</table>
<h2>Requests by status</h2><table>{status_rows}</table>
<h2>Requests by tier</h2><table>{tier_rows}</table>
<h2>Requests by path</h2><table>{path_rows}</table>
<h2>CORS</h2>
<p>Allowed origins (reflected only when the request Origin matches):</p>
<table><tr><th>Origin</th></tr>{cors_allowed_rows}</table>
<h2>Requests by origin</h2><table><tr><th>Origin</th><th>Requests</th></tr>{origin_rows}</table>
<h2>API keys configured</h2><table><tr><th>Tier</th><th>Key count</th></tr>{tier_key_rows}</table>
<p><small>Auto-refreshes every 10s. API keys are never displayed.</small></p>
</body></html>"""
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self._apply_cors()
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        # Suppress BaseHTTPRequestHandler's default verbose access log;
        # _log() above is the single source of truth.
        pass




if __name__ == "__main__":
    # Warm the stub caches so the first non-admin call is instant.
    _refresh_tags_cache()
    _refresh_v1_cache()
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), ProxyHandler)
    print(f"ollama-front listening on {LISTEN_HOST}:{LISTEN_PORT}, "
          f"proxying to {UPSTREAM_HOST}:{UPSTREAM_PORT}, forcing model '{FORCED_MODEL}', "
          f"concurrency={MAX_CONCURRENT}, queue={MAX_QUEUE}x{int(QUEUE_TIMEOUT)}s, "
          f"status_path={STATUS_PATH}")
    server.serve_forever()
