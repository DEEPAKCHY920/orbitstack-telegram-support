import logging
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator, Optional

log = logging.getLogger("orbitstack-support.db")

DUPLICATE_WINDOW_SECONDS = 60


class DatabaseError(Exception):
    """Raised when a SQLite operation fails."""


@contextmanager
def db_connection(db_path: str) -> Iterator[sqlite3.Connection]:
    """Yield a managed SQLite connection that commits/rolls back and always closes."""
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        with closing(conn):
            with conn:
                yield conn
    except sqlite3.Error as exc:
        log.exception("SQLite database operation failed")
        raise DatabaseError("Database operation failed") from exc


def init_db(db_path: str) -> None:
    """Initialize SQLite schema and safely migrate missing columns without altering existing data."""
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent and db_path != ":memory:":
        os.makedirs(parent, exist_ok=True)

    with db_connection(db_path) as con:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                telegram_id INTEGER NOT NULL,
                username TEXT,
                full_name TEXT NOT NULL,
                email TEXT,
                category TEXT NOT NULL,
                tool_name TEXT,
                details TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                admin_reply TEXT,
                screenshot_file_id TEXT,
                request_token TEXT
            )
            """
        )

        existing_cols = {
            row["name"] for row in con.execute("PRAGMA table_info(tickets)").fetchall()
        }
        if "screenshot_file_id" not in existing_cols:
            con.execute("ALTER TABLE tickets ADD COLUMN screenshot_file_id TEXT")
            log.info("Migrated tickets table: added screenshot_file_id column")
        if "request_token" not in existing_cols:
            con.execute("ALTER TABLE tickets ADD COLUMN request_token TEXT")
            log.info("Migrated tickets table: added request_token column")

        con.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_tickets_request_token
            ON tickets(request_token)
            WHERE request_token IS NOT NULL
            """
        )
    log.info("SQLite database initialized at %s", db_path)


def create_ticket(
    db_path: str,
    *,
    telegram_id: int,
    username: str,
    full_name: str,
    email: str,
    category: str,
    tool_name: str,
    details: str,
    screenshot_file_id: str = "",
    request_token: Optional[str] = None,
) -> tuple[int, bool, str]:
    """Insert a support ticket with duplicate protection.

    Returns (ticket_id, created, created_at). If a duplicate submission is detected,
    created is False and the existing ticket_id is returned.
    """
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat(timespec="seconds")
    cutoff_iso = (now - timedelta(seconds=DUPLICATE_WINDOW_SECONDS)).isoformat(timespec="seconds")

    with db_connection(db_path) as con:
        if request_token:
            existing = con.execute(
                "SELECT id, created_at FROM tickets WHERE request_token = ?",
                (request_token,),
            ).fetchone()
            if existing:
                log.warning(
                    "Duplicate ticket prevented by request_token=%s (existing #%s)",
                    request_token,
                    existing["id"],
                )
                return int(existing["id"]), False, existing["created_at"]

        recent = con.execute(
            """
            SELECT id, created_at FROM tickets
            WHERE telegram_id = ?
              AND category = ?
              AND COALESCE(tool_name, '') = ?
              AND details = ?
              AND created_at >= ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (telegram_id, category, tool_name or "", details, cutoff_iso),
        ).fetchone()
        if recent:
            log.warning(
                "Duplicate ticket prevented within %ss window for user=%s (existing #%s)",
                DUPLICATE_WINDOW_SECONDS,
                telegram_id,
                recent["id"],
            )
            return int(recent["id"]), False, recent["created_at"]

        cur = con.execute(
            """
            INSERT INTO tickets (
                created_at, telegram_id, username, full_name, email,
                category, tool_name, details, status, screenshot_file_id, request_token
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)
            """,
            (
                now_iso,
                telegram_id,
                username or "",
                full_name,
                email or "",
                category,
                tool_name or "",
                details,
                screenshot_file_id or None,
                request_token,
            ),
        )
        ticket_id = int(cur.lastrowid)
        log.info(
            "Ticket #%s created: user_id=%s category=%s",
            ticket_id,
            telegram_id,
            category,
        )
        return ticket_id, True, now_iso


def get_ticket(db_path: str, ticket_id: int) -> Optional[dict[str, Any]]:
    """Fetch a single ticket by ID."""
    with db_connection(db_path) as con:
        row = con.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        return dict(row) if row else None


def get_stats(db_path: str) -> dict[str, int]:
    """Return total, open, and closed ticket counts."""
    with db_connection(db_path) as con:
        total = con.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
        opened = con.execute(
            "SELECT COUNT(*) FROM tickets WHERE LOWER(status) = 'open'"
        ).fetchone()[0]
        closed = con.execute(
            "SELECT COUNT(*) FROM tickets WHERE LOWER(status) = 'closed'"
        ).fetchone()[0]
        return {"total": int(total), "open": int(opened), "closed": int(closed)}


def get_recent_tickets(db_path: str, limit: int = 10) -> list[dict[str, Any]]:
    """Return the most recent tickets up to limit."""
    with db_connection(db_path) as con:
        rows = con.execute(
            """
            SELECT id, category, full_name, status, created_at
            FROM tickets
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def update_admin_reply(db_path: str, ticket_id: int, reply_message: str) -> bool:
    """Save the admin reply on a ticket. Returns True if ticket existed."""
    with db_connection(db_path) as con:
        cur = con.execute(
            "UPDATE tickets SET admin_reply = ? WHERE id = ?",
            (reply_message, ticket_id),
        )
        return cur.rowcount > 0


def update_ticket_status(db_path: str, ticket_id: int, status: str) -> bool:
    """Update ticket status ('open' or 'closed'). Returns True if ticket existed."""
    with db_connection(db_path) as con:
        cur = con.execute(
            "UPDATE tickets SET status = ? WHERE id = ?",
            (status.lower(), ticket_id),
        )
        return cur.rowcount > 0
