#!/usr/bin/env bash
# =============================================================================
#  deploy.sh — Snap-Bot full setup & reconfigure script
#
#  Usage:
#    ./deploy.sh               First-time install (installs deps, sets env, sets schedules)
#    ./deploy.sh --reconfigure Change schedule frequencies or env vars without reinstalling
#    ./deploy.sh --status      Show timer statuses and next run times
#    ./deploy.sh --run-now     Fire snap-bot-send immediately (outside the timer)
#    ./deploy.sh --prepare-now Fire snap-bot-prepare immediately (outside the timer)
#    ./deploy.sh --logs        Tail live journal logs for prepare & send services
# =============================================================================
set -euo pipefail

# ── Helpers ──────────────────────────────────────────────────────────────────
RED='\033[0;31m'; YELLOW='\033[1;33m'; GREEN='\033[0;32m'; CYAN='\033[0;36m'; NC='\033[0m'
info()    { echo -e "${GREEN}[INFO]${NC}  $*"; }
warn()    { echo -e "${YELLOW}[WARN]${NC}  $*"; }
err()     { echo -e "${RED}[ERROR]${NC} $*" >&2; exit 1; }
header()  { echo -e "\n${CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"; echo -e "${CYAN}  $*${NC}"; echo -e "${CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"; }

prompt_with_default() {
    # prompt_with_default "Label" "default_value" [secret]
    local label="$1" default="$2" secret="${3:-}"
    if [[ -n "$secret" ]]; then
        read -r -s -p "  ${label} [leave blank to keep existing]: " value; echo
    else
        read -r -p "  ${label} [default: ${default}]: " value
    fi
    echo "${value:-$default}"
}

prompt_secret() {
    # Prompts for a secret; shows "****" hint if a current value exists
    local label="$1" current="$2"
    local hint=""
    [[ -n "$current" ]] && hint=" [current: ****]" || hint=" [not set]"
    read -r -s -p "  ${label}${hint}: " value; echo
    echo "${value:-$current}"
}

# ── Paths ─────────────────────────────────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${SCRIPT_DIR}/.env"
TIMER_NAME="snap-bot@${USER}.timer"
PREPARE_SERVICE_NAME="snap-bot-prepare@${USER}"
PREPARE_TIMER_NAME="snap-bot-prepare@${USER}.timer"
PREPARE_SERVICE_SRC="${SCRIPT_DIR}/snap-bot-prepare.service"
PREPARE_TIMER_SRC="${SCRIPT_DIR}/snap-bot-prepare.timer"
SEND_SERVICE_NAME="snap-bot-send@${USER}"
SEND_TIMER_NAME="snap-bot-send@${USER}.timer"
SEND_SERVICE_SRC="${SCRIPT_DIR}/snap-bot-send.service"
SEND_TIMER_SRC="${SCRIPT_DIR}/snap-bot-send.timer"
SYSTEMD_DIR="/etc/systemd/system"

# ── Load existing .env if present ────────────────────────────────────────────
load_env() {
    if [[ -f "$ENV_FILE" ]]; then
        # shellcheck disable=SC1090
        set +e
        set -o allexport
        source "$ENV_FILE" 2>/dev/null
        set +o allexport
        set -e
    fi
}

# ── Mode flags ────────────────────────────────────────────────────────────────
MODE_INSTALL=true
MODE_RECONFIG=false
MODE_STATUS=false
MODE_RUN_NOW=false
MODE_PREPARE_NOW=false
MODE_LOGS=false

for arg in "$@"; do
    case "$arg" in
        --reconfigure) MODE_INSTALL=false; MODE_RECONFIG=true ;;
        --status)      MODE_INSTALL=false; MODE_STATUS=true ;;
        --run-now)     MODE_INSTALL=false; MODE_RUN_NOW=true ;;
        --prepare-now) MODE_INSTALL=false; MODE_PREPARE_NOW=true ;;
        --logs)        MODE_INSTALL=false; MODE_LOGS=true ;;
        --help|-h)
            echo "Usage: $0 [--reconfigure|--status|--run-now|--prepare-now|--logs]"
            exit 0 ;;
    esac
done

# ══════════════════════════════════════════════════════════════════════════════
#  --status
# ══════════════════════════════════════════════════════════════════════════════
if $MODE_STATUS; then
    header "Snap-Bot Timer Status"
    systemctl status "$PREPARE_TIMER_NAME" "$SEND_TIMER_NAME" --no-pager 2>/dev/null \
        || warn "Prepare/send timers not installed yet. Run ./deploy.sh to install."
    echo ""
    info "Next scheduled runs:"
    systemctl list-timers "$PREPARE_TIMER_NAME" "$SEND_TIMER_NAME" --no-pager 2>/dev/null || true
    echo ""
    info "Device status:"
    "${SCRIPT_DIR}/.venv/bin/python" "${SCRIPT_DIR}/bot.py" --status 2>&1 || true
    exit 0
fi

# ══════════════════════════════════════════════════════════════════════════════
#  --logs
# ══════════════════════════════════════════════════════════════════════════════
if $MODE_LOGS; then
    exec journalctl -u "${PREPARE_SERVICE_NAME}.service" -u "${SEND_SERVICE_NAME}.service" -f
fi

# ══════════════════════════════════════════════════════════════════════════════
#  --prepare-now  (fire draft generation immediately outside timer)
# ══════════════════════════════════════════════════════════════════════════════
if $MODE_PREPARE_NOW; then
    load_env
    header "Running snap-bot-prepare immediately"
    sudo systemctl start "${PREPARE_SERVICE_NAME}.service" \
        && info "Done! Check logs: journalctl -u ${PREPARE_SERVICE_NAME}.service -n 50" \
        || err "Service start failed — is it installed? Run ./deploy.sh first."
    exit 0
fi

# ══════════════════════════════════════════════════════════════════════════════
#  --run-now  (fire send stage immediately outside timer)
# ══════════════════════════════════════════════════════════════════════════════
if $MODE_RUN_NOW; then
    load_env
    header "Running snap-bot-send immediately"
    info "Flags: ${SNAP_BOT_FLAGS:-none (live mode)}"
    sudo systemctl start "${SEND_SERVICE_NAME}.service" \
        && info "Done! Check logs: journalctl -u ${SEND_SERVICE_NAME}.service -n 50" \
        || err "Service start failed — is it installed? Run ./deploy.sh first."
    exit 0
fi

# ══════════════════════════════════════════════════════════════════════════════
#  INSTALL / RECONFIGURE
# ══════════════════════════════════════════════════════════════════════════════
load_env   # pre-load existing values so prompts can show them as defaults

# ── 1. Install system + Python dependencies (install only) ───────────────────
if $MODE_INSTALL; then
    header "Step 1 — Installing System Dependencies"
    sudo apt-get update -qq
    sudo apt-get install -y adb python3 python3-pip python3-venv
    info "System packages OK."

    header "Step 2 — Python Virtual Environment & Packages"
    python3 -m venv "${SCRIPT_DIR}/.venv"
    "${SCRIPT_DIR}/.venv/bin/pip" install --upgrade pip -q
    "${SCRIPT_DIR}/.venv/bin/pip" install requests -q
    info "Python venv ready."
fi

# ── 2. Environment Variables ──────────────────────────────────────────────────
header "$(if $MODE_RECONFIG; then echo "Reconfigure — Environment Variables"; else echo "Step 3 — Environment Variables"; fi)"
echo "  These are saved permanently to ${ENV_FILE} and loaded by the service."
echo "  Press Enter to keep the current value."
echo ""

NEW_OPENROUTER_KEY=$(prompt_secret "OpenRouter API Key" "${OPENROUTER_API_KEY:-}")
NEW_SMTP_USER=$(prompt_with_default "Gmail SMTP user (your Gmail address)" "${SMTP_USER:-}")
NEW_SMTP_PASS=$(prompt_secret "Gmail App Password" "${SMTP_PASS:-}")
NEW_RECIPIENT=$(prompt_with_default "Recipient email for reports" "${RECIPIENT_EMAIL:-$NEW_SMTP_USER}")
echo ""
echo "  ntfy + SQLite caption approval workflow:"
NEW_NTFY_BASE=$(prompt_with_default "ntfy base URL" "${NTFY_BASE:-https://ntfy.sh}")
NEW_NTFY_DRAFT_TOPIC=$(prompt_with_default "ntfy draft topic (Approve/Skip + summary)" "${NTFY_DRAFT_TOPIC:-}")
NEW_NTFY_REPLY_TOPIC=$(prompt_with_default "ntfy reply topic (button POST target)" "${NTFY_REPLY_TOPIC:-}")
NEW_SNAP_DB_PATH=$(prompt_with_default "SQLite queue DB path" "${SNAP_DB_PATH:-snap_queue.db}")
NEW_DEFAULT_APPROVE=$(prompt_with_default "Default approve unanswered drafts? (true/false)" "${DEFAULT_APPROVE:-false}")
NEW_SNAP_DRAFT_COUNT=$(prompt_with_default "Draft captions to generate per --prepare run" "${SNAP_DRAFT_COUNT:-1}")

# ── 3. Bot Mode (dry-run or live) ─────────────────────────────────────────────
header "$(if $MODE_RECONFIG; then echo "Reconfigure — Bot Mode"; else echo "Step 4 — Bot Mode"; fi)"
echo "  Dry-run:  Runs the full flow but skips the final send tap. Safe for testing."
echo "  Live:     Sends the actual snap."
echo ""
CURRENT_FLAGS="${SNAP_BOT_FLAGS:-}"
if [[ "$CURRENT_FLAGS" == *"--dry-run"* ]]; then
    CURRENT_MODE="dry-run"
else
    CURRENT_MODE="live"
fi

read -r -p "  Mode? [dry-run / live] (current: ${CURRENT_MODE}): " input_mode
input_mode="${input_mode:-$CURRENT_MODE}"
case "$input_mode" in
    dry*) NEW_FLAGS="--dry-run" ;;
    live) NEW_FLAGS="" ;;
    *)    warn "Unrecognised input '${input_mode}', keeping current mode: ${CURRENT_MODE}"; NEW_FLAGS="$CURRENT_FLAGS" ;;
esac

# ── 4. Schedule Frequencies (Prepare & Send) ─────────────────────────────────
header "$(if $MODE_RECONFIG; then echo "Reconfigure — Schedule Frequencies"; else echo "Step 5 — Schedule Frequencies"; fi)"
cat <<'EOF'
  Enter systemd OnCalendar expressions for the two decoupled timers. Examples:
    *-*-* 08:00:00            → every day at 08:00 (prepare drafts)
    *-*-* 09:00:00            → every day at 09:00 (poll replies & send)
    Mon..Fri *-*-* 08:00:00   → weekdays at 08:00

  Press Enter to keep the current value.
EOF
echo ""

CURRENT_PREPARE_CAL=$(systemctl cat "$PREPARE_TIMER_NAME" 2>/dev/null \
    | grep '^OnCalendar=' | head -1 | cut -d= -f2 || echo "")
[[ -z "$CURRENT_PREPARE_CAL" ]] && CURRENT_PREPARE_CAL="*-*-* 08:00:00"

read -r -p "  Prepare OnCalendar [current: ${CURRENT_PREPARE_CAL}]: " input_prepare_cal
NEW_PREPARE_CAL="${input_prepare_cal:-$CURRENT_PREPARE_CAL}"

CURRENT_SEND_CAL=$(systemctl cat "$SEND_TIMER_NAME" 2>/dev/null \
    | grep '^OnCalendar=' | head -1 | cut -d= -f2 || echo "")
[[ -z "$CURRENT_SEND_CAL" ]] && CURRENT_SEND_CAL="*-*-* 09:00:00"

read -r -p "  Send OnCalendar [current: ${CURRENT_SEND_CAL}]: " input_send_cal
NEW_SEND_CAL="${input_send_cal:-$CURRENT_SEND_CAL}"

# Validate with systemd-analyze if available
if command -v systemd-analyze &>/dev/null; then
    for cal_expr in "$NEW_PREPARE_CAL" "$NEW_SEND_CAL"; do
        if ! systemd-analyze calendar "$cal_expr" &>/dev/null; then
            warn "systemd-analyze reports '${cal_expr}' may be invalid — double-check the syntax."
            read -r -p "  Continue anyway? [y/N]: " cont
            [[ "${cont,,}" == "y" ]] || err "Aborted."
        fi
    done
fi

# ── 5. Write .env file and update config.json ─────────────────────────────────
header "Writing .env & Updating config.json"

PYTHON="${SCRIPT_DIR}/.venv/bin/python"
if [[ ! -x "$PYTHON" ]]; then
    PYTHON="$(command -v python3)"
fi

"$PYTHON" - "$SCRIPT_DIR" "$NEW_OPENROUTER_KEY" "$NEW_SMTP_USER" "$NEW_SMTP_PASS" "$NEW_RECIPIENT" "$NEW_FLAGS" \
    "$NEW_NTFY_BASE" "$NEW_NTFY_DRAFT_TOPIC" "$NEW_NTFY_REPLY_TOPIC" "$NEW_SNAP_DB_PATH" \
    "$NEW_DEFAULT_APPROVE" "$NEW_SNAP_DRAFT_COUNT" <<'PYEOF'
import sys
import json
import pathlib

script_dir   = pathlib.Path(sys.argv[1]).resolve()
api_key      = sys.argv[2].strip()
smtp_user    = sys.argv[3].strip()
smtp_pass    = sys.argv[4].strip()
recip        = sys.argv[5].strip()
flags        = sys.argv[6].strip()
ntfy_base    = sys.argv[7].strip()
draft_topic  = sys.argv[8].strip()
reply_topic  = sys.argv[9].strip()
db_path      = sys.argv[10].strip()
def_approve  = sys.argv[11].strip()
draft_count  = sys.argv[12].strip()

# Safely write .env (wrap in quotes to preserve spaces/special chars)
env_file = script_dir / ".env"
with open(env_file, "w", encoding="utf-8") as f:
    f.write("# snap-bot environment variables — managed by deploy.sh\n")
    f.write("# Edit manually or run: ./deploy.sh --reconfigure\n")
    f.write(f'OPENROUTER_API_KEY="{api_key}"\n')
    f.write(f'SMTP_USER="{smtp_user}"\n')
    f.write(f'SMTP_PASS="{smtp_pass}"\n')
    f.write(f'RECIPIENT_EMAIL="{recip}"\n')
    f.write(f'SNAP_BOT_FLAGS="{flags}"\n')
    f.write(f'NTFY_BASE="{ntfy_base}"\n')
    f.write(f'NTFY_DRAFT_TOPIC="{draft_topic}"\n')
    f.write(f'NTFY_REPLY_TOPIC="{reply_topic}"\n')
    f.write(f'SNAP_DB_PATH="{db_path}"\n')
    f.write(f'DEFAULT_APPROVE="{def_approve}"\n')
    f.write(f'SNAP_DRAFT_COUNT="{draft_count}"\n')

# Patch config.json
cfg_path = script_dir / "config.json"
if cfg_path.exists():
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        cfg = {}
else:
    cfg = {}

email = cfg.setdefault("email_notifications", {})
nr    = cfg.setdefault("news_quote", {})

if smtp_user: email["smtp_user"] = smtp_user
if smtp_pass: email["smtp_password"] = smtp_pass
if recip:     email["recipient_email"] = recip
if api_key:   nr["openrouter_api_key"] = api_key

with open(cfg_path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=2)

print("  config.json updated.")
PYEOF

chmod 600 "$ENV_FILE"
info "Saved to ${ENV_FILE} (mode 600)."

# ── 6. Install / update systemd units ────────────────────────────────────────
header "Installing systemd Prepare + Send Services & Timers"

PREPARE_SVC_TMP=$(mktemp)
PREPARE_TMR_TMP=$(mktemp)
SEND_SVC_TMP=$(mktemp)
SEND_TMR_TMP=$(mktemp)

sed "s|__DIR__|${SCRIPT_DIR}|g" "$PREPARE_SERVICE_SRC" > "$PREPARE_SVC_TMP"
sed "s|^OnCalendar=.*|OnCalendar=${NEW_PREPARE_CAL}|" "$PREPARE_TIMER_SRC" > "$PREPARE_TMR_TMP"
sed "s|__DIR__|${SCRIPT_DIR}|g" "$SEND_SERVICE_SRC" > "$SEND_SVC_TMP"
sed "s|^OnCalendar=.*|OnCalendar=${NEW_SEND_CAL}|" "$SEND_TIMER_SRC" > "$SEND_TMR_TMP"

sudo install -m 644 "$PREPARE_SVC_TMP" "${SYSTEMD_DIR}/snap-bot-prepare@.service"
sudo install -m 644 "$PREPARE_TMR_TMP" "${SYSTEMD_DIR}/${PREPARE_TIMER_NAME}"
sudo install -m 644 "$SEND_SVC_TMP"    "${SYSTEMD_DIR}/snap-bot-send@.service"
sudo install -m 644 "$SEND_TMR_TMP"    "${SYSTEMD_DIR}/${SEND_TIMER_NAME}"
rm -f "$PREPARE_SVC_TMP" "$PREPARE_TMR_TMP" "$SEND_SVC_TMP" "$SEND_TMR_TMP"

sudo systemctl daemon-reload

# Disable the legacy single-shot timer if it was enabled, to avoid duplicate sends
if systemctl is-enabled --quiet "${TIMER_NAME}" 2>/dev/null; then
    sudo systemctl disable --now "${TIMER_NAME}"
    warn "Disabled legacy ${TIMER_NAME} so it does not double-send."
fi

sudo systemctl enable --now "${PREPARE_TIMER_NAME}" 2>/dev/null \
    || { sudo systemctl enable "${PREPARE_TIMER_NAME}"; sudo systemctl restart "${PREPARE_TIMER_NAME}"; }
sudo systemctl enable --now "${SEND_TIMER_NAME}" 2>/dev/null \
    || { sudo systemctl enable "${SEND_TIMER_NAME}"; sudo systemctl restart "${SEND_TIMER_NAME}"; }

info "Prepare and Send timers enabled and running."

# ── 7. Summary ────────────────────────────────────────────────────────────────
header "✅ All Done!"
echo ""
echo "  Prepare schedule : ${NEW_PREPARE_CAL}"
echo "  Send schedule    : ${NEW_SEND_CAL}"
echo "  Bot mode         : ${input_mode}"
echo "  ntfy base        : ${NEW_NTFY_BASE}"
echo "  Queue DB         : ${NEW_SNAP_DB_PATH}"
echo "  Default approve  : ${NEW_DEFAULT_APPROVE}"
echo "  Draft count      : ${NEW_SNAP_DRAFT_COUNT}"
echo "  Env file         : ${ENV_FILE}"
echo ""
echo "  Useful commands:"
echo "    ./deploy.sh --status        → next run times + device status"
echo "    ./deploy.sh --prepare-now   → generate & publish drafts immediately"
echo "    ./deploy.sh --run-now       → poll replies & send immediately"
echo "    ./deploy.sh --logs          → live journal log tail (prepare & send)"
echo "    ./deploy.sh --reconfigure   → change schedules / env vars"
echo ""
systemctl list-timers "${PREPARE_TIMER_NAME}" "${SEND_TIMER_NAME}" --no-pager 2>/dev/null || true
