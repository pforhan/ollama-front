# ollama-front

A reverse proxy in front of a local [Ollama](https://ollama.com/) instance. It
adds access control, request shaping, and operational visibility so you can
safely expose a single model from Ollama without giving callers unrestricted
control over the machine.

By default the proxy listens on `0.0.0.0:11435` (all interfaces) and forwards
to Ollama at `127.0.0.1:11434`.

## Ollama features

### Forced model

For non-admin requests, the proxy rewrites the `model` field on
generate/chat/embed requests and `POST /api/show` to the configured
`forced_model` (default `llama3.2`). This prevents callers from selecting other
local models.

When `reported_context_length` is set (for example, `32768`), the proxy:

- caps reported context in model stats/metadata for non-admins, including
  `/api/show` (`model_info.*.context_length`, rendered `num_ctx`),
  `/api/tags`, and `/v1/models` responses/stubs, and
- defensively caps `options.num_ctx` on forwarded requests.

Set `reported_context_length` to `0` or leave it unset to report upstream
context as-is.

### Blocked model-management mutations

The following endpoints are disabled for everyone except `admin` API keys
(returns `403`):

- `/api/pull`
- `/api/create`
- `/api/copy`
- `/api/delete`
- `/api/push`
- `/api/blobs/*`

These operations carry arbitrary model names/digests and are blocked rather than
model-forced.

### Model list stubs

For non-admin callers, `/api/tags`, `/v1/models`, and `/v1/models/:id` return a
cached entry for **only** the forced model. At startup the proxy fetches the
full tag list from Ollama, extracts the forced model's entry, and refreshes the
cache every `tags_cache_refresh_seconds` (default `300`). This avoids revealing
other local models and avoids an upstream roundtrip for common discovery calls.

Admins receive the real upstream model lists.

### Concurrency and queueing

Ollama requests that can consume inference resources are serialized through a
bounded gate:

- `max_concurrent_requests` — requests allowed to run inside Ollama at once
- `max_queue_size` — maximum waiting requests
- `queue_timeout_seconds` — how long a request may wait in the queue

When the queue is full or a request times out waiting, the proxy returns `503`.
**All tiers queue**, including `admin` and `unlimited`; API keys do not bypass
the queue.

Lightweight requests that never run inference skip the concurrency gate for all tiers:

- `GET /`, `GET /api/version`, `GET /api/ps`, `GET /api/tags`, `GET /v1/models`
- `POST /api/show` (reads model metadata only)

Some of these are still handled or rewritten locally for telemetry/control (for example, `GET /` returns `root_response`, `GET /api/version` is a fixed response, and non-admin `GET /api/ps` is stubbed), but none consume an Ollama inference slot. All other inference-capable requests are subject to queueing.

### Rate limiting

`rate_limit_per_minute` (default `20`) applies as a single global sliding
window across request starts, regardless of source IP or API key.
`admin` and `unlimited` keys are exempt from `429` responses, but they are not
exempt from queueing. Abandoned/disconnected requests still consume quota.

### API key tiers

API keys are defined in `api_keys.json` as `{"tier": ["key1", "key2"]}`.
Clients send a key with `Authorization: Bearer <key>` or the `X-API-Key`
header. Requests without a key are treated as `standard`.

| Tier | Rate limit exempt | Model forced | Model mutations allowed | Queues |
| --- | ---: | ---: | ---: | ---: |
| `admin` | Yes | No | Yes | Yes |
| `unlimited` | Yes | Yes | No | Yes |
| `standard` | No | Yes | No | Yes |
| no key | No | Yes | No | Yes |

## Status page

The status page (default path: `/proxy-status`) provides a live operational view,
including:

- request totals and recent request history
- requests currently running inside Ollama
- requests currently queued
- slot/queue occupancy against `max_concurrent_requests` / `max_queue_size`
- configured CORS allowed origins and request counts by origin

For active and queued requests it shows method, path, tier, client,
elapsed/waiting time, and queue position.

The status page is **admin-only**. Browsers can authenticate via HTTP Basic auth
(username `admin`, password = any `admin` API key from `api_keys.json`), which
triggers the browser's native login prompt. Non-browser clients may also use an
admin `Authorization: Bearer <key>` or `X-API-Key` header. Unauthenticated
requests receive `401` with a `WWW-Authenticate: Basic` challenge.

When running behind `tailscale serve`/`funnel`, the proxy reports the real
source IP (or Tailscale login) instead of loopback. It trusts forwarded
identity headers only when the direct peer is `127.0.0.1`/`::1`; a directly
exposed proxy does not accept forged headers.

## Security

### Telemetry lockdown

To reduce fingerprinting and information disclosure:

- `GET /api/version` returns a fixed response (`{"version":"0.0.0"}`) instead of
  proxying the real upstream version.
- `GET /api/ps` returns `{"models":[]}` for non-admin callers so running/loaded
  model state is not exposed; `admin` API keys receive the real upstream
  response.
- `POST /api/show` responses for non-admin callers have sensitive metadata
  stripped (`modelfile`, `license`, `template`, `system`) in addition to any
  configured context-length capping. This removes local paths, embedded prompts,
  and license text that can help fingerprint the model; `admin` requests are not
  sanitized.
- For non-admin responses, Ollama timing fields (`total_duration`,
  `load_duration`, `prompt_eval_duration`, `eval_duration`) are rounded up to
  the nearest 10 seconds to reduce precise performance fingerprinting.

### CORS (browser cross-origin access)

When a web app runs in the browser on a different origin than this proxy, the
proxy can answer CORS preflights and add CORS headers for allowed origins.

Configure allowed origins in `config.json`:

```json
"cors_allowed_origins": [
  "https://your-webapp.example.com",
  "http://localhost:8080"
]
```

Behavior:

- **Conditional:** CORS headers are added only when the request includes an
  `Origin` header that exactly matches an entry in `cors_allowed_origins`.
  Requests without an `Origin`, or from origins not in the allowlist, do not
  receive CORS allow headers (and any upstream CORS headers are stripped when
  CORS is configured, so the browser blocks cross-origin JS access).
- **Reflected origin:** the proxy echoes back the request's `Origin` value
  (never a different allowed origin), so a request from
  `http://localhost:8080` is allowed as `http://localhost:8080` and not as
  another configured host.
- **Preflights:** `OPTIONS` requests with `Origin` and
  `Access-Control-Request-Method` are answered locally for allowed origins with
  `204 No Content` and the required preflight headers (including echoed
  `Access-Control-Request-Headers`, `Access-Control-Allow-Methods`, and
  `Access-Control-Max-Age`), without hitting auth, rate limiting, the queue, or
  upstream.
- **Actual responses:** allowed cross-origin responses include
  `Access-Control-Allow-Origin` (the requesting origin),
  `Access-Control-Expose-Headers: *`, and `Vary: Origin` on local responses,
  proxied responses (including streamed responses), and error responses.
- **Default:** `cors_allowed_origins` defaults to `[]` (disabled), preserving
  previous behavior. When enabled, upstream `Access-Control-*` headers are
  normalized/replaced to avoid duplicates or conflicting values.

### Parameter lockdown

In addition to measures above in the Forced Model section, applies the following:

- For non-admin requests, `options` are restricted to `num_ctx`, `temperature`,
  `top_p`, `top_k`, `seed`, `stop`, and `num_predict`; other hardware/memory
  tuning flags are dropped.
- For non-admin requests, client-supplied `keep_alive` is ignored and replaced
  with the configured constant (`keep_alive`, default `5m`). Admin requests are
  forwarded unchanged.
- Oversized request bodies are rejected with `413` before JSON parsing to reduce
  memory pressure. The maximum body size is derived from `reported_context_length`
  (or a small default when unset).

### Custom root message

`GET /` returns a plain-text response (`root_response`, default `OK`) without
calling upstream, without auth/rate-limit checks, and without using a
concurrency slot. The upstream `Ollama is running` text is not forwarded.

### Path validation

Before auth, rate limiting, queueing, or upstream forwarding, the proxy
validates request paths. Requests that look like scans/probes are dropped with
an nginx-style `444` response (connection closed, no reply) and never reach
Ollama.

Validation includes:

- blocked file extensions (for example `.php`, `.env`, `.git`)
- blocked path prefixes (for example `/wp-admin`, `/admin`, `/cgi-bin`)
- a strict `max_path_length` (default `100`)
- a strict allowed-path policy (`/`, the status page path, `/favicon.ico`, `/api/`, `/v1/`)

Recent rejected probe paths are retained in request history for
`probe_collapse_after_seconds` (default 10 minutes), then collapsed into a
single placeholder line so scans do not dominate request history or per-path
counts.

## Run it

```bash
python3 proxy.py                        # run the proxy
python3 proxy.py --config /path/to/config.json
OLLAMA_FRONT_CONFIG=/path/to/config.json python3 proxy.py

python3 tray.py                         # tray UI client; connects to an already-running proxy
python3 tray.py --config /path/to/config.json
```

The tray shows a small menu with live request/queue counters and an "Open status
page" action.

Recommended setup (local venv, default):

```bash
# Linux (Pop!_OS/COSMIC): install system tray backend packages first
sudo apt install python3-gi gir1.2-ayatanaappindicator3-0.1 libayatana-appindicator3-1

python3 -m venv --system-site-packages .venv
source .venv/bin/activate
python -m pip install pystray pillow
python tray.py
```

On macOS, the same venv/pip steps apply (no extra AppIndicator backend needed).

`tray.py` does not start the proxy. It polls the configured status endpoint
(`GET <status_path>?format=json`, admin-auth) and opens the status page in the
browser. If the proxy does not return JSON status, the tray exits with a clear
error message. For status polling it reads an admin key from `api_keys.json` in
the same checkout; the browser link still uses the normal admin-auth prompt.

Or install the proxy as a service (auto-detects Linux + systemd vs. macOS + launchd):

```bash
./install.sh                    # system unit on Linux (sudo), agent on macOS
./install.sh --user             # per-user service, no sudo
./install.sh --dry-run          # show what would be installed, change nothing
./install.sh --status           # show service state and recent logs
./install.sh --uninstall        # remove the service
```

To add the tray to a desktop login session (connects to the running proxy service):

```bash
./install-tray.sh               # install per-user autostart (Linux XDG / macOS LaunchAgent)
./install-tray.sh --dry-run     # show what would be installed, change nothing
./install-tray.sh --status      # show autostart entry state
./install-tray.sh --uninstall   # remove autostart entry
```

`install.sh` renders the unit/plist from the current checkout path, user, and
`python3`, checks for `config.json` / `api_keys.json`, and verifies the proxy
answers on its listen port. It installs the proxy headless (no tray).
`install-tray.sh` installs only a per-user tray client that starts on graphical
login and talks to the already-running proxy. It uses `.venv/bin/python`
automatically when present (even if not activated).

### Configuration

Edit `config.json` to change ports, the forced model, rate limits, queueing, or
other behavior.

See [the configuration example](config.json.example) for all the default settings. These
values are used if no `config.json` exists.

#### Alternate config

You can select a config file at launch without modifying the default file:

```bash
python3 proxy.py --config /path/to/config.json
OLLAMA_FRONT_CONFIG=/path/to/config.json python3 proxy.py
```

Resolution order: `--config`, then `OLLAMA_FRONT_CONFIG`, then `config.json`
next to `proxy.py`.

#### Minimizing config.json

`config.json` keys that equal their defaults can be omitted. Defaults are
centralized in `proxy.py` (`_CONFIG_DEFAULTS`), so config loading and
minimization share one source of truth. The proxy includes a helper that strips
those keys and keeps required/non-default values:

```sh
python3 proxy.py --minimize-config          # print minimized config.json
python3 proxy.py --minimize-config path.json # rewrite path.json in place
```

Required keys (no default) are always preserved: `upstream_host`,
`upstream_port`, `listen_host`, `listen_port`, `forced_model`, and
`rate_limit_per_minute`.

## API keys

Copy `api_keys.json.example` to `api_keys.json` and edit it. The file is
reloaded automatically when it changes; no restart is needed.

## Expose with Tailscale Funnel

A handy usage for this proxy is to connect to a tailscale funnel so you can 
access an ollama instance from anywhere.

```bash
sudo tailscale funnel --bg 11435
```

Then use `https://<your-machine>.<tailnet>.ts.net` as your Ollama base URL.

## Testing

```bash
python3 test_proxy.py                  # full run
python3 test_proxy.py --skip-stream    # skip streaming disconnect test
python3 test_proxy.py --upstream-port 11434
```

`test_proxy.py` starts a throwaway proxy on an ephemeral port using `--config`
(your real `config.json` is not modified) and verifies core behavior including
the root response, forced-model tag stubs, rate limiting, auth handling, and
that killing a streaming client releases its concurrency slot promptly.
