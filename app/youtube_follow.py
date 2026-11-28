"""Following YouTube playlists: each new video in a followed playlist is downloaded on its own.

Same rules as following a podcast: "new" treats the videos already in the list as
handled, "all" downloads the whole list on the first poll. A video is recorded as
handled once its download is queued, so a poll never queues it twice.
"""
import asyncio
import logging
import sqlite3
from datetime import datetime, timezone

from app import db
from app.core import youtube

logger = logging.getLogger(__name__)

POLL_SECONDS = 30 * 60
MODES = ("new", "all")


class PlaylistError(Exception):
    pass


def list_follows() -> list[dict]:
    return [dict(r) for r in db.query(
        "SELECT id, playlist_id, title, mode, created_at FROM youtube_follow ORDER BY created_at")]


def _handled(follow_id: int) -> set[str]:
    return {r["video_id"] for r in db.query(
        "SELECT video_id FROM youtube_handled WHERE follow_id = ?", (follow_id,))}


def _mark(follow_id: int, video_ids: list[str]) -> None:
    for video_id in video_ids:
        db.execute("INSERT OR IGNORE INTO youtube_handled (follow_id, video_id) VALUES (?, ?)",
                   (follow_id, video_id))


def follow(url: str, mode: str) -> dict:
    """Start following the playlist a link points to. Raises PlaylistError."""
    if mode not in MODES:
        raise PlaylistError("Modalità non valida")
    list_id = youtube.playlist_id_from_link(url)
    if not list_id:
        raise PlaylistError("Il link non è una playlist YouTube")
    show = youtube.playlist_entries(list_id)
    if not show["entries"]:
        raise PlaylistError("La playlist è vuota o non è accessibile")
    try:
        cursor = db.execute(
            "INSERT INTO youtube_follow (playlist_id, title, mode, created_at) VALUES (?, ?, ?, ?)",
            (list_id, show["title"], mode, datetime.now(timezone.utc).isoformat()))
    except sqlite3.IntegrityError:
        raise PlaylistError("Questa playlist è già seguita")
    follow_id = cursor.lastrowid
    if mode == "new":
        _mark(follow_id, [e["id"] for e in show["entries"]])
    return next(r for r in list_follows() if r["id"] == follow_id)


def remove_follow(follow_id: int) -> bool:
    if not db.query_one("SELECT id FROM youtube_follow WHERE id = ?", (follow_id,)):
        return False
    db.execute("DELETE FROM youtube_handled WHERE follow_id = ?", (follow_id,))
    db.execute("DELETE FROM youtube_follow WHERE id = ?", (follow_id,))
    return True


def poll_one(row: dict) -> int:
    """Queue the videos of one follow not handled yet. Returns how many.

    They go in one batch, so the playlist's videos group together in the queue.
    """
    from app import downloads_notify
    from app.jobs import job_manager
    show = youtube.playlist_entries(row["playlist_id"])
    handled = _handled(row["id"])
    fresh = [e for e in show["entries"] if e["id"] not in handled]
    if not fresh:
        return 0

    def submit(video):
        def run(batch_id):
            job_id = job_manager.submit_youtube(video["id"], video["title"], batch_id=batch_id,
                                                batch_kind="youtube_playlist", batch_label=show["title"])
            _mark(row["id"], [video["id"]])
            return job_id
        return run

    batch_id = downloads_notify.stable_batch_id(f"youtube-{row['id']}")
    downloads_notify.run_batch("youtube_playlist", show["title"], None,
                               [submit(v) for v in fresh], batch_id=batch_id)
    return len(fresh)


def run_poll_cycle() -> dict:
    result = {}
    for row in list_follows():
        try:
            result[row["id"]] = poll_one(row)
        except Exception:
            # One playlist that cannot be read must not stop the others; it is retried next cycle.
            logger.warning("YouTube playlist %s could not be polled", row["id"], exc_info=True)
    return result


async def youtube_poll_loop():
    """Background task started from the app lifespan."""
    while True:
        await asyncio.sleep(POLL_SECONDS)
        try:
            await asyncio.to_thread(run_poll_cycle)
        except Exception:
            logger.exception("YouTube playlist poll cycle failed")
