"""The podcasts a person follows, and the episodes already handled for each.

An episode is recorded once it is handled: downloaded, or known when the follow
began. A poll downloads only what is not recorded yet.
"""
from datetime import datetime, timezone

from app import db


def list_follows() -> list[dict]:
    rows = db.query("SELECT id, feed_url, title, author, artwork, mode, created_at "
                    "FROM podcast_follow ORDER BY created_at")
    return [dict(r) for r in rows]


def get_follow(follow_id: int) -> dict | None:
    row = db.query_one("SELECT id, feed_url, title, author, artwork, mode, created_at "
                       "FROM podcast_follow WHERE id = ?", (follow_id,))
    return dict(row) if row else None


def add_follow(feed_url: str, title: str, author: str, artwork: str, mode: str) -> int:
    """Raises sqlite3.IntegrityError when the feed is already followed."""
    cursor = db.execute(
        "INSERT INTO podcast_follow (feed_url, title, author, artwork, mode, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (feed_url, title, author, artwork, mode, datetime.now(timezone.utc).isoformat()),
    )
    return cursor.lastrowid


def remove_follow(follow_id: int) -> bool:
    if get_follow(follow_id) is None:
        return False
    db.execute("DELETE FROM podcast_episode WHERE follow_id = ?", (follow_id,))
    db.execute("DELETE FROM podcast_follow WHERE id = ?", (follow_id,))
    return True


def handled(follow_id: int) -> set[str]:
    return {r["guid"] for r in db.query("SELECT guid FROM podcast_episode WHERE follow_id = ?",
                                        (follow_id,))}


def mark_handled(follow_id: int, guids: list[str]) -> None:
    for guid in guids:
        db.execute("INSERT OR IGNORE INTO podcast_episode (follow_id, guid) VALUES (?, ?)",
                   (follow_id, guid))
