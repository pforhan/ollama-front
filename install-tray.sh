#!/usr/bin/env bash
# install-tray.sh — install the ollama-front tray as a per-user login item.
#
# The tray is a desktop-session UI client that connects to an already-running
# ollama-front proxy service (it does NOT start the proxy). Install/start the
# proxy separately (see ./install.sh).
#
# Supported platforms:
#   Linux (XDG autostart)  ~/.config/autostart/ollama-front-tray.desktop
#   macOS (launchd)        ~/Library/LaunchAgents/com.ollama-front.tray.plist
#
# Usage:
#   ./install-tray.sh                 install autostart entry
#   ./install-tray.sh --dry-run       print what would happen, change nothing
#   ./install-tray.sh --uninstall     remove the autostart entry
#   ./install-tray.sh --status        show whether the autostart entry exists
#   ./install-tray.sh --help

set -euo pipefail

SERVICE_NAME="ollama-front-tray"
LAUNCHD_LABEL="com.ollama-front.tray"
DESKTOP_FILE="ollama-front-tray.desktop"
OS_OVERRIDE="${OLLAMA_FRONT_FORCE_OS:-}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TRAY_PY="${SCRIPT_DIR}/tray.py"
CONFIG_JSON="${SCRIPT_DIR}/config.json"

DRY_RUN=0
ACTION="install"   # install | uninstall | status

say()  { printf '%s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }
have_cmd() { command -v "$1" >/dev/null 2>&1; }

run() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    printf '[dry-run] %s\n' "$*"
  else
    "$@"
  fi
}

usage() {
  cat <<'EOF'
Usage: ./install-tray.sh [--dry-run] [--uninstall|--status]

Install the ollama-front tray as a per-user login/session autostart item.
The tray connects to an already-running ollama-front proxy (it does not
start the proxy). Install the proxy service separately with ./install.sh.

Options:
  --dry-run,-n  Print what would be written, but change nothing.
  --uninstall   Remove the autostart entry.
  --status      Show whether the autostart entry is installed.
  --help,-h     Show this help.

Python/venv:
  If .venv/bin/python exists next to this script, it is used automatically
  (even if not activated). Otherwise the active/PATH python3 is used.
  Recommended setup (Pop!_OS/COSMIC):
    python3 -m venv --system-site-packages .venv
    source .venv/bin/activate
    python -m pip install pystray pillow

Linux: writes an XDG autostart .desktop entry (works on Pop!_OS COSMIC/GNOME/KDE).
macOS: writes a per-user LaunchAgent (runs in the GUI login session).
EOF
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --dry-run|-n) DRY_RUN=1 ;;
      --uninstall|uninstall) ACTION="uninstall" ;;
      --status|status) ACTION="status" ;;
      --help|-h) usage; exit 0 ;;
      --) shift; break ;;
      -*) die "unknown option: $1 (see --help)" ;;
      *) die "unexpected argument: $1 (see --help)" ;;
    esac
    shift
  done
}

resolve_python() {
  # Prefer a local venv (common default) even if not activated.
  local venv_py
  for venv_py in "${SCRIPT_DIR}/.venv/bin/python" "${SCRIPT_DIR}/.venv/bin/python3"; do
    if [[ -x "$venv_py" ]]; then
      echo "$venv_py"
      return 0
    fi
  done
  # Then an activated virtualenv / PATH python.
  if have_cmd python3; then
    command -v python3
  else
    die "python3 not found. Create a venv first:
  python3 -m venv --system-site-packages .venv
  source .venv/bin/activate
  python -m pip install pystray pillow"
  fi
}

detect_os() {
  if [[ -n "$OS_OVERRIDE" ]]; then
    case "$OS_OVERRIDE" in
      darwin|macos) echo darwin ;;
      linux-systemd|linux|xdg) echo linux ;;
      *) echo "unsupported:${OS_OVERRIDE}" ;;
    esac
    return
  fi
  case "$(uname -s)" in
    Linux)  echo linux ;;
    Darwin) echo darwin ;;
    *)      echo "unsupported:$(uname -s)" ;;
  esac
}

ensure_tray() {
  [[ -f "$TRAY_PY" ]] || die "tray.py not found next to this script: ${TRAY_PY}"
  if [[ ! -f "$CONFIG_JSON" ]]; then
    warn "config.json not found next to this script; tray will use defaults/env."
    warn "  (for a normal install, keep tray.py next to the proxy config.)"
  fi
}

# --- Linux (XDG autostart) ---------------------------------------------------

linux_dest() { echo "${XDG_CONFIG_HOME:-$HOME/.config}/autostart/${DESKTOP_FILE}"; }

render_desktop() {
  local py="$1"
  cat <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=Ollama Front Tray
Comment=System tray status for the ollama-front proxy
Exec=${py} ${TRAY_PY}
Path=${SCRIPT_DIR}
Terminal=false
X-GNOME-Autostart-enabled=true
EOF
}

install_linux() {
  local py dest
  py="$(resolve_python)"
  dest="$(linux_dest)"
  say "Using Python: ${py}"
  say "Installing XDG autostart entry: ${dest}"
  local content
  content="$(render_desktop "$py")"

  if [[ "$DRY_RUN" -eq 1 ]]; then
    printf '[dry-run] --- %s ---\n%s\n[dry-run] end of desktop entry\n' "$DESKTOP_FILE" "$content"
    say "[dry-run] would create $(dirname "$dest") if needed"
    return 0
  fi

  mkdir -p "$(dirname "$dest")"
  printf '%s\n' "$content" > "$dest"
  chmod 644 "$dest"
  say "Installed. The tray will start on next graphical login."
  say "To start it now: ${py} ${TRAY_PY} &"
}

uninstall_linux() {
  local dest
  dest="$(linux_dest)"
  if [[ -e "$dest" ]]; then
    run rm -f "$dest"
    say "Removed ${dest}"
  else
    say "Not installed: ${dest}"
  fi
}

status_linux() {
  local dest
  dest="$(linux_dest)"
  if [[ -e "$dest" ]]; then
    say "Installed: ${dest}"
    say "---"
    cat "$dest"
  else
    say "Not installed: ${dest}"
    exit 1
  fi
}

# --- macOS (LaunchAgent) -----------------------------------------------------

mac_dest() { echo "${HOME}/Library/LaunchAgents/${LAUNCHD_LABEL}.plist"; }
mac_log()  { echo "${HOME}/Library/Logs/ollama-front-tray.log"; }

render_plist() {
  local py="$1" log="$2"
  cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LAUNCHD_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${py}</string>
    <string>${TRAY_PY}</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${SCRIPT_DIR}</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>5</integer>
  <key>StandardOutPath</key>
  <string>${log}</string>
  <key>StandardErrorPath</key>
  <string>${log}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
  </dict>
</dict>
</plist>
EOF
}

install_darwin() {
  local py dest log uid plist
  py="$(resolve_python)"
  dest="$(mac_dest)"
  log="$(mac_log)"
  uid="$(id -u)"
  say "Using Python: ${py}"
  say "Installing launchd user agent: ${dest}"
  plist="$(render_plist "$py" "$log")"

  if [[ "$DRY_RUN" -eq 1 ]]; then
    printf '[dry-run] --- %s ---\n%s\n[dry-run] end of plist\n' "$(basename "$dest")" "$plist"
    run launchctl bootstrap "gui/$uid" "$dest"
    return 0
  fi

  mkdir -p "$(dirname "$dest")" "$(dirname "$log")"
  printf '%s\n' "$plist" > "$dest"
  chmod 644 "$dest"
  launchctl bootstrap "gui/${uid}" "$dest" 2>/dev/null \
    || launchctl load -w "$dest" 2>/dev/null \
    || warn "launchctl bootstrap/load failed — try: launchctl bootstrap gui/${uid} ${dest}"
  launchctl enable "gui/${uid}/${LAUNCHD_LABEL}" 2>/dev/null || true
  launchctl kickstart -k "gui/${uid}/${LAUNCHD_LABEL}" 2>/dev/null || true
  say "Installed. Tray starts now and on future GUI logins."
  say "Logs: ${log}"
}

uninstall_darwin() {
  local dest uid
  dest="$(mac_dest)"
  uid="$(id -u)"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    run launchctl bootout "gui/$uid/$LAUNCHD_LABEL"
    run rm -f "$dest"
  else
    launchctl disable "gui/${uid}/${LAUNCHD_LABEL}" 2>/dev/null || true
    launchctl bootout "gui/${uid}/${LAUNCHD_LABEL}" 2>/dev/null \
      || launchctl unload -w "$dest" 2>/dev/null || true
    rm -f "$dest"
  fi
  say "Removed launchd agent."
}

status_darwin() {
  local dest uid
  dest="$(mac_dest)"
  uid="$(id -u)"
  if [[ -e "$dest" ]]; then
    say "Installed: ${dest}"
    launchctl print "gui/${uid}/${LAUNCHD_LABEL}" 2>&1 | head -n 30 || true
  else
    say "Not installed: ${dest}"
    exit 1
  fi
}

# --- main -------------------------------------------------------------------

main() {
  parse_args "$@"
  local os
  os="$(detect_os)"
  say "Detected platform: ${os} (script dir: ${SCRIPT_DIR})"

  case "$os" in
    linux)
      case "$ACTION" in
        install)   ensure_tray; install_linux ;;
        uninstall) uninstall_linux ;;
        status)    status_linux ;;
      esac
      ;;
    darwin)
      case "$ACTION" in
        install)   ensure_tray; install_darwin ;;
        uninstall) uninstall_darwin ;;
        status)    status_darwin ;;
      esac
      ;;
    unsupported:*)
      die "Unsupported platform for tray install: ${os#unsupported:}. Run manually: python3 ${TRAY_PY}"
      ;;
    *)
      die "Unsupported platform: ${os}. Run manually: python3 ${TRAY_PY}"
      ;;
  esac
}

main "$@"
