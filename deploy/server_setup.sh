#!/usr/bin/env bash
# Job Applier Agent - one-command server RESET + SETUP for Ubuntu 22.04/24.04 (e.g. Oracle Cloud 1 GB VM).
#
#   bash deploy/server_setup.sh            # asks you to type RESET before wiping anything
#   bash deploy/server_setup.sh --yes      # no questions (keeps an existing .env / profile)
#   bash deploy/server_setup.sh --fresh    # also wipes the agent's previous job history (~/.jobapplier)
#   bash deploy/update.sh                  # later: git pull + reinstall + restart (no reset)
#
# 1. RESET (everything is backed up to ~/server-reset-backup-<time>/ first):
#    your crontab and root's, custom /etc/cron.d files, custom systemd services/timers (not from packages,
#    not snap/cloud/ssh system units), Docker containers, tmux/screen sessions, your leftover
#    python/node/java processes, and an old ~/jobapplier install.
# 2. SETUP: system packages, Python 3.11+, 4 GB swap, timezone, the app in ~/jobapplier, Python packages,
#    Chromium for auto-apply, .env (via the setup wizard), and a systemd service that starts on boot and
#    restarts on crash. Re-run the same command any time to update to a new zip.
set -euo pipefail

YES=0; FRESH=0; UPDATE=0
for arg in "$@"; do
  case "$arg" in
    --yes|-y) YES=1 ;;
    --fresh) FRESH=1 ;;
    --update) UPDATE=1; YES=1 ;;  # used by deploy/update.sh: no reset, no questions
    *) echo "Unknown option: $arg"; exit 2 ;;
  esac
done

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP="$HOME/jobapplier"
ME="$(id -un)"
SERVICE="jobapplier"
BACKUP="$HOME/server-reset-backup-$(date +%Y%m%d-%H%M%S)"
KEEP_UNITS='^(snap\.|cloud|oracle|ssh|iscsi|multipath|systemd|dbus|getty|serial-getty|networkd|unattended|apport|rsyslog|ufw|chrony|polkit|udisks|ModemManager|snapd)'

say()  { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m!! %s\033[0m\n' "$*"; }

[ "$(id -u)" -ne 0 ] || { echo "Run this as your normal user (e.g. ubuntu), not root. It uses sudo when needed."; exit 1; }
command -v apt-get >/dev/null || { echo "This installer supports Ubuntu (apt). Create the server with an Ubuntu image."; exit 1; }
[ -f "$SRC/main.py" ] || { echo "Run this from the unzipped Jobapplier folder (deploy/server_setup.sh)."; exit 1; }
sudo -n true || { echo "This needs password-free sudo (default on Oracle/cloud Ubuntu images)."; exit 1; }

# ------------------------------------------------------------------ 1. RESET
custom_units() {
  for u in /etc/systemd/system/*.service /etc/systemd/system/*.timer; do
    [ -f "$u" ] && [ ! -L "$u" ] || continue
    name="$(basename "$u")"
    [[ "$name" =~ $KEEP_UNITS ]] && continue
    dpkg -S "$u" >/dev/null 2>&1 && continue
    echo "$name"
  done
}
custom_cron() {
  for f in /etc/cron.d/*; do
    [ -f "$f" ] || continue
    dpkg -S "$f" >/dev/null 2>&1 && continue
    echo "$f"
  done
}

mkdir -p "$BACKUP"
if [ "$UPDATE" -eq 0 ]; then
say "Server reset - this will remove:"
echo "  * crontab of $ME:    $( (crontab -l 2>/dev/null || true) | grep -cv '^\s*#\|^\s*$' || true) job(s)"
echo "  * crontab of root:   $( (sudo crontab -l 2>/dev/null || true) | grep -cv '^\s*#\|^\s*$' || true) job(s)"
echo "  * custom cron files: $(custom_cron | tr '\n' ' ')"
echo "  * custom services:   $(custom_units | tr '\n' ' ')"
if command -v docker >/dev/null; then echo "  * docker containers: $(sudo docker ps -aq | wc -l)"; fi
echo "  * tmux/screen sessions and your running python/node/java processes"
[ -d "$APP" ] && [ "$APP" != "$SRC" ] && echo "  * old install: $APP (your .env and profile.yaml are kept)"
[ "$FRESH" -eq 1 ] && echo "  * agent job history: ~/.jobapplier (--fresh)"
echo "  Backup of everything removed: $BACKUP"
if [ "$YES" -ne 1 ]; then
  read -r -p "Type RESET to continue: " answer
  [ "$answer" = "RESET" ] || { echo "Cancelled. Nothing was changed."; exit 1; }
fi

if crontab -l >"$BACKUP/crontab-$ME.txt" 2>/dev/null; then crontab -r || true; echo "removed crontab of $ME"; fi
if sudo crontab -l >"$BACKUP/crontab-root.txt" 2>/dev/null; then sudo crontab -r || true; echo "removed crontab of root"; fi
for f in $(custom_cron); do sudo cp "$f" "$BACKUP/" && sudo rm -f "$f" && echo "removed $f"; done
for name in $(custom_units); do
  sudo systemctl disable --now "$name" >/dev/null 2>&1 || true
  sudo cp "/etc/systemd/system/$name" "$BACKUP/" && sudo rm -f "/etc/systemd/system/$name" && echo "removed service $name"
done
sudo systemctl daemon-reload
if command -v docker >/dev/null && [ -n "$(sudo docker ps -aq)" ]; then
  sudo docker ps -a >"$BACKUP/docker-containers.txt"
  sudo docker rm -f $(sudo docker ps -aq) >/dev/null && echo "removed docker containers"
fi
tmux kill-server 2>/dev/null || true
pkill -u "$ME" -x screen 2>/dev/null || true
pkill -u "$ME" -f '(^|/)(python[0-9.]*|node|java|php) ' 2>/dev/null || true

if [ -d "$APP" ] && [ "$APP" != "$SRC" ]; then
  [ -f "$APP/.env" ] && cp "$APP/.env" "$BACKUP/app.env"
  [ -f "$APP/config/profile.yaml" ] && cp "$APP/config/profile.yaml" "$BACKUP/profile.yaml"
  rm -rf "$APP" && echo "removed old install $APP"
fi
if [ "$FRESH" -eq 1 ] && [ -d "$HOME/.jobapplier" ]; then mv "$HOME/.jobapplier" "$BACKUP/jobapplier-data" && echo "moved job history to backup"; fi

fi

# ------------------------------------------------------------------ 2. SETUP
say "Installing system packages"
sudo apt-get update -y
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y python3 python3-venv python3-pip unzip curl rsync \
  ca-certificates tzdata software-properties-common

PY=python3
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
  say "Installing Python 3.12 (system Python is older than 3.11)"
  sudo add-apt-repository -y ppa:deadsnakes/ppa
  sudo apt-get update -y
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y python3.12 python3.12-venv
  PY=python3.12
fi

say "Swap file (1 GB RAM servers need it for the browser)"
if [ "$(swapon --show --noheadings | wc -l)" -eq 0 ]; then
  sudo fallocate -l 4G /swapfile 2>/dev/null || sudo dd if=/dev/zero of=/swapfile bs=1M count=4096 status=none
  sudo chmod 600 /swapfile && sudo mkswap /swapfile >/dev/null && sudo swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
  echo 'vm.swappiness=20' | sudo tee /etc/sysctl.d/99-jobapplier-swap.conf >/dev/null && sudo sysctl -p /etc/sysctl.d/99-jobapplier-swap.conf >/dev/null
  echo "4 GB swap enabled"
else
  echo "swap already present"
fi
sudo timedatectl set-timezone Asia/Kolkata 2>/dev/null || true

say "Installing the app into $APP"
if [ "$APP" != "$SRC" ]; then
  mkdir -p "$APP"
  rsync -a --delete --exclude '.venv' --exclude '__pycache__' --exclude 'logs' --exclude '.env' "$SRC/" "$APP/"
fi
[ -f "$APP/.env" ] || { [ -f "$BACKUP/app.env" ] && cp "$BACKUP/app.env" "$APP/.env"; } || true
if [ -f "$BACKUP/profile.yaml" ] && ! cmp -s "$BACKUP/profile.yaml" "$APP/config/profile.yaml"; then
  cp "$APP/config/profile.yaml" "$BACKUP/profile.from-zip.yaml"
  cp "$BACKUP/profile.yaml" "$APP/config/profile.yaml"
  echo "kept your previous profile.yaml (the one from the zip is in $BACKUP)"
fi

say "Python packages (a few minutes)"
"$PY" -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install -q --upgrade pip
"$APP/.venv/bin/pip" install -q -r "$APP/requirements.txt"

say "Chromium for auto-apply"
sudo "$APP/.venv/bin/python" -m playwright install-deps chromium >/dev/null
"$APP/.venv/bin/python" -m playwright install chromium >/dev/null

say "Settings (.env)"
cd "$APP"
[ -f .env ] || cp .env.example .env
chmod 600 .env
if grep -q '^LLM_PROVIDERS=ollama' .env || ! grep -q '^LLM_PROVIDERS=' .env; then
  sed -i '/^LLM_PROVIDERS=/d' .env && echo 'LLM_PROVIDERS=gemini,groq' >> .env   # no room for Ollama on 1 GB
fi
if [ "$YES" -ne 1 ] || ! grep -q '^TELEGRAM_BOT_TOKEN=.\+' .env; then
  if [ -t 0 ]; then
    "$APP/.venv/bin/python" setup_wizard.py --no-browser
  else
    warn "No terminal for questions: edit $APP/.env (Telegram, Gmail, GEMINI_API_KEY / GROQ_API_KEY) and re-run."
  fi
fi

say "Background service (starts on boot, restarts on crash)"
sudo tee "/etc/systemd/system/$SERVICE.service" >/dev/null <<EOF
[Unit]
Description=Job Applier Agent
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$ME
WorkingDirectory=$APP
ExecStart=$APP/.venv/bin/python main.py --mode all
Restart=always
RestartSec=30
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONIOENCODING=utf-8

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable "$SERVICE" >/dev/null 2>&1
if grep -q '^TELEGRAM_BOT_TOKEN=.\+' .env; then
  sudo systemctl restart "$SERVICE"
  sleep 5
  systemctl is-active --quiet "$SERVICE" && echo "service is running" || warn "service did not start: journalctl -u $SERVICE -n 50"
else
  warn "TELEGRAM_BOT_TOKEN missing in $APP/.env - fill it, then: sudo systemctl restart $SERVICE"
fi

say "Done"
cat <<EOF
  App:        $APP          Data/history: ~/.jobapplier
  Backup:     $BACKUP
  Check AI:   cd $APP && .venv/bin/python main.py --mode test-llm
  Check mail: cd $APP && .venv/bin/python main.py --mode test-email
  Live log:   tail -f $APP/logs/agent.log        (or: journalctl -u $SERVICE -f)
  Restart:    sudo systemctl restart $SERVICE    Stop: sudo systemctl stop $SERVICE
  Update:     upload the new zip, unzip it, run this same script again (add --yes to skip questions)
  Telegram:   send /start and /status to your bot
EOF
