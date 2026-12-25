#!/usr/bin/env bash
# =============================================================================
# install.sh: set up Pi Slicer on a Raspberry Pi (or any 64-bit Linux box).
#
#   sudo ./install.sh               install, or update an existing install
#   sudo ./install.sh --reconfigure ask the setup questions again
#   sudo ./install.sh --yes         no questions; keep current answers/defaults
#   sudo ./install.sh --uninstall   stop and remove Pi Slicer (asks about your data)
#
# Run it from the folder you cloned. It is safe to run again: it keeps your
# .env, profiles and jobs, rebuilds the image, and restarts the app.
#
# What it does:
#   1. Checks the machine (64-bit, RAM, disk, Docker).
#   2. Installs Docker only if it's missing. Existing containers are untouched.
#   3. Asks a few optional questions (Enter skips each one).
#   4. Writes .env, builds the image (downloads OrcaSlicer) and starts it.
#   5. Checks that OrcaSlicer runs inside it.
#   6. Prints the address to open on your phone (and a QR code if qrencode exists).
# =============================================================================
set -euo pipefail

# The folder this script lives in is the app folder. Everything we create
# (.env, data/) stays inside it.
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="$APP_DIR/.env"
COMPOSE=(docker compose -f "$APP_DIR/docker-compose.yml" --project-directory "$APP_DIR")

MODE="install"
ASSUME_YES=0
for arg in "$@"; do
  case "$arg" in
    --uninstall)   MODE="uninstall" ;;
    --reconfigure) MODE="reconfigure" ;;
    --yes|-y)      ASSUME_YES=1 ;;
    -h|--help)     sed -n '2,22p' "$0"; exit 0 ;;
    *) echo "Unknown option: $arg (try --help)"; exit 1 ;;
  esac
done

say()  { printf '\n\033[1m%s\033[0m\n' "$*"; }
ok()   { printf '  \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '  \033[33m!\033[0m %s\n' "$*"; }
die()  { printf '\n\033[31mSetup stopped:\033[0m %s\n' "$*" >&2; exit 1; }

# ask "Question" "default" -> echoes the answer. Enter keeps the default.
ask() {
  local q="$1" def="${2:-}" reply
  if [[ $ASSUME_YES -eq 1 ]]; then echo "$def"; return; fi
  read -r -p "  $q [${def:-skip}]: " reply </dev/tty || true
  echo "${reply:-$def}"
}
# yesno "Question" "y|n" -> returns 0 for yes
yesno() {
  local q="$1" def="${2:-n}" reply
  if [[ $ASSUME_YES -eq 1 ]]; then [[ $def == y ]]; return; fi
  read -r -p "  $q [$( [[ $def == y ]] && echo Y/n || echo y/N )]: " reply </dev/tty || true
  reply="${reply:-$def}"
  [[ $reply == [yY]* ]]
}
# answers "http GET url" with 2xx within 3 seconds?
reachable() { curl -fsS -m 3 -o /dev/null "$1" 2>/dev/null; }

[[ $EUID -eq 0 ]] || die "run it with sudo:  sudo ./install.sh"
[[ -f "$APP_DIR/docker-compose.yml" && -f "$APP_DIR/Dockerfile" ]] \
  || die "run this from the Pi Slicer folder (docker-compose.yml not found next to it)"

# -----------------------------------------------------------------------------
# Uninstall
# -----------------------------------------------------------------------------
if [[ $MODE == uninstall ]]; then
  say "Removing Pi Slicer"
  if command -v docker >/dev/null; then
    "${COMPOSE[@]}" down --remove-orphans 2>/dev/null || true
    docker image rm pislicer:local 2>/dev/null || true
    ok "Container and image removed"
  fi
  if [[ -d "$APP_DIR/data" ]] && yesno "Also delete your profiles and saved jobs in $APP_DIR/data?" n; then
    rm -r -- "$APP_DIR/data"
    ok "Profiles and jobs deleted"
  else
    ok "Kept your profiles and jobs in $APP_DIR/data"
  fi
  ok "Docker, Tailscale and your other containers were left as they are"
  exit 0
fi

# -----------------------------------------------------------------------------
# 1. Checks
# -----------------------------------------------------------------------------
say "1/6 Checking this machine"
ARCH="$(uname -m)"
[[ $ARCH == aarch64 || $ARCH == x86_64 ]] \
  || die "this needs a 64-bit OS (found $ARCH). On a Pi, install Raspberry Pi OS 64-bit."
ok "64-bit ($ARCH)"

MODEL="$(tr -d '\0' </proc/device-tree/model 2>/dev/null || echo "Linux computer")"
ok "$MODEL"

MEM_MB=$(( $(awk '/MemTotal/ {print $2}' /proc/meminfo) / 1024 ))
if (( MEM_MB < 1800 )); then
  die "this needs at least 2 GB of RAM (found ${MEM_MB} MB)"
elif (( MEM_MB < 3800 )); then
  warn "${MEM_MB} MB of RAM: small models are fine, big plates may be slow"
else
  ok "${MEM_MB} MB of RAM"
fi

FREE_MB=$(( $(df --output=avail -k "$APP_DIR" | tail -1) / 1024 ))
(( FREE_MB > 3000 )) || die "needs about 3 GB of free disk (found ${FREE_MB} MB)"
ok "${FREE_MB} MB free disk"

reachable https://api.github.com || die "no internet connection to GitHub (needed to download OrcaSlicer)"
ok "Internet connection"

# -----------------------------------------------------------------------------
# 2. Docker
# -----------------------------------------------------------------------------
say "2/6 Docker"
if command -v docker >/dev/null && docker compose version >/dev/null 2>&1; then
  ok "Docker is already installed ($(docker --version | cut -d, -f1))"
else
  if yesno "Docker isn't installed. Install it now (official Docker script)?" y; then
    curl -fsSL https://get.docker.com | sh
    ok "Docker installed"
  else
    die "Pi Slicer runs in Docker. Install Docker, then run this again."
  fi
fi
systemctl enable --now docker >/dev/null 2>&1 || true

# -----------------------------------------------------------------------------
# 3. Questions (earlier answers become the defaults)
# -----------------------------------------------------------------------------
# Load the current .env, if any, so a re-run keeps your answers.
PORT=8090; SPOOLMAN_URL=""; MOONRAKER_URL=""; APP_PASSWORD=""
SLICER_CPUS=""; SLICER_MEM=""; ORCA_VERSION="2.5.4"; JOB_KEEP_DAYS=7
FIRST_RUN=1
if [[ -f $ENV_FILE ]]; then
  FIRST_RUN=0
  # shellcheck disable=SC1090
  set -a; source "$ENV_FILE"; set +a
fi

# Sensible limits from the RAM size: leave room for a kiosk screen, Plex, etc.
NPROC=$(nproc)
[[ -n $SLICER_CPUS ]] || SLICER_CPUS=$(( NPROC > 2 ? NPROC - 1 : 1 ))
if [[ -z $SLICER_MEM ]]; then
  if   (( MEM_MB >= 7500 )); then SLICER_MEM=4g
  elif (( MEM_MB >= 3800 )); then SLICER_MEM=2g
  else SLICER_MEM=1200m; fi
fi

if [[ $FIRST_RUN -eq 1 || $MODE == reconfigure ]]; then
  say "3/6 A few questions (press Enter to skip any)"

  # Port: suggest the next free one if 8090 is taken by something else.
  port_busy() { ss -ltnH "( sport = :$1 )" 2>/dev/null | grep -q . && ! docker ps --format '{{.Names}}' | grep -qx pislicer; }
  while port_busy "$PORT"; do PORT=$((PORT + 1)); done
  PORT="$(ask "Port for the web page" "$PORT")"

  # Spoolman: offer the one on this machine if it answers.
  if [[ -z $SPOOLMAN_URL ]] && reachable "http://localhost:7912/api/v1/info"; then
    SPOOLMAN_URL="http://localhost:7912"
    ok "Found Spoolman on this machine"
  fi
  SPOOLMAN_URL="$(ask "Spoolman address (optional), e.g. http://192.168.1.10:7912" "$SPOOLMAN_URL")"
  if [[ -n $SPOOLMAN_URL ]]; then
    reachable "${SPOOLMAN_URL%/}/api/v1/info" && ok "Spoolman answered" \
      || warn "Spoolman didn't answer now. That's fine: the spool picker turns on once it does."
  fi

  MOONRAKER_URL="$(ask "Printer address for Send to printer (optional), e.g. http://192.168.1.20:7125" "$MOONRAKER_URL")"
  if [[ -n $MOONRAKER_URL ]]; then
    reachable "${MOONRAKER_URL%/}/server/info" && ok "Printer answered" \
      || warn "The printer didn't answer now. Send to printer turns on once it does."
  fi

  if yesno "Protect the page with a password?" n; then
    read -r -s -p "  Password: " APP_PASSWORD </dev/tty; echo
    # Stored in single quotes in .env, so a ' inside it would break the file.
    [[ $APP_PASSWORD != *"'"* ]] || die "please pick a password without a ' character"
  fi

  SLICER_CPUS="$(ask "CPU cores the slicer may use (of $NPROC)" "$SLICER_CPUS")"
  SLICER_MEM="$(ask "Memory limit for the slicer" "$SLICER_MEM")"
else
  say "3/6 Keeping your settings from .env (use --reconfigure to change them)"
fi

# -----------------------------------------------------------------------------
# 4. Write .env, build and start
# -----------------------------------------------------------------------------
say "4/6 Building and starting (the first build downloads OrcaSlicer, ~10 minutes on a Pi)"
umask 077          # .env can hold a password, so only root reads it
cat > "$ENV_FILE" <<EOF
# Written by install.sh. Edit, then run: sudo ./install.sh  (or docker compose up -d)
PORT=$PORT
SPOOLMAN_URL=${SPOOLMAN_URL%/}
MOONRAKER_URL=${MOONRAKER_URL%/}
APP_PASSWORD='$APP_PASSWORD'
SLICER_CPUS=$SLICER_CPUS
SLICER_MEM=$SLICER_MEM
ORCA_VERSION=$ORCA_VERSION
JOB_KEEP_DAYS=$JOB_KEEP_DAYS
EOF
umask 022
mkdir -p "$APP_DIR/data"
ok "Settings saved to .env"

"${COMPOSE[@]}" build
"${COMPOSE[@]}" up -d
ok "Pi Slicer is running (it restarts by itself after reboots)"

# -----------------------------------------------------------------------------
# 5. Self-test: the page answers and OrcaSlicer runs inside the container
# -----------------------------------------------------------------------------
say "5/6 Checking it works"
for _ in $(seq 1 30); do
  reachable "http://localhost:$PORT/api/health" && break
  sleep 2
done
reachable "http://localhost:$PORT/api/health" || die "the web page didn't start. See: docker logs pislicer"
ok "Web page is up"

# Load the test cube in OrcaSlicer (prints model info, needs no profiles).
if docker exec pislicer sh -c 'xvfb-run -a /opt/orca/AppRun --datadir /data/orca-data --info /app/app/static/testcube.stl' \
     >/tmp/pislicer-selftest.log 2>&1; then
  ok "OrcaSlicer runs ($(docker exec pislicer head -1 /opt/orca/PISLICER_ORCA_VERSION 2>/dev/null))"
else
  warn "OrcaSlicer didn't run cleanly. Details: /tmp/pislicer-selftest.log"
  warn "The page still works; please send that log so we can fix it."
fi

# -----------------------------------------------------------------------------
# 6. How to connect
# -----------------------------------------------------------------------------
say "6/6 Open it on your phone"
LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
URL="http://${LAN_IP:-$(hostname)}:$PORT"
echo "  On your home network:  $URL"
if command -v tailscale >/dev/null && TS_NAME="$(tailscale status --json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' 2>/dev/null)" && [[ -n $TS_NAME ]]; then
  echo "  Over Tailscale:        http://$TS_NAME:$PORT"
  echo "  For HTTPS (needed for the Share menu in Chrome), run once:"
  echo "    sudo tailscale serve --bg --https=8443 http://localhost:$PORT"
  echo "  then open https://$TS_NAME:8443  (8443 leaves port 443 free for SpoolTag or anything else)"
fi
if command -v qrencode >/dev/null; then
  echo
  qrencode -t ansiutf8 "$URL"
fi
echo
echo "  Next: open the page, go to Profiles, and upload your slicer presets."
echo "  Update later with: git pull && sudo ./install.sh"
