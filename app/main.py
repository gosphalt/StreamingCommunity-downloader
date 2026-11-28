import asyncio
import hashlib
import logging
import shutil
import uuid
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.requests import Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import __version__, config, db, downloads_hooks, downloads_notify, library, writable
from app.auth import models as auth_models
from app.auth import router as auth_router
from app.auth import session as auth_session
from app.auth import setup_code
from app.auth import users_router
from app.auth.deps import AuthMiddleware
from app.core import domain_recovery, youtube
from app import job_store
from app.jobs import job_manager
from app.requests import router as requests_router, service as requests_service
from app.watches import poller as watch_poller, router as watches_router
from app import podcast_watch, youtube_follow
from app.schedule import ScheduleStore
from app.config import SCHEDULE_FILE
from app.mcp import server as mcp_http
from app.routers import (
    domain, search, home, tv, downloads, progress, files, images, anime, notification_channels,
    metadata as metadata_router, download_hooks, library as library_router, mcp as mcp_router,
    favorites, youtube as youtube_router, raiplay as raiplay_router,
    podcasts as podcasts_router,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).parent
STATIC_DIR = BASE_DIR / "static"


@lru_cache(maxsize=None)
def _asset_version(name: str) -> str:
    """Short content hash of a static file. Empty when the file is missing.

    Computed once per process: the files are baked into the image and cannot
    change while it runs.
    """
    try:
        return hashlib.sha256((STATIC_DIR / name).read_bytes()).hexdigest()[:10]
    except OSError:
        logger.warning("Static asset not found, serving it unversioned: %s", name)
        return ""


def asset(name: str) -> str:
    """URL for a static file, carrying a hash of its contents.

    Templates must go through this rather than hardcoding ``/static/...``. The
    URL is the only thing an intermediate cache is guaranteed to key on: with a
    fixed path, a reverse proxy is free to keep serving the previous ``app.js``
    against freshly deployed HTML for as long as its own heuristics say, which
    looks exactly like a deploy that did nothing.
    """
    version = _asset_version(name)
    return f"/static/{name}?v={version}" if version else f"/static/{name}"


class VersionedStaticFiles(StaticFiles):
    """Static files with an explicit caching policy.

    Starlette sends only ``ETag``/``Last-Modified`` and no ``Cache-Control``,
    which leaves the decision to each intermediary. Requests carrying a version
    query (everything ``asset()`` emits) may be kept indefinitely, since a
    changed file means a changed URL. Anything else must be revalidated — the
    ETag keeps that cheap — so an unversioned path can never pin a stale file.
    """

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        versioned = b"v=" in scope.get("query_string", b"")
        response.headers["Cache-Control"] = (
            "public, max-age=31536000, immutable" if versioned else "no-cache"
        )
        return response


def _library_dirs() -> list[Path]:
    """Every folder a download can land in: each configured library, plus
    VIDEOS_DIR while some kind has none (it is the fallback, see jobs.py)."""
    libraries = config.read_data().get("libraries", [])
    dirs = {Path(lib["path"]) for lib in libraries if lib.get("path")}
    if not {"film", "tv", "anime"} <= {lib.get("type") for lib in libraries}:
        dirs.add(config.VIDEOS_DIR)
    dirs.add(Path(youtube.download_dir()))
    return sorted(dirs)


def check_writable_paths() -> None:
    """Fail at boot, not three retries into the first download (#28)."""
    writable.check(
        tmp_dir=config.TMP_DIR,
        config_files=[db.current_path(), config.DATA_FILE, config.SCHEDULE_FILE],
        library_dirs=_library_dirs(),
    )


def purge_orphan_temp_dirs(keep: frozenset = frozenset()) -> int:
    """Delete job folders a crash or power cut left in TMP_DIR.

    A job's record (app/job_store.py) is what lets a restart claim its folder:
    ``keep`` holds those ids, and anything else is left from a job that is gone.
    Their segments (gigabytes each) would otherwise stay forever. Only folders
    named like a job id (a uuid) are touched: TMP_DIR is configurable and may be shared.
    """
    removed = 0
    try:
        entries = list(config.TMP_DIR.iterdir())
    except OSError:
        return 0
    for entry in entries:
        try:
            uuid.UUID(entry.name)
        except ValueError:
            continue
        if entry.name in keep:
            continue
        try:
            is_job_dir = entry.is_dir() and not entry.is_symlink()
        except OSError:
            # A damaged entry (a stale handle on NTFS) must not stop the panel starting.
            logger.warning("Cannot inspect %s; leaving it in place", entry.name, exc_info=True)
            continue
        if is_job_dir:
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
    if removed:
        logger.info("Removed %d orphaned download folder(s) from %s", removed, config.TMP_DIR)
    return removed


@asynccontextmanager
async def lifespan(app: FastAPI):
    # First: a database the process cannot write fails migrations with SQLite's
    # "unable to open database file", which names neither the path nor the uid.
    check_writable_paths()
    db.run_migrations()
    # Folders of downloads about to be resumed are kept; the rest are orphans.
    purge_orphan_temp_dirs(frozenset(job_id for job_id, _ in job_store.load_all()))
    setup_code.issue()
    auth_session.purge_expired()
    requests_service.register_job_listener()
    # Second listener, registered after the request one so a request's own row is
    # updated first: this one only speaks up for jobs no request owns.
    downloads_notify.register_batch_listener()
    # Third and last: outbound side effects only, so it can neither delay a
    # request's own row nor swallow a notification if it fails.
    downloads_hooks.register_hook_listener()
    # Files where each finished download went, under its title's id. Order does
    # not matter: nothing else waits on it, and only the library check reads it.
    library.register_job_listener()
    # Before anything can approve or complete a request: any row still
    # "approved" or "downloading" from a previous run has no in-memory worker
    # left, and never will — it needs recovering before the app is reachable.
    resumable = frozenset(job_id for job_id, _ in job_store.load_all())
    requests_service.reconcile_orphaned_requests(keep_job_ids=resumable)
    store = ScheduleStore(SCHEDULE_FILE)
    job_manager.set_schedule_store(store)
    job_manager.load_scheduled_from_store()
    job_manager.set_loop(asyncio.get_event_loop())
    # Last of the download wiring: the requests above must already know these
    # downloads are coming back, and the job listeners must be registered.
    job_manager.resume_interrupted()
    # Started last: a new episode found by the poller becomes an approval, which
    # submits a job, so the job manager has to be fully wired first.
    poller_task = asyncio.create_task(watch_poller.watch_poller_loop())
    # Independent of the poller: this one watches the source itself rather than
    # anything in it, and both sleep before their first pass so the lifespan
    # never does network I/O.
    domain_task = asyncio.create_task(domain_recovery.domain_watch_loop())
    podcast_task = asyncio.create_task(podcast_watch.podcast_poll_loop())
    youtube_task = asyncio.create_task(youtube_follow.youtube_poll_loop())
    try:
        # Always running, whatever the switch says: the endpoint reads the
        # switch per request, so turning MCP on or off needs no restart.
        async with mcp_http.running():
            yield
    finally:
        poller_task.cancel()
        domain_task.cancel()
        podcast_task.cancel()
        youtube_task.cancel()


app = FastAPI(title="StreamingCommunity Web Panel", version=__version__, lifespan=lifespan)


@app.exception_handler(writable.LibraryUnavailable)
async def _library_unavailable(_request, exc):
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=409, content={"detail": str(exc)})

# Authentication is enforced here, once, for every request. Endpoints are closed
# by default; app/auth/deps.py holds the explicit public allowlist.
app.add_middleware(AuthMiddleware)

app.mount("/static", VersionedStaticFiles(directory=str(STATIC_DIR)), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.globals["asset"] = asset

app.include_router(auth_router.router)
app.include_router(users_router.router)
app.include_router(requests_router.router)
app.include_router(requests_router.notifications_router)
app.include_router(domain.router)
app.include_router(metadata_router.router)
app.include_router(notification_channels.router)
app.include_router(download_hooks.router)
app.include_router(library_router.router)
app.include_router(mcp_router.router)
# Raw ASGI, outside FastAPI's routing: the MCP transport speaks JSON-RPC itself.
app.add_route(mcp_http.PATH, mcp_http.endpoint, include_in_schema=False)
app.include_router(watches_router.router)
app.include_router(favorites.router)
app.include_router(search.router)
app.include_router(home.router)
app.include_router(tv.router)
app.include_router(downloads.router)
app.include_router(progress.router)
app.include_router(files.router)
app.include_router(images.router)
app.include_router(anime.router)
app.include_router(youtube_router.router)
app.include_router(raiplay_router.router)
app.include_router(podcasts_router.router)


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse(request=request, name="index.html")


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    """Login and first-run setup. Public; redirects away once signed in."""
    if auth_models.runtime_open_mode() or (
        getattr(request.state, "user", None) is not None and auth_models.setup_done()
    ):
        return RedirectResponse("/", status_code=302)
    return templates.TemplateResponse(request=request, name="login.html")
