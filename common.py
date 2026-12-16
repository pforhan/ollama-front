"""Shared config/helpers for ollama-front (used by proxy.py and tray.py).

Keep this module free of server/tray side effects so it can be imported safely.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

# Default values for config.json keys (single source of truth for minimizing).
# Keys absent from this mapping are required and must stay in config.json.
CONFIG_DEFAULTS = {
    "reported_context_length": 0,
    "root_response": "OK",
    "status_path": "/proxy-status",
    "max_concurrent_requests": 1,
    "queue_timeout_seconds": 300,
    "max_queue_size": 20,
    "stub_tags": True,
    "tags_cache_refresh_seconds": 300,
    "lightweight_paths": ["/", "/api/tags", "/api/version", "/api/ps", "/v1/models"],
    "blocked_download_paths": ["/api/pull", "/api/create", "/api/copy", "/api/delete", "/api/push"],
    "log_requests": True,
    "max_path_length": 100,
    "blocked_probe_extensions": [".php", ".asp", ".aspx", ".jsp", ".env", ".yaml", ".yml", ".git"],
    "blocked_probe_paths": ["/wp-admin", "/admin", "/cgi-bin", "/phpmyadmin", "/.well-known"],
    "probe_collapse_after_seconds": 600,
    "keep_alive": "5m",
    "cors_allowed_origins": [],
}


def minimize_config(config):
    """Return config with keys equal to defaults removed (required keys kept)."""
    return {k: v for k, v in config.items() if k not in CONFIG_DEFAULTS or v != CONFIG_DEFAULTS[k]}


def resolve_config_path(argv=None, base_dir=None, environ=None):
    """Config path: --config PATH > $OLLAMA_FRONT_CONFIG > <base_dir>/config.json."""
    argv = list(argv) if argv is not None else []
    base_dir = Path(base_dir) if base_dir is not None else BASE_DIR
    environ = os.environ if environ is None else environ
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--config", default=None)
    try:
        ns, _unknown = parser.parse_known_args(argv)
    except SystemExit:
        ns = argparse.Namespace(config=None)
    if ns.config:
        return Path(ns.config).resolve()
    env = environ.get("OLLAMA_FRONT_CONFIG")
    if env:
        return Path(env).resolve()
    return (base_dir / "config.json").resolve()


def load_config(config_path):
    with Path(config_path).open() as f:
        return json.load(f)


def normalize_status_path(value):
    default = CONFIG_DEFAULTS["status_path"]
    if not isinstance(value, str):
        return default
    value = value.strip()
    if not value:
        return default
    if not value.startswith("/"):
        value = "/" + value
    if value in ("/", "/api", "/v1"):
        return default
    return value


def status_url(listen_host, listen_port, status_path):
    """Browser-openable URL for the local status page."""
    host = listen_host
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    # Bracket IPv6 literals for URL use.
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{int(listen_port)}{status_path}"


def load_admin_key(keys_path):
    """Return an admin API key from api_keys.json, or None."""
    try:
        with Path(keys_path).open() as f:
            keys = json.load(f)
        for tier, entries in (keys or {}).items():
            if tier == "admin" and isinstance(entries, list) and entries:
                k = entries[0]
                if isinstance(k, str) and k.strip():
                    return k.strip()
    except Exception:
        pass
    return None
