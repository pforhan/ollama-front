#!/usr/bin/env python3
"""System tray UI for ollama-front.

Runs as a per-user desktop-session client. It can attach to an already-running
proxy service (default / --attach) or be used by proxy.py for the legacy
"run server + tray in one process" mode.

No server is started by this script.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

from common import (
    BASE_DIR,
    CONFIG_DEFAULTS,
    load_admin_key,
    load_config,
    normalize_status_path,
    resolve_config_path,
    status_url,
)


def _build_parser():
    p = argparse.ArgumentParser(
        prog="tray.py",
        description="System tray UI for ollama-front (connects to a running proxy).",
    )
    p.add_argument("--config", metavar="PATH",
                   help="config.json path (default: $OLLAMA_FRONT_CONFIG or ./config.json)")
    p.add_argument("--url", metavar="URL",
                   help="override status page base URL (e.g. http://127.0.0.1:11435/proxy-status)")
    p.add_argument("--interval", type=float, default=5.0,
                   help="status refresh interval in seconds (default: 5)")
    return p


def _parse_args(argv=None):
    args, _unknown = _build_parser().parse_known_args(sys.argv[1:] if argv is None else argv)
    return args


def _config_from_args(argv=None):
    args = _parse_args(argv)
    config_path = Path(args.config).resolve() if args.config else resolve_config_path(argv or sys.argv[1:], BASE_DIR)
    cfg = load_config(config_path)
    listen_host = cfg.get("listen_host", "127.0.0.1")
    listen_port = int(cfg.get("listen_port", 11435))
    status_path = normalize_status_path(cfg.get("status_path", CONFIG_DEFAULTS["status_path"]))
    url = args.url or status_url(listen_host, listen_port, status_path)
    keys_path = BASE_DIR / "api_keys.json"
    admin_key = load_admin_key(keys_path)
    interval = max(1.0, float(args.interval))
    return {
        "config_path": config_path,
        "listen_host": listen_host,
        "listen_port": listen_port,
        "status_path": status_path,
        "status_url": url,
        "admin_key": admin_key,
        "interval": interval,
    }


class StatusEndpointError(RuntimeError):
    pass


def _fetch_status(status_url_base, admin_key=None):
    """Fetch JSON status from a running proxy."""
    url = status_url_base + ("&format=json" if "?" in status_url_base else "?format=json")
    headers = {"Accept": "application/json"}
    if admin_key:
        headers["Authorization"] = f"Bearer {admin_key}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=3) as r:
        body = r.read().decode("utf-8", errors="replace")
        ctype = (r.headers.get("Content-Type") or "").lower()
    return body, ctype


def _parse_status_payload(body, ctype):
    if "application/json" not in ctype and not body.lstrip().startswith("{"):
        return None
    try:
        payload = json.loads(body)
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    if "busy" not in payload and "total_requests" not in payload:
        return None
    return payload


def remote_status_lines(status_url_base, admin_key=None):
    """Fetch minimal status from a running proxy (JSON status endpoint required)."""
    try:
        body, ctype = _fetch_status(status_url_base, admin_key=admin_key)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            return [f"Proxy: {status_url_base}", "Status: unauthorized (admin key missing/invalid)"]
        return [f"Proxy: {status_url_base}", f"Status: HTTP {e.code}"]
    except Exception as e:
        return [f"Proxy: {status_url_base}", f"Status: unavailable ({type(e).__name__})"]

    payload = _parse_status_payload(body, ctype)
    if payload is None:
        raise StatusEndpointError(
            f"Proxy at {status_url_base} did not return JSON status. "
            "Update the running ollama-front proxy to a version with JSON status support."
        )

    upstream = "ok" if payload.get("upstream_ok") else "down"
    return [
        f"Proxy: {payload.get('listen', '?')}  ->  {payload.get('upstream', '?')}",
        f"Upstream: {upstream} ({payload.get('upstream_note', '?')})",
        f"Busy: {payload.get('busy', '?')}/{payload.get('max_concurrent', '?')}  "
        f"Queued: {payload.get('queued', '?')}/{payload.get('max_queue', '?')}",
        f"Requests: {payload.get('total_requests', '?')}  "
        f"Limited: {payload.get('rate_limited', '?')}  "
        f"Rejected: {payload.get('queue_rejected', '?')}  "
        f"Errors: {payload.get('upstream_errors', '?')}",
        f"Rate window: {payload.get('rate_used', '?')}/{payload.get('rate_limit', '?')} per min",
    ]


class TrayDependencyError(RuntimeError):
    pass


def _tray_dependency_message(problem, detail=None):
    lines = [
        "ollama-front tray: missing dependency/setup",
        "",
        f"Problem: {problem}",
    ]
    if detail:
        lines.append(f"Detail: {detail}")
    lines += [
        "",
        "Steps to fix (recommended: local venv):",
        "  1. Create/activate a venv (use --system-site-packages on Linux so GI is visible):",
        "       python3 -m venv --system-site-packages .venv",
        "       source .venv/bin/activate",
        "  2. Install Python packages:",
        "       python -m pip install pystray pillow",
    ]
    if sys.platform.startswith("linux"):
        lines += [
            "  3. Install a Linux tray backend (StatusNotifier/AppIndicator).",
            "     Pop!_OS / COSMIC (Ubuntu-based):",
            "       sudo apt install python3-gi gir1.2-ayatanaappindicator3-0.1 libayatana-appindicator3-1",
            "     If ayatana packages are unavailable, try:",
            "       sudo apt install python3-gi gir1.2-appindicator3-0.1 libappindicator3-1",
            "  4. Log out/in (or restart the session) after installing desktop packages.",
        ]
        step = 5
    elif sys.platform == "darwin":
        lines += [
            "  3. macOS usually needs no extra tray backend.",
        ]
        step = 4
    else:
        lines += [
            "  3. Ensure your desktop has a system tray and pystray has a supported backend.",
        ]
        step = 4
    lines += [
        f"  {step}. Run:",
        "       source .venv/bin/activate && python tray.py",
        "     (install-tray.sh will use .venv/bin/python automatically if present)",
    ]
    return "\n".join(lines)


def _require_tray_deps():
    missing = []
    try:
        import PIL  # noqa: F401
    except Exception as e:
        missing.append(("Pillow (PIL)", e))
    try:
        import pystray  # noqa: F401
    except Exception as e:
        missing.append(("pystray", e))

    if missing:
        names = ", ".join(name for name, _e in missing)
        detail = "; ".join(f"{name}: {type(e).__name__}: {e}" for name, e in missing)
        raise TrayDependencyError(_tray_dependency_message(
            f"Required Python package(s) not available: {names}",
            detail=detail,
        ))

    _check_linux_tray_backend()
    return __import__("pystray")


def _check_linux_tray_backend():
    if not sys.platform.startswith("linux"):
        return
    # AppIndicator/Ayatana is the reliable backend on Wayland (COSMIC, GNOME, etc.).
    for name in ("AyatanaAppIndicator3", "AppIndicator3"):
        try:
            import gi
            gi.require_version(name, "0.1")
            __import__("gi.repository." + name, fromlist=[name])
            return
        except Exception:
            continue
    # No AppIndicator GI backend. On Wayland the Xorg systray backend often fails
    # with "Failed to dock icon" / no systray manager (common on Pop!_OS COSMIC).
    if os.environ.get("XDG_SESSION_TYPE") == "wayland":
        raise TrayDependencyError(_tray_dependency_message(
            "No AppIndicator/StatusNotifier backend found for Wayland.",
            detail=(
                "pystray may fall back to the Xorg tray backend and fail on COSMIC/Wayland "
                "(no systray manager). Install AppIndicator GI packages and ensure your "
                "Python can import gi (use --system-site-packages for venvs)."
            ),
        ))


def _make_tray_image():
    """Generate a simple tray icon (no external asset)."""
    try:
        from PIL import Image, ImageDraw
    except Exception as e:
        raise TrayDependencyError(_tray_dependency_message(
            "Pillow (PIL) is required to create the tray icon.",
            detail=f"{type(e).__name__}: {e}",
        )) from e
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    # Simple "O" ring with a dot - readable at small sizes.
    draw.ellipse((8, 8, 56, 56), outline=(80, 180, 255, 255), width=6)
    draw.ellipse((26, 26, 38, 38), fill=(80, 180, 255, 255))
    return img


def run_tray(status_url_base, status_lines_fn, *, interval=5.0, on_quit=None, label=None):
    """Run tray icon on the main thread.

    status_lines_fn() -> list[str] provides the menu status lines.
    on_quit() is called when the user chooses Quit.
    """
    pystray = _require_tray_deps()
    image = _make_tray_image()

    def open_status(_icon=None, _item=None):
        webbrowser.open(status_url_base)

    def quit_app(icon=None, _item=None):
        try:
            if on_quit is not None:
                on_quit()
        finally:
            try:
                if icon is not None:
                    icon.stop()
            except Exception:
                pass

    def status_items():
        try:
            lines = list(status_lines_fn())
        except StatusEndpointError as e:
            print(f"error: {e}", file=sys.stderr)
            os._exit(2)
        except Exception as e:
            lines = [f"Status: error ({type(e).__name__})"]
        items = [pystray.MenuItem(line, None, enabled=False) for line in lines]
        items.append(pystray.Menu.SEPARATOR)
        items.append(pystray.MenuItem(label or "Open status page", open_status, default=True))
        items.append(pystray.Menu.SEPARATOR)
        items.append(pystray.MenuItem("Quit tray", quit_app))
        return items

    try:
        icon = pystray.Icon("ollama-front", image, "ollama-front", pystray.Menu(*status_items()))
    except Exception as e:
        raise TrayDependencyError(_tray_dependency_message(
            "Could not initialize the system tray backend.",
            detail=f"{type(e).__name__}: {e}",
        )) from e

    def refresher():
        while True:
            time.sleep(interval)
            try:
                icon.menu = pystray.Menu(*status_items())
                if hasattr(icon, "update_menu"):
                    icon.update_menu()
            except StatusEndpointError as e:
                print(f"error: {e}", file=sys.stderr)
                os._exit(2)
            except Exception:
                break

    threading.Thread(target=refresher, name="tray-refresh", daemon=True).start()
    try:
        icon.run()
    except StatusEndpointError:
        raise
    except Exception as e:
        raise TrayDependencyError(_tray_dependency_message(
            "System tray backend failed to start.",
            detail=f"{type(e).__name__}: {e}",
        )) from e


def main(argv=None):
    ctx = _config_from_args(argv)
    status_url_base = ctx["status_url"]
    admin_key = ctx["admin_key"]
    interval = ctx["interval"]
    print(f"ollama-front tray connecting to {status_url_base}")
    try:
        # Fail fast with clear setup instructions before doing anything else.
        _require_tray_deps()
        # Fail fast with a clear message if the running proxy lacks JSON status.
        remote_status_lines(status_url_base, admin_key=admin_key)
        run_tray(
            status_url_base,
            lambda: remote_status_lines(status_url_base, admin_key=admin_key),
            interval=interval,
            label=f"Open status page ({status_url_base})",
        )
    except TrayDependencyError as e:
        print(str(e), file=sys.stderr)
        return 2
    except StatusEndpointError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
