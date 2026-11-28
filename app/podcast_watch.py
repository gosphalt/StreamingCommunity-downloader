"""Following podcasts: each new episode of a followed show is downloaded on its own.

Following is a choice per show, made when it starts: "new" treats the episodes
already published as handled, so only later ones are downloaded; "all" downloads
the whole archive on the first poll. After that both poll the same way.
"""
import asyncio
import logging
import sqlite3

from app import podcast_store
from app.core import podcasts
from app.core.podcasts import PodcastError

logger = logging.getLogger(__name__)

POLL_SECONDS = 30 * 60
MODES = ("new", "all")


def podcast_library() -> str:
    """The configured Podcast library folder. Refused, not guessed, when there is none."""
    from app.config import read_data
    for lib in read_data().get("libraries", []):
        if lib.get("type") == "podcast" and lib.get("path"):
            return lib["path"]
    raise PodcastError("Nessuna libreria Podcast configurata nelle Impostazioni")


def follow(feed_url: str, mode: str) -> dict:
    """Start following a show. Raises PodcastError for a bad link or a repeated follow."""
    if mode not in MODES:
        raise PodcastError("Modalità non valida")
    show = podcasts.feed(feed_url)
    try:
        follow_id = podcast_store.add_follow(show["feed_url"], show["title"] or feed_url,
                                             show["author"], show["artwork"], mode)
    except sqlite3.IntegrityError:
        raise PodcastError("Questo podcast è già seguito")
    if mode == "new":
        podcast_store.mark_handled(follow_id, [e["guid"] for e in show["episodes"]])
    return podcast_store.get_follow(follow_id)


def poll_one(follow_row: dict) -> int:
    """Download the episodes of one follow that are not handled yet. Returns how many.

    They go in one batch, so the show's episodes group together in the queue.
    """
    from app import downloads_notify
    from app.jobs import job_manager
    library = podcast_library()
    show = podcasts.feed(follow_row["feed_url"])
    handled = podcast_store.handled(follow_row["id"])
    fresh = [e for e in show["episodes"] if e["guid"] not in handled]
    if not fresh:
        return 0

    def submit(episode):
        def run(batch_id):
            job_id = job_manager.submit_podcast_episode(
                episode["audio_url"], show["title"], episode["title"], library,
                batch_id=batch_id, batch_kind="podcast", batch_label=show["title"])
            podcast_store.mark_handled(follow_row["id"], [episode["guid"]])
            return job_id
        return run

    # Oldest first, so the library's order matches the order they were published in.
    batch_id = downloads_notify.stable_batch_id(f"podcast-{follow_row['id']}")
    downloads_notify.run_batch("podcast", show["title"], None,
                               [submit(e) for e in reversed(fresh)], batch_id=batch_id)
    return len(fresh)


def run_poll_cycle() -> dict:
    result = {}
    for row in podcast_store.list_follows():
        try:
            result[row["id"]] = poll_one(row)
        except Exception:
            # One show that cannot be read must not stop the others; its episodes wait for the next cycle.
            logger.warning("Podcast %s could not be polled", row["id"], exc_info=True)
    return result


async def podcast_poll_loop():
    """Background task started from the app lifespan."""
    while True:
        await asyncio.sleep(POLL_SECONDS)
        try:
            await asyncio.to_thread(run_poll_cycle)
        except Exception:
            logger.exception("Podcast poll cycle failed")
