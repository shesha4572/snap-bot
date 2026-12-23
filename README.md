# Snapchat Shortcut Daily Automation Bot

Automates taking a daily snap and sending it to your friends shortcut (streak maintenance) via real Android device automation over ADB. No Snapchat API — runs on genuine hardware, zero ban risk.

## Features

- **Zero Ban Risk** — ADB touch simulation on a real Android device, indistinguishable from a human tap.
- **Gen Z AI News Captions** — Pulls the top 25 global headlines daily, picks the most relatable story for 20–25 year-olds, and generates a witty one-liner (≤ 75 chars) via OpenRouter.
- **Decoupled Human-in-the-Loop Approval** — Two-stage workflow using `ntfy` and local SQLite (`snap_queue.db`). No webhooks, no background daemon, no blocking wait loops.
- **Uncaptioned Fallback** — If no approved captions exist from the last 24h during send, the bot logs cleanly and sends a snap with no caption.
- **Automatic Queue Pruning** — Captions older than 48h are deleted from SQLite automatically.
- **Post-Run Email Report** — Win or fail, you get an email with the status, the caption, the verbose log, and a screenshot of the captioned snap. All temporary files self-delete from disk after sending.
- **Dry-Run Mode** — Test the flow against your configured `dry_run_recipient` instead of the shortcut.
- **Two `systemd` Timers** — Separate timers for preparing drafts (`snap-bot-prepare`) and polling replies + sending (`snap-bot-send`). Change schedules or env vars any time with `./deploy.sh --reconfigure`.
- **Pi Zero 2 W Ready** — Python 3.11+, stdlib `sqlite3` + `requests`, < 35 MB RAM.

---

## Requirements

- Linux host (Ubuntu / Debian / Raspberry Pi OS)
- Android phone with **Wireless Debugging** enabled (Android 11+)
- Python 3.11+
- ADB (`apt install adb`)
- An [OpenRouter](https://openrouter.ai) API key (free tier works)
- A Gmail account with an [App Password](https://myaccount.google.com/apppasswords) for email reports

---

## Installation

### 1. Clone the repo

```bash
git clone https://github.com/<you>/snap-bot.git ~/snap-bot
cd ~/snap-bot
```

### 2. Enable Wireless Debugging on your phone

`Settings → Developer Options → Wireless Debugging → Enable`

Note the IP address shown there.

### 3. Run the deploy script

```bash
chmod +x deploy.sh
./deploy.sh
```

The script will interactively ask for:

| Prompt | What to enter |
|---|---|
| **OpenRouter API key** | From [openrouter.ai/keys](https://openrouter.ai/keys) |
| **Gmail SMTP user** | Your Gmail address |
| **Gmail App Password** | From Google Account → Security → App Passwords |
| **Recipient email** | Where to send run reports |
| **ntfy base URL** | Defaults to `https://ntfy.sh` |
| **ntfy draft topic** | Private topic for Approve/Skip drafts and run summaries |
| **ntfy reply topic** | Private topic where Approve/Skip buttons POST `yes:<id>` / `no:<id>` |
| **SQLite queue DB path** | Defaults to `snap_queue.db` |
| **Default approve** | `true` to auto-approve unanswered drafts on send, or `false` (default) |
| **Draft count** | Draft captions generated per `--prepare` run (default `1`) |
| **Bot mode** | `dry-run` to test, `live` to actually send |
| **Prepare / Send schedules** | Two systemd `OnCalendar` expressions (e.g. `08:00` prepare, `09:00` send) |

Schedule examples:
```
*-*-* 08:00:00        every day at 08:00 (prepare drafts)
*-*-* 09:00:00        every day at 09:00 (poll replies & send)
*-*-* 00/4:00:00      every 4 hours
Mon..Fri *-*-* 08:00  weekdays at 08:00
```

Credentials and topic names are saved to `.env` (chmod 600) and never committed to git. See [.env.example](.env.example) for placeholders.

---

## Reconfiguring

Change schedule, mode, or credentials at any time — no reinstall needed:

```bash
./deploy.sh --reconfigure
```

---

## Manual Commands

```bash
# Check phone is reachable + battery level
.venv/bin/python bot.py --status

# Stage 1: generate draft caption(s), store in SQLite, send ntfy Approve/Skip buttons
.venv/bin/python bot.py --prepare
.venv/bin/python bot.py --prepare --count 3

# Stage 2: poll ntfy replies, prune >48h history, send 1 approved caption (last 24h) or uncaptioned snap
.venv/bin/python bot.py --send --dry-run
.venv/bin/python bot.py --send

# Direct one-shot run (generates caption and sends immediately, bypassing queue)
.venv/bin/python bot.py --now --dry-run
.venv/bin/python bot.py --now --debug
```

---

## Managing the Services

```bash
./deploy.sh --status        # next scheduled runs for prepare/send + device status
./deploy.sh --prepare-now   # generate & publish draft(s) immediately
./deploy.sh --run-now       # poll replies & send immediately
./deploy.sh --logs          # live journal log tail (prepare & send)
./deploy.sh --reconfigure   # change schedules / env vars
```

Or via systemctl directly:

```bash
systemctl status snap-bot-prepare@$USER.timer snap-bot-send@$USER.timer
systemctl list-timers snap-bot-prepare@$USER.timer snap-bot-send@$USER.timer
journalctl -u snap-bot-prepare@$USER.service -u snap-bot-send@$USER.service -f
```

---

## Configuration (`config.json`)

Credentials are managed by `deploy.sh` via `.env`. The only fields you may want to edit manually:

```json
{
  "device": "192.168.0.106:5555",
  "shortcut_emoji": "🙂",
  "news_quote": {
    "enabled": true,
    "model": "openrouter/free"
  },
  "timings": {
    "launch_delay_sec": 4.0,
    "snap_capture_delay_sec": 2.0,
    "caption_delay_sec": 1.5,
    "send_to_menu_delay_sec": 2.5,
    "shortcut_select_delay_sec": 1.5,
    "send_confirm_delay_sec": 2.0
  },
  "coordinates": {
    "shutter":        [540, 1858],
    "caption_button": [1005, 163],
    "caption_dismiss": [540, 400],
    "send_to":        [878, 2148],
    "shortcut_pill":  [194, 337],
    "select_all":     [938, 689],
    "final_send":     [960, 2140]
  }
}
```

> **Note:** Specify the full `<ip>:<port>` of your device in `device` (e.g. `192.168.0.106:5555` or whatever port is configured). Automatic port recognition has been removed to conserve CPU power on low-power devices like Raspberry Pi Zero.

> **Coordinates** are calibrated for a 1080×2400 display (Samsung Galaxy M52 5G). Re-calibrate `shortcut_pill` and other taps if your phone has a different resolution.

---

## Deploying to Raspberry Pi Zero 2 W

```bash
# From your main machine
scp -r ~/snap-bot pi@<PI_IP>:~/snap-bot

# SSH into the Pi
ssh pi@<PI_IP>
cd ~/snap-bot
chmod +x deploy.sh
./deploy.sh
```

That's it — `deploy.sh` handles venv, dependencies, and systemd on the Pi exactly the same as on any other Linux host.
