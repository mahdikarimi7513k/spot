#!/usr/bin/env bash
# SpotPlayer Player (Telegram) — one-command installer for Ubuntu 22.04+
# Usage:
#   ./install.sh                         (asks only BOT_TOKEN + ADMIN_ID)
#   BOT_TOKEN=... ADMIN_ID=... ./install.sh
set -euo pipefail
cd "$(dirname "$0")"
PROJECT_DIR="$(pwd)"

echo "=== SpotPlayer Player installer (Ubuntu 22.04+) ==="

# ---------- prompts: only token + admin id ----------
if [ -z "${BOT_TOKEN:-}" ]; then
  read -rsp "BOT_TOKEN (from @BotFather): " BOT_TOKEN < /dev/tty || read -rsp "BOT_TOKEN: " BOT_TOKEN
  echo
fi
if [ -z "${ADMIN_ID:-}" ]; then
  read -rp "ADMIN_ID (numeric Telegram id): " ADMIN_ID < /dev/tty || read -rp "ADMIN_ID: " ADMIN_ID
fi
case "${BOT_TOKEN}" in
  *:*) ;;
  *) echo "ERROR: BOT_TOKEN must look like 123456:AA..." >&2; exit 1 ;;
esac
case "${ADMIN_ID}" in
  ''|*[!0-9]*) echo "ERROR: ADMIN_ID must be numeric" >&2; exit 1 ;;
esac
export BOT_TOKEN ADMIN_ID

# API_ID / API_HASH keep their built-in defaults unless already in env/.env
API_ID="${API_ID:-20293679}"
API_HASH="${API_HASH:-e79617d740ae6defd2bb3e1d6d9d77d0}"

# ---------- system packages (best effort) ----------
if command -v apt-get >/dev/null 2>&1; then
  SUDO=""
  [ "$(id -u)" -ne 0 ] && SUDO="sudo"
  $SUDO apt-get update -qq || true
  $SUDO apt-get install -y -qq curl ca-certificates xz-utils libffi-dev >/dev/null 2>&1 || true
fi

# ---------- Python 3.12 (Ubuntu 22.04 ships 3.10) via uv ----------
PY312=""
if command -v uv >/dev/null 2>&1; then
  uv python install 3.12 >/dev/null 2>&1 || true
  PY312="$(uv python find 3.12 2>/dev/null || true)"
fi
if [ -z "${PY312}" ] && command -v python3.12 >/dev/null 2>&1; then
  PY312="$(command -v python3.12)"
fi
if [ -z "${PY312}" ]; then
  echo "Installing uv (standalone Python manager)..."
  curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1 || true
  export PATH="$HOME/.local/bin:$PATH"
  if command -v uv >/dev/null 2>&1; then
    uv python install 3.12 >/dev/null 2>&1 || true
    PY312="$(uv python find 3.12 2>/dev/null || true)"
  fi
fi
if [ -z "${PY312}" ]; then
  echo "ERROR: Python 3.12 not available. Install uv from https://docs.astral.sh/uv/ and re-run." >&2
  exit 1
fi
echo "Python: $PY312 ($("$PY312" --version))"

if [ ! -d .venv ]; then
  "$PY312" -m venv .venv
fi
.venv/bin/python -m pip install -q --upgrade pip
.venv/bin/python -m pip install -q -r requirements.txt
echo "Dependencies installed into .venv"

# ---------- Node.js v24 (matches bundled decoder assets) ----------
if [ ! -x ./node/bin/node ]; then
  ARCH="$(uname -m)"
  case "$ARCH" in
    x86_64) NODE_ARCH=x64 ;;
    aarch64|arm64) NODE_ARCH=arm64 ;;
    *) echo "ERROR: unsupported architecture $ARCH" >&2; exit 1 ;;
  esac
  NODE_VER="v24.21.0"
  echo "Downloading Node $NODE_VER (linux-$NODE_ARCH)..."
  curl -fsSL "https://nodejs.org/dist/${NODE_VER}/node-${NODE_VER}-linux-${NODE_ARCH}.tar.xz" -o /tmp/node.tar.xz
  mkdir -p ./node
  tar -xJf /tmp/node.tar.xz -C ./node --strip-components=1
  rm -f /tmp/node.tar.xz
fi
echo "Node: $(./node/bin/node --version)"

# ---------- .env (only token + admin are required) ----------
cat > .env <<EOF
BOT_TOKEN=${BOT_TOKEN}
ADMIN_ID=${ADMIN_ID}
API_ID=${API_ID}
API_HASH=${API_HASH}
SPOT_RUNTIME_BIN=./runtime.bin
SPOT_NODE_EXE=./node/bin/node
EOF
chmod 600 .env
mkdir -p data logs
echo ".env written (BOT_TOKEN + ADMIN_ID prompted; API_ID/API_HASH defaults kept)"

# ---------- start: systemd if available, else nohup ----------
if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
  SUDO=""; [ "$(id -u)" -ne 0 ] && SUDO="sudo"
  SERVICE=/etc/systemd/system/spotplayer-bot.service
  $SUDO tee "$SERVICE" >/dev/null <<EOF
[Unit]
Description=SpotPlayer Player Telegram Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${PROJECT_DIR}
EnvironmentFile=${PROJECT_DIR}/.env
ExecStart=${PROJECT_DIR}/.venv/bin/python -u -m spotplayer_bot
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
  $SUDO systemctl daemon-reload
  $SUDO systemctl enable spotplayer-bot >/dev/null 2>&1 || true
  $SUDO systemctl restart spotplayer-bot
  echo "Service installed and started: spotplayer-bot"
  echo "  status: systemctl status spotplayer-bot"
  echo "  logs:   journalctl -u spotplayer-bot -f"
else
  nohup .venv/bin/python -u -m spotplayer_bot > logs/bot.log 2>&1 &
  echo $! > bot.pid
  echo "Started in background (PID $(cat bot.pid)), logs: logs/bot.log"
fi
echo "Done. Open your bot in Telegram and press /start."
