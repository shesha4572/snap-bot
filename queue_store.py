"""
Decoupled two-stage human-in-the-loop caption approval queue using SQLite and ntfy.
Uses only Python standard library modules plus `requests`.
"""

import json
import logging
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

import requests

logger = logging.getLogger("snap-bot")

DEFAULT_NTFY_BASE = "https://ntfy.sh"
DEFAULT_DB_PATH = "snap_queue.db"
CAPTION_SEND_WINDOW_SEC = 24 * 3600  # 24 hours
CAPTION_RETENTION_SEC = 48 * 3600    # 48 hours

_REPLY_RE = re.compile(r"^(yes|no):(\d+)$", re.IGNORECASE)


def parse_bool(value: str | None, default: bool = False) -> bool:
    """Parse an environment variable string into a boolean."""
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def get_ntfy_config(base_dir: Path | None = None) -> dict[str, Any]:
    """Read ntfy and queue settings from environment variables."""
    ntfy_base = (os.getenv("NTFY_BASE") or DEFAULT_NTFY_BASE).strip().rstrip("/")
    draft_topic = (os.getenv("NTFY_DRAFT_TOPIC") or "").strip()
    reply_topic = (os.getenv("NTFY_REPLY_TOPIC") or "").strip()
    raw_db_path = (os.getenv("SNAP_DB_PATH") or DEFAULT_DB_PATH).strip()
    default_approve = parse_bool(os.getenv("DEFAULT_APPROVE"), default=False)

    db_path = Path(raw_db_path)
    if not db_path.is_absolute() and base_dir is not None:
        db_path = base_dir / db_path

    return {
        "ntfy_base": ntfy_base,
        "draft_topic": draft_topic,
        "reply_topic": reply_topic,
        "db_path": db_path,
        "default_approve": default_approve,
    }


def _require_topics(cfg: dict[str, Any], *, need_draft: bool = False, need_reply: bool = False) -> None:
    missing = []
    if need_draft and not cfg.get("draft_topic"):
        missing.append("NTFY_DRAFT_TOPIC")
    if need_reply and not cfg.get("reply_topic"):
        missing.append("NTFY_REPLY_TOPIC")
    if missing:
        raise ValueError(
            f"Missing required environment variable(s): {', '.join(missing)}. "
            "See .env.example for configuration."
        )


def init_db(db_path: Path | str) -> sqlite3.Connection:
    """Initialize SQLite database with `captions` and `meta` tables."""
    path = Path(db_path)
    if path.parent and str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS captions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            caption TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING',
            created_at INTEGER NOT NULL,
            decided_at INTEGER,
            sent_at INTEGER,
            ntfy_msg_id TEXT
        );

        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        """
    )
    conn.commit()
    return conn


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    """Retrieve a metadata value by key."""
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row is not None else None


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    """Insert or update a metadata key-value entry."""
    conn.execute(
        """
        INSERT INTO meta (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (key, value),
    )
    conn.commit()


def insert_caption(conn: sqlite3.Connection, caption: str, created_at: int | None = None) -> int:
    """Insert a new PENDING caption and return its row ID."""
    ts = int(time.time()) if created_at is None else int(created_at)
    cur = conn.execute(
        "INSERT INTO captions (caption, status, created_at) VALUES (?, 'PENDING', ?)",
        (caption, ts),
    )
    conn.commit()
    return int(cur.lastrowid)


def set_ntfy_msg_id(conn: sqlite3.Connection, row_id: int, msg_id: str) -> None:
    """Record the ntfy publish message ID for a caption row."""
    conn.execute("UPDATE captions SET ntfy_msg_id = ? WHERE id = ?", (msg_id, row_id))
    conn.commit()


def get_oldest_pending_ts(conn: sqlite3.Connection) -> int | None:
    """Return the oldest created_at timestamp among PENDING captions, or None."""
    row = conn.execute("SELECT MIN(created_at) AS min_ts FROM captions WHERE status = 'PENDING'").fetchone()
    if row is None or row["min_ts"] is None:
        return None
    return int(row["min_ts"])


def prune_old_captions(
    conn: sqlite3.Connection,
    max_age_sec: int = CAPTION_RETENTION_SEC,
    now: int | None = None,
) -> int:
    """Delete caption rows older than `max_age_sec` (default 48 hours)."""
    current = int(time.time()) if now is None else int(now)
    cutoff = current - max_age_sec
    cur = conn.execute("DELETE FROM captions WHERE created_at < ?", (cutoff,))
    conn.commit()
    deleted = cur.rowcount if cur.rowcount is not None and cur.rowcount > 0 else 0
    if deleted:
        logger.info(f"Pruned {deleted} caption(s) older than {max_age_sec // 3600}h from database.")
    return deleted


def publish_draft_notification(
    cfg: dict[str, Any],
    row_id: int,
    caption: str,
    timeout: int = 15,
) -> str | None:
    """
    Publish a draft caption notification to {NTFY_BASE} with Approve / Skip HTTP actions.
    Returns the ntfy message ID from the JSON response.
    """
    _require_topics(cfg, need_draft=True, need_reply=True)
    base = cfg["ntfy_base"]
    reply_url = f"{base}/{cfg['reply_topic']}"

    payload = {
        "topic": cfg["draft_topic"],
        "title": f"Snap Caption #{row_id}",
        "message": caption,
        "actions": [
            {
                "action": "http",
                "label": "✅ Approve",
                "url": reply_url,
                "method": "POST",
                "body": f"yes:{row_id}",
                "clear": True,
            },
            {
                "action": "http",
                "label": "❌ Skip",
                "url": reply_url,
                "method": "POST",
                "body": f"no:{row_id}",
                "clear": True,
            },
        ],
    }

    resp = requests.post(base, json=payload, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    msg_id = data.get("id")
    return str(msg_id) if msg_id else None


def poll_and_apply_replies(
    conn: sqlite3.Connection,
    cfg: dict[str, Any],
    timeout: int = 15,
    now: int | None = None,
) -> dict[str, Any]:
    """
    Poll ntfy reply topic once (non-blocking), defensively parse NDJSON replies,
    apply the latest yes:<id> / no:<id> decision per row, and persist meta.last_reply_id.
    """
    _require_topics(cfg, need_reply=True)
    current = int(time.time()) if now is None else int(now)

    last_reply_id = get_meta(conn, "last_reply_id")
    if last_reply_id:
        since = last_reply_id
    else:
        oldest_pending = get_oldest_pending_ts(conn)
        since = str(oldest_pending if oldest_pending is not None else current - CAPTION_SEND_WINDOW_SEC)

    url = f"{cfg['ntfy_base']}/{cfg['reply_topic']}/json"
    logger.info(f"Polling ntfy replies from {url} (since={since})...")

    resp = requests.get(url, params={"poll": "1", "since": since}, timeout=timeout)
    resp.raise_for_status()

    newest_id: str | None = last_reply_id
    newest_ts: int = -1
    # Map row_id -> (decision_ts, sequence_index, status) so latest tap wins
    decisions: dict[int, tuple[int, int, str]] = {}
    events_seen = 0

    for seq_idx, raw_line in enumerate(resp.text.splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            logger.debug(f"Ignoring malformed ntfy JSON line: {line!r}")
            continue

        if not isinstance(event, dict) or event.get("event") != "message":
            continue

        events_seen += 1
        msg_id = event.get("id")
        try:
            msg_ts = int(event.get("time"))
        except (TypeError, ValueError):
            msg_ts = current

        if msg_id and (msg_ts > newest_ts or (msg_ts == newest_ts and newest_id != msg_id)):
            newest_ts = msg_ts
            newest_id = str(msg_id)

        body = str(event.get("message") or "").strip()
        match = _REPLY_RE.match(body)
        if not match:
            logger.debug(f"Ignoring non-command reply message: {body!r}")
            continue

        action, raw_row_id = match.groups()
        row_id = int(raw_row_id)
        new_status = "APPROVED" if action.lower() == "yes" else "SKIPPED"

        prev = decisions.get(row_id)
        if prev is None or (msg_ts, seq_idx) >= (prev[0], prev[1]):
            decisions[row_id] = (msg_ts, seq_idx, new_status)

    approved_by_reply = 0
    skipped_by_reply = 0
    for row_id, (decided_ts, _, new_status) in decisions.items():
        cur = conn.execute(
            """
            UPDATE captions
            SET status = ?, decided_at = ?
            WHERE id = ? AND status NOT IN ('SENT', 'FAILED')
            """,
            (new_status, decided_ts, row_id),
        )
        if cur.rowcount:
            if new_status == "APPROVED":
                approved_by_reply += 1
            else:
                skipped_by_reply += 1

    default_approved = 0
    if cfg.get("default_approve"):
        cur = conn.execute(
            """
            UPDATE captions
            SET status = 'APPROVED', decided_at = ?
            WHERE status = 'PENDING'
            """,
            (current,),
        )
        default_approved = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

    if newest_id and newest_id != last_reply_id:
        set_meta(conn, "last_reply_id", newest_id)
    else:
        conn.commit()

    return {
        "since": since,
        "events_seen": events_seen,
        "decisions_applied": len(decisions),
        "approved_by_reply": approved_by_reply,
        "skipped_by_reply": skipped_by_reply,
        "default_approved": default_approved,
        "last_reply_id": newest_id,
    }


def get_approved_captions(
    conn: sqlite3.Connection,
    max_age_sec: int = CAPTION_SEND_WINDOW_SEC,
    now: int | None = None,
) -> list[tuple[int, str]]:
    """
    Query APPROVED captions ordered by id ASC and return those generated
    within the last `max_age_sec` (default 24 hours).
    """
    current = int(time.time()) if now is None else int(now)
    cutoff = current - max_age_sec
    rows = conn.execute(
        "SELECT id, caption, created_at FROM captions WHERE status = 'APPROVED' ORDER BY id ASC"
    ).fetchall()
    return [(int(r["id"]), str(r["caption"])) for r in rows if int(r["created_at"]) >= cutoff]


def mark_caption_status(
    conn: sqlite3.Connection,
    row_id: int,
    status: str,
    sent_at: int | None = None,
) -> None:
    """Update a caption row's status (SENT / FAILED) immediately after ADB completes."""
    if sent_at is not None:
        conn.execute(
            "UPDATE captions SET status = ?, sent_at = ? WHERE id = ?",
            (status, int(sent_at), row_id),
        )
    else:
        conn.execute("UPDATE captions SET status = ? WHERE id = ?", (status, row_id))
    conn.commit()


def publish_summary_notification(
    cfg: dict[str, Any],
    sent: int,
    skipped: int,
    failed: int,
    note: str = "",
    timeout: int = 15,
) -> str | None:
    """Send one final summary notification to NTFY_DRAFT_TOPIC."""
    _require_topics(cfg, need_draft=True)
    message = f"sent: {sent}, skipped: {skipped}, failed: {failed}"
    if note:
        message = f"{message}\n{note}"

    payload = {
        "topic": cfg["draft_topic"],
        "title": "Snap-Bot Run Summary",
        "message": message,
    }
    resp = requests.post(cfg["ntfy_base"], json=payload, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    msg_id = data.get("id")
    return str(msg_id) if msg_id else None
