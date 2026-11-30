import asyncio
import logging
import shutil
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from app.config import VIDEOS_DIR, TMP_DIR, get_settings
from app.progress import DownloadCancelledError, WebProgressBar
from app import job_store, writable


def _get_library_path(type_: str) -> str:
    """Return the configured library path for content type, or VIDEOS_DIR as fallback."""
    from app.config import read_data
    for lib in read_data().get("libraries", []):
        if lib.get("type") == type_:
            return lib["path"]
    return str(VIDEOS_DIR)

def _schedule_external_id(params: dict) -> Optional[str]:
    """The source id a scheduled entry's params carry, whatever its type."""
    value = params.get("id") or params.get("tv_id") or params.get("anime_id")
    return str(value) if value not in (None, "") else None


logger = logging.getLogger(__name__)

SCHEDULER_INTERVAL = 30  # seconds

# A failed download is run again this many times, this long after each failure,
# before it is shown as failed. The source refuses a request now and then and
# serves the same one a minute later; a configuration mistake just fails fast
# three more times, which costs nothing.
AUTO_RETRIES = 3
AUTO_RETRY_DELAY = 60  # seconds


# eq=False: identity comparison. The generated __eq__ compares every field, which
# made move()'s list membership tests O(n²) in dataclass comparisons (1.6 s at 500 jobs).
@dataclass(eq=False)
class DownloadJob:
    job_id: str
    title: str
    type: str  # "film" | "episode" | "anime"
    status: str  # "scheduled" | "queued" | "running" | "done" | "error" | "cancelled"
    created_at: datetime
    scheduled_at: Optional[datetime] = None
    schedule_id: Optional[str] = None
    error: Optional[str] = None
    output_path: Optional[str] = None
    progress: dict = field(default_factory=lambda: {
        "current": 0, "total": 0, "pct": 0, "speed": 0, "eta": None,
        "bytes_done": 0, "bytes_total": None, "bytes_total_estimated": True,
    })
    phases: list = field(default_factory=list)
    progress_queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    # Set while the job is paused: a waiting one is passed over for a slot, a
    # running one stops fetching at the next segment (WebProgressBar.update).
    pause_event: threading.Event = field(default_factory=threading.Event)
    # Higher goes first when a slot frees up, whatever batch the job is in.
    priority: int = 0
    # The open segment bar, if any: pausing is only possible while one is open,
    # because FFmpeg (join, merge) cannot be suspended.
    bar: Optional[object] = field(default=None, repr=False)
    # True while a paused download has handed its slot back.
    slot_yielded: bool = False
    gate: threading.Lock = field(default_factory=threading.Lock, repr=False)
    # Monotonic clock at the first slot grant, and the total seconds once the job
    # is terminal. Queue wait is excluded: this is time the download took to run.
    run_started: Optional[float] = field(default=None, repr=False)
    run_seconds: Optional[float] = None

    # Set when this job is one episode of a season or series asked for in one go,
    # so the notification can be a single summary instead of one per episode.
    batch_id: Optional[str] = None
    batch_kind: Optional[str] = None    # "season" | "series" | "anime_all"
    batch_label: Optional[str] = None   # computed once at submit, e.g. "Serie — Stagione 2"

    # Who asked for it. None in open mode, where there is no account to notify.
    user_id: Optional[int] = None

    # Kept as separate fields rather than parsed back out of `title`, which is
    # already a composed string ("Nome Serie S02E05") and would misparse the
    # first time a title itself contains something like S01.
    media_label: Optional[str] = None
    year: Optional[str] = None
    season: Optional[int] = None
    episode_number: Optional[str] = None
    # The title's id at its source (film id, series id, AnimeUnity id). What
    # the library registry files the finished download under, so the title can
    # be found again whatever its folder ends up being called.
    external_id: Optional[str] = None

    # What was handed to the executor, minus the arguments bound to this job
    # object (_JOB_BOUND_KWARGS). Kept so a failed job can be run again without
    # the client re-sending anything — the domain and the requester's identity
    # must not come from a request body.
    call: Optional[tuple] = field(default=None, repr=False)

    # Automatic retries used so far, and when the next one starts (None when
    # none is pending). The job keeps its id and stays non-terminal throughout:
    # listeners hear about it once, when it is finally done or failed.
    retries: int = 0
    retry_at: Optional[datetime] = None
    # Its ticket while it waits for a download slot (None otherwise): the
    # waiting jobs start in ticket order, so the frontend can number the line.
    queue_seq: Optional[int] = None
    # Set by DownloadSlots when a slot is granted: the job starts its thread (on_grant)
    # only then, so a job waiting in the line holds no thread.
    granted: bool = False
    slot_counted: bool = False
    on_grant: Optional[Callable[[], None]] = field(default=None, repr=False, compare=False)
    # The folder under TMP_DIR holding this job's segments, when it is not the
    # job's own id: a manual retry reuses the failed job's folder, so the
    # segments already fetched are not fetched again.
    tmp_id: Optional[str] = None


# Rebuilt for every attempt: each belongs to one job id.
_JOB_BOUND_KWARGS = ("temp_dir", "progress_factory", "cancel_event")

# What a persisted record may set on a DownloadJob: the notification fields and
# nothing else, so a record cannot change a job's status or identity.
_RESUME_FIELDS = (
    "title", "type", "phases", "user_id", "media_label", "year", "season",
    "episode_number", "external_id", "batch_id", "batch_kind", "batch_label", "tmp_id",
    "priority",
)


def _tmp_dir(job: "DownloadJob") -> str:
    return str(TMP_DIR / (job.tmp_id or job.job_id))


def _fn_path(fn) -> str:
    return f"{fn.__module__}:{fn.__qualname__}"


def _resolve_fn(path: str):
    """The inverse of _fn_path, limited to app.core: a record is ours to write, but
    an import from a stored string should still reach only the download code."""
    import importlib
    module, _, name = path.partition(":")
    if not module.startswith("app.core.") or not name:
        raise ValueError(f"not a download function: {path!r}")
    return getattr(importlib.import_module(module), name)


def _worth_retrying(exc: Exception) -> bool:
    """Everything but what no retry can fix.

    A missing audio track waits for a person to choose, and on the request path
    parks the request. A permission error is a deployment problem (#28): the
    same uid meets the same mode bits a minute later. Only on POSIX, though —
    on Windows a sharing violation (a file held open by Jellyfin or an
    antivirus) is also a PermissionError, carries a ``winerror``, and does go
    away. Never all of OSError: ``requests.ConnectionError`` is one too.
    """
    from app.core._shared import MissingAudioTrackError
    from app.core.animeunity import NoPlayableVideoError
    if isinstance(exc, (MissingAudioTrackError, NoPlayableVideoError)):
        return False
    if isinstance(exc, PermissionError) and getattr(exc, "winerror", None) is None:
        return False
    return True


class DownloadSlots:
    """At most ``limit`` downloads at once, granted strictly in arrival order.

    Replaces a ``threading.BoundedSemaphore``, which promises nothing about
    which waiter goes next — so the "In attesa" list could not honestly say
    what starts next (#26). It also fixes what changing the limit did: the
    semaphore was *replaced*, leaving every job already waiting on the old one
    under the old limit while new jobs used the new, so going from 3 to 5 could
    run 8 at once. Here the limit changes in place, for everyone.

    A waiter leaves the line as soon as its job is cancelled instead of
    holding its place until a slot frees up.

    Arrival order is the tie-break: a higher ``priority`` goes first, and a
    paused job is passed over until it is resumed.
    """

    def __init__(self, limit: int):
        self._cond = threading.Lock()   # guards everything below
        # One condition per waiting job, all on that lock: a change wakes the
        # job it concerns instead of the whole line.
        self._waiters: dict = {}
        self._limit = limit
        self._busy = 0
        self._line: deque = deque()
        self._tickets = 0
        # Who is next, kept until something changes. Waking every waiter to
        # re-scan the whole line made a hand-off with 600 jobs waiting cost
        # ~850 ms of CPU, and the GIL starved the web side meanwhile.
        self._head: Optional["DownloadJob"] = None
        self._head_stale = True

    @staticmethod
    def _order_key(j: "DownloadJob"):
        # Higher priority first, then the lower ticket. Tickets are reassigned by move(),
        # so the deque's own order is no longer the queue order.
        return (j.priority, -j.queue_seq)

    def _next(self) -> Optional["DownloadJob"]:
        """The job that gets the next free slot. Caller holds the lock.

        Any waiting job can be granted, with or without a thread: a job without
        one is started when it is granted, so priority and moves apply to the
        whole line, not only to the jobs that happened to get a thread first."""
        if self._head_stale:
            ready = [j for j in self._line if not j.pause_event.is_set() or j.cancel_event.is_set()]
            self._head = max(ready, key=self._order_key, default=None)
            self._head_stale = False
        return self._head

    def _changed(self) -> None:
        """The line, a flag or the limit changed: grant what can be granted now.
        Caller holds the lock. A cancelled job leaves the line at once and takes
        no slot; the free slots go to the head in order. Pause, cancel and
        priority are set outside the lock, which is why their setters call wake()."""
        self._head_stale = True
        for j in [j for j in self._line if j.cancel_event.is_set()]:
            self._grant(j, counted=False)
        while self._busy < self._limit:
            head = self._next()
            if head is None:
                break
            self._grant(head, counted=True)

    def _grant(self, job: "DownloadJob", counted: bool) -> None:
        """Hand a waiting job its slot. Caller holds the lock. A job with a thread
        waiting is woken; one without starts its thread now, not before."""
        self._line.remove(job)
        job.queue_seq = None
        job.granted = True
        job.slot_counted = counted
        if counted:
            self._busy += 1
        self._head_stale = True
        waiter = self._waiters.get(id(job))
        if waiter is not None:
            waiter.notify()
        elif job.on_grant is not None:
            job.on_grant()

    def _take(self, job: "DownloadJob") -> bool:
        """Consume a grant. Caller holds the lock. A job cancelled after its grant
        gives the slot back and does not run."""
        job.granted = False
        if job.cancel_event.is_set():
            if job.slot_counted:
                self._busy -= 1
            job.slot_counted = False
            self._changed()
            return False
        return True

    def move(self, job: "DownloadJob", where: str) -> list:
        """Move a waiting job to the top, one place up or down, or the bottom.

        The job takes the priority of the neighbour it lands beside, so the line
        stays ordered by priority: moving past a "Bassa" job makes it "Bassa" too.
        Tickets are reused in their existing order, so no two jobs share one.
        Returns the jobs whose ticket or priority changed.
        """
        with self._cond:
            line = sorted(self._line, key=self._order_key, reverse=True)
            if job not in line:
                return []
            i = line.index(job)
            rest = line[:i] + line[i + 1:]
            p = {"top": 0, "up": max(i - 1, 0), "down": min(i + 1, len(rest)), "bottom": len(rest)}[where]
            if p == i:
                return []
            prev = rest[p - 1] if p > 0 else None
            nxt = rest[p] if p < len(rest) else None
            old_priority = job.priority
            job.priority = (prev or nxt).priority
            new_order = rest[:p] + [job] + rest[p:]
            changed = [job] if job.priority != old_priority else []
            listed = {id(j) for j in changed}  # a list lookup per job made "top" quadratic
            for seq, j in zip(sorted(x.queue_seq for x in line), new_order):
                if j.queue_seq != seq:
                    j.queue_seq = seq
                    if id(j) not in listed:
                        listed.add(id(j))
                        changed.append(j)
            self._changed()
            return changed

    def move_group(self, group: list, where: str) -> list:
        """Move a block of waiting jobs up or down one place, or to the top or bottom.

        Up or down, the neighbour directly above (or below) the block jumps to the
        other side of it. To the top or bottom, the block lands beside the line's
        first or last job. Either way the block keeps its order and takes the
        priority of the neighbour it lands beside, as a single move does.
        Returns the jobs whose ticket or priority changed.
        """
        with self._cond:
            line = sorted(self._line, key=self._order_key, reverse=True)
            ids = {id(j) for j in group}
            idx = [i for i, j in enumerate(line) if id(j) in ids]
            if not idx:
                return []
            if where == "top":
                nb = line[0]
                new_order = [j for j in line if id(j) in ids] + [j for j in line if id(j) not in ids]
            elif where == "bottom":
                nb = line[-1]
                new_order = [j for j in line if id(j) not in ids] + [j for j in line if id(j) in ids]
            elif where == "up":
                if idx[0] == 0:
                    return []
                nb = line[idx[0] - 1]
                rest = [j for j in line if j is not nb]
                last = max(i for i, j in enumerate(rest) if id(j) in ids)
                new_order = rest[:last + 1] + [nb] + rest[last + 1:]
            else:
                if idx[-1] == len(line) - 1:
                    return []
                nb = line[idx[-1] + 1]
                rest = [j for j in line if j is not nb]
                first = min(i for i, j in enumerate(rest) if id(j) in ids)
                new_order = rest[:first] + [nb] + rest[first:]
            if all(a is b for a, b in zip(new_order, line)):
                return []
            # the block lands beside nb, so it takes nb's priority
            changed = []
            for j in line:
                if id(j) in ids and j.priority != nb.priority:
                    j.priority = nb.priority
                    changed.append(j)
            listed = {id(j) for j in changed}
            for seq, j in zip(sorted(x.queue_seq for x in line), new_order):
                if j.queue_seq != seq:
                    j.queue_seq = seq
                    if id(j) not in listed:
                        listed.add(id(j))
                        changed.append(j)
            self._changed()
            return changed

    def top_priority(self) -> int:
        """A priority above every job waiting now, so a job given it is next in line."""
        with self._cond:
            return max((j.priority for j in self._line), default=0) + 1

    def enqueue(self, job: "DownloadJob", on_queued=None, on_grant=None) -> None:
        """Give a job its place in the line. Done at submit, not when its thread
        starts. ``on_grant`` starts the job's thread once it is granted a slot, so
        a job waiting for one holds no thread at all."""
        with self._cond:
            self._tickets += 1
            job.queue_seq = self._tickets
            job.on_grant = on_grant
            self._line.append(job)
            self._head_stale = True
        if on_queued is not None:
            on_queued(job)
        with self._cond:
            self._changed()

    def acquire(self, job: "DownloadJob", on_queued=None) -> bool:
        """Take the slot granted to this job, waiting for one if needed. False when
        the job was cancelled. A job already in the line keeps its ticket; one back
        from a pause or a retry joins again."""
        with self._cond:
            pending = job.granted or job in self._line
        if not pending:
            self.enqueue(job, on_queued)
        with self._cond:
            if job.granted:
                return self._take(job)
            waiter = self._waiters[id(job)] = threading.Condition(self._cond)
            self._head_stale = True
            try:
                while not job.granted:
                    waiter.wait()
                return self._take(job)
            finally:
                del self._waiters[id(job)]

    def release(self) -> None:
        with self._cond:
            self._busy -= 1
            self._changed()

    def resize(self, limit: int) -> None:
        with self._cond:
            self._limit = limit
            self._changed()

    def wake(self) -> None:
        """Let waiters re-check: a cancelled one leaves the line, and a pause or
        priority change reorders who is next."""
        with self._cond:
            self._changed()


def _elapsed(job: "DownloadJob") -> Optional[float]:
    """Seconds of run time so far, or None before the first slot (queue wait excluded)."""
    return round(time.monotonic() - job.run_started, 1) if job.run_started is not None else None


class JobManager:
    def __init__(self):
        self._jobs: dict[str, DownloadJob] = {}
        self._lock = threading.Lock()
        # One thread per job waiting for a slot, so a job can only be reordered by
        # priority once it has one: this must cover a full batch (MAX_BATCH_JOBS).
        # shortcut: several big batches at once exceed it, then a dispatcher.
        self._executor = ThreadPoolExecutor(max_workers=600)
        self._slots = DownloadSlots(get_settings().get("max_concurrent_downloads", 3))
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._subscribers: list[asyncio.Queue] = []
        self._schedule_store = None  # set via set_schedule_store()
        self._listeners: list = []

    @staticmethod
    def _compute_phases(audio_languages: list) -> list:
        """Return the ordered list of phase names that will be emitted for this job."""
        steps = ["video", "joining"] + [f"audio_{l}" for l in (audio_languages or ["ita"])] + ["merging", "done"]
        return steps

    def update_max_concurrent(self, n: int):
        # In place: running downloads keep their slot, waiting ones get the new
        # limit too (see DownloadSlots).
        self._slots.resize(n)

    def set_loop(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop
        loop.create_task(self._scheduler_loop())

    def set_schedule_store(self, store):
        from app.schedule import ScheduleStore
        self._schedule_store: Optional[ScheduleStore] = store

    def get(self, job_id: str) -> Optional[DownloadJob]:
        with self._lock:
            return self._jobs.get(job_id)

    def list_jobs(self) -> list[dict]:
        with self._lock:
            return [self._job_to_dict(j) for j in self._jobs.values()]

    def _job_to_dict(self, job: DownloadJob) -> dict:
        return {
            "job_id": job.job_id,
            "title": job.title,
            "type": job.type,
            "status": job.status,
            "created_at": job.created_at.isoformat(),
            # Finished: the final time. Running: the time so far, so a reload shows it too.
            "run_seconds": job.run_seconds if job.run_seconds is not None else _elapsed(job),
            "scheduled_at": job.scheduled_at.isoformat() if job.scheduled_at else None,
            "schedule_id": job.schedule_id,
            "error": job.error,
            "output_path": job.output_path,
            "progress": job.progress,
            "phases": job.phases,
            # user_id is deliberately absent: the jobs list is readable by anyone
            # who can download, and the field has no use in the interface.
            "batch_id": job.batch_id,
            "batch_kind": job.batch_kind,
            # Composed once at submit and carried, rather than left to the
            # client: ``title`` is already a composed string ("Nome Serie
            # S02E05"), and reparsing a group heading back out of it misreads
            # the first title that contains something like S01 itself.
            "batch_label": job.batch_label,
            "media_label": job.media_label,
            "season": job.season,
            "episode_number": job.episode_number,
            "year": job.year,
            "retries": job.retries,
            "queue_seq": job.queue_seq,
            "priority": job.priority,
            "paused": job.pause_event.is_set(),
            "max_retries": AUTO_RETRIES,
            "retry_at": job.retry_at.isoformat() if job.retry_at else None,
        }

    # ── Global pub/sub ─────────────────────────────────────────────────────────

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=4096)
        self._subscribers.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue):
        try:
            self._subscribers.remove(q)
        except ValueError:
            pass

    def _broadcast(self, event: dict):
        """Thread-safe push to all global SSE subscribers."""
        if self._loop:
            asyncio.run_coroutine_threadsafe(self._fanout(event), self._loop)

    def broadcast(self, event: dict):
        """Public entry point for other modules pushing to the SSE stream."""
        self._broadcast(event)

    # ── Terminal-state listeners ───────────────────────────────────────────────

    def add_listener(self, callback):
        """Register a callback invoked when a job reaches a terminal state.

        Used by the request system to move a request to completed or failed
        without the job manager knowing that requests exist.
        """
        self._listeners.append(callback)

    def _notify_listeners(self, job: "DownloadJob"):
        for callback in list(self._listeners):
            try:
                callback(job)
            except Exception:
                logger.exception("Job listener failed for job %s", job.job_id)

    def _emit(self, job: "DownloadJob", event: dict):
        """Push a terminal/progress event to the job's own queue and to everyone.

        The loop is only set once the app has started; a job finishing before
        that (or in a test) must not leave an un-awaited coroutine behind.
        """
        if self._loop is not None:
            asyncio.run_coroutine_threadsafe(job.progress_queue.put(event), self._loop)
        else:
            logger.debug("No event loop bound; dropping %s for job %s",
                         event.get("type"), job.job_id)
        self._broadcast({**event, "job_id": job.job_id})

    async def _fanout(self, event: dict):
        """Push an event to every subscriber, dropping the oldest under pressure.

        A backgrounded tab, a slow proxy, or a season starting twenty downloads
        at once can all fill a queue. Dropping the *subscriber* there — which is
        what used to happen — left the browser holding an open connection nobody
        would ever write to again: the page looked live and silently stopped
        updating until it was reloaded. Discarding the oldest event instead
        costs a stale frame of progress and lets the next one repair the view.
        Progress is shed first, once half the queue is full: each frame is
        superseded by the next, while job_queued (which carries the queue
        position) is sent once and never repeated, so losing it leaves a card
        with no place in the line and no arrows.
        """
        for q in list(self._subscribers):
            if event.get("type") == "progress" and q.qsize() >= q.maxsize // 2:
                continue
            while True:
                try:
                    q.put_nowait(event)
                    break
                except asyncio.QueueFull:
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        # Drained from under us by its own reader; try again.
                        continue

    # ── Progress factory ───────────────────────────────────────────────────────

    def _make_progress_factory(self, job: DownloadJob):
        loop = self._loop
        manager = self
        # A bar covers one phase; a job spans several. Kept here because this
        # closure is the only thing that is per-job and sees every bar.
        bars: list = []

        def on_event(ev: dict):
            if ev.get("type") == "progress":
                job.progress = {
                    "current": ev["current"],
                    "total": ev["total"],
                    "pct": ev["pct"],
                    "speed": ev.get("speed", 0),
                    "bytes_speed": ev.get("bytes_speed", 0),
                    "eta": ev.get("eta"),
                    "bytes_done": ev.get("bytes_done", 0),
                    "bytes_total": ev.get("bytes_total"),
                    "bytes_total_estimated": ev.get("bytes_total_estimated", True),
                }
            manager._broadcast({**ev, "job_id": job.job_id, "run_seconds": _elapsed(job)})

        def factory(**kwargs):
            total = kwargs.get("total", 0)
            phase = kwargs.get("phase")
            bar = WebProgressBar(total, job.progress_queue, loop, phase=phase, on_event=on_event)
            # Carry what the earlier phases already downloaded, so the readout
            # climbs across the whole job instead of restarting at each one.
            bar.pause_event = job.pause_event
            bar.on_pause = lambda: manager._hold(job)
            bar.yielded = lambda: job.slot_yielded
            job.bar = bar
            bar.prior_bytes = bars[-1].bytes_done if bars else 0
            bars.append(bar)
            return bar

        return factory

    # ── Scheduler loop ─────────────────────────────────────────────────────────

    async def _scheduler_loop(self):
        while True:
            await asyncio.sleep(SCHEDULER_INTERVAL)
            now = datetime.now(timezone.utc)
            with self._lock:
                jobs = list(self._jobs.values())
            for job in jobs:
                if job.status != "scheduled" or job.scheduled_at is None or job.schedule_id is None:
                    continue
                sa = job.scheduled_at
                if sa.tzinfo is None:
                    sa = sa.replace(tzinfo=timezone.utc)
                if sa > now:
                    continue
                if self._schedule_store is None:
                    continue
                entry = self._schedule_store.get_by_schedule_id(job.schedule_id)
                if entry is None:
                    continue
                logger.info("Scheduler firing job_id=%s schedule_id=%s", job.job_id, job.schedule_id)
                try:
                    self._fire_job(job, entry["type"], entry["params"])
                except Exception as e:
                    logger.error("Failed to fire scheduled job %s: %s", job.job_id, e)

    def _fire_job(self, job: DownloadJob, type_: str, params: dict):
        fn, args, kwargs = self._build_call(type_, params, job)
        with self._lock:
            job.status = "queued"
            if self._schedule_store is not None and job.schedule_id:
                self._schedule_store.mark_fired(job.schedule_id)
        self._broadcast({"type": "job_status", "job_id": job.job_id, "status": "queued"})
        self._remember_call(job, fn, args, kwargs)
        self._persist(job)
        self._slots.enqueue(job, on_queued=self._announce_queued,
                            on_grant=lambda: self._executor.submit(self._run_download, job, fn, *args, **kwargs))

    def _build_call(self, type_: str, params: dict, job: DownloadJob):
        pf = self._make_progress_factory(job)
        td = _tmp_dir(job)
        if type_ == "film":
            from app.core.film import download_film
            return download_film, (params["id"], params["title"], params["domain"]), dict(
                output_dir=_get_library_path("film"), temp_dir=td, progress_factory=pf,
                year=params.get("year"), cancel_event=job.cancel_event,
                audio_languages=params.get("audio_languages", ["ita"]),
                subtitle_languages=params.get("subtitle_languages", ["ita", "eng"]),
                tmdb_id=params.get("tmdb_id"),
            )
        if type_ == "episode":
            from app.core.tv import download_episode
            return download_episode, (
                params["tv_id"], params["eps"], params["ep_index"],
                params["domain"], params["token"], params["tv_name"], params["season"],
            ), dict(
                output_dir=_get_library_path("tv"), temp_dir=td, progress_factory=pf,
                cancel_event=job.cancel_event, year=params.get("year"),
                audio_languages=params.get("audio_languages", ["ita"]),
                subtitle_languages=params.get("subtitle_languages", ["ita", "eng"]),
                tmdb_id=params.get("tmdb_id"),
            )
        if type_ == "anime":
            from app.core.animeunity import download_anime_episode
            return download_anime_episode, (
                params["anime_id"], params["episode"],
                params["anime_name"], params.get("anime_type", "tv"),
            ), dict(
                output_dir=_get_library_path(params.get("library", "anime")), temp_dir=td, progress_factory=pf,
                cancel_event=job.cancel_event, year=params.get("year"),
                audio_languages=params.get("audio_languages", ["ita"]),
                subtitle_languages=params.get("subtitle_languages", ["ita", "eng"]),
            )
        raise ValueError(f"Unknown schedule type: {type_!r}")

    # ── Job lifecycle ──────────────────────────────────────────────────────────

    def fire_now(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if not job or job.status != "scheduled" or job.schedule_id is None:
            return False
        entry = self._schedule_store.get_by_schedule_id(job.schedule_id) if self._schedule_store else None
        if entry is None:
            return False
        self._fire_job(job, entry["type"], entry["params"])
        return True

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.status not in ("scheduled", "queued", "running"):
                return False
            # A scheduled job was never handed to the executor, so _run_download
            # will never run for it and nothing else would ever tell listeners it
            # is over. Queued and running ones go through _run_download, which
            # notifies on every path.
            was_scheduled = job.status == "scheduled"
            job.cancel_event.set()
            job.pause_event.clear()  # a paused download must wake up to see the cancel
            job.status = "cancelled"
        self._slots.wake()
        self._emit(job, {"type": "error", "message": "Annullato"})
        if was_scheduled:
            self._notify_listeners(job)
        return True

    def _hold(self, job: DownloadJob) -> None:
        """Called by a segment thread that found its job paused. The first one
        returns the slot, so the next waiting job can start; everyone waits for
        the resume, and the first back in takes a slot again before any fetches."""
        with job.gate:
            if job.pause_event.is_set() and not job.slot_yielded:
                job.slot_yielded = True
                job.status = "queued"
                self._slots.release()
                self._broadcast({"type": "job_status", "job_id": job.job_id, "status": "queued"})
        while job.pause_event.is_set():
            time.sleep(0.25)
        with job.gate:
            if job.slot_yielded:
                # False means cancelled while waiting: the main loop sees
                # cancel_event itself, and _attempt must not release a slot it
                # no longer holds, so slot_yielded stays set.
                if self._slots.acquire(job, on_queued=self._announce_queued):
                    job.slot_yielded = False
                    job.status = "running"
                    self._broadcast({"type": "job_status", "job_id": job.job_id, "status": "running"})

    def set_paused(self, job_id: str, paused: bool) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.status not in ("scheduled", "queued", "running"):
                return False
            # Running means FFmpeg may be at work, which cannot be paused.
            if paused and job.status == "running" and (job.bar is None or job.bar.closed):
                return False
            (job.pause_event.set if paused else job.pause_event.clear)()
        self._slots.wake()
        self._broadcast({"type": "job_flags", "job_id": job_id,
                         "paused": paused, "priority": job.priority})
        return True

    def set_priority(self, job_id: str, priority: int) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.status not in ("scheduled", "queued", "running"):
                return False
            job.priority = priority
        self._slots.wake()
        self._broadcast({"type": "job_flags", "job_id": job_id,
                         "paused": job.pause_event.is_set(), "priority": priority})
        return True

    def move_in_queue(self, job_id: str, where: str) -> bool:
        """Move a job waiting for a slot; see DownloadSlots.move."""
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.status != "queued":
                return False
        changed = self._slots.move(job, where)
        if not changed:
            return False
        self._slots.wake()
        for j in changed:
            self._broadcast({"type": "job_queued", "job_id": j.job_id, "queue_seq": j.queue_seq})
        self._broadcast({"type": "job_flags", "job_id": job_id,
                         "paused": job.pause_event.is_set(), "priority": job.priority})
        return True

    def move_group_in_queue(self, job_ids: list, where: str) -> bool:
        """Move the waiting jobs among job_ids as one block; see DownloadSlots.move_group."""
        with self._lock:
            group = [j for j in (self._jobs.get(i) for i in job_ids) if j and j.status == "queued"]
        changed = self._slots.move_group(group, where)
        if not changed:
            return False
        self._slots.wake()
        for j in changed:
            self._broadcast({"type": "job_queued", "job_id": j.job_id, "queue_seq": j.queue_seq})
            self._broadcast({"type": "job_flags", "job_id": j.job_id,
                             "paused": j.pause_event.is_set(), "priority": j.priority})
        return True

    def dismiss(self, job_id: str) -> bool:
        """Remove a finished/cancelled job and clean it from the schedule store."""
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.status not in ("done", "error", "cancelled"):
                return False
            del self._jobs[job_id]
        job_store.delete(job_id)
        if self._schedule_store is not None:
            self._schedule_store.remove_by_job_id(job_id)
        shutil.rmtree(_tmp_dir(job), ignore_errors=True)
        self._broadcast({"type": "job_dismissed", "job_id": job_id})
        return True

    @staticmethod
    def _on_current_domain(fn, args: tuple) -> tuple:
        """The call's arguments, moved onto the source domain configured now.

        A job remembers the domain it was started with, so when the source
        rotates a retry would knock on the dead one again. The domain comes
        from the configuration, never from the client. A series episode also
        carries an XSRF token that belongs to the domain that issued it, so it
        is fetched again. AnimeUnity reads its host per call and needs nothing.
        Raises (before anything is removed) if the new domain cannot be reached.
        """
        from app.config import configured_domain
        from app.core.film import download_film
        from app.core.tv import download_episode, get_token

        domain = configured_domain()
        if not domain:
            return args
        if fn is download_film and args[2] != domain:
            return (*args[:2], domain, *args[3:])
        if fn is download_episode and args[3] != domain:
            return (*args[:3], domain, get_token(args[0], domain), *args[5:])
        return args

    def retry(self, job_id: str) -> Optional[str]:
        """Run a failed job again as a new job; returns the new job id.

        If the source domain changed since the job was started, the new job runs
        against the current one.

        The failed entry goes away in the same step, so a second failure makes a
        fresh entry instead of a duplicate. The new job leaves the batch it came
        from: that batch counted this episode already, and closes (or has
        closed) on its own count — reporting into it again would close it early
        or land in a batch that no longer exists. A retry succeeding is
        therefore announced on its own.
        """
        old = self._jobs.get(job_id)
        if not old or old.status != "error" or old.call is None:
            return None
        fn, args, kwargs = old.call
        args = self._on_current_domain(fn, args)
        with self._lock:
            if self._jobs.get(job_id) is not old:
                return None
            del self._jobs[job_id]
        job_store.delete(job_id)
        if self._schedule_store is not None:
            self._schedule_store.remove_by_job_id(job_id)
        self._broadcast({"type": "job_dismissed", "job_id": job_id})

        job = self._make_job(
            old.title, old.type, phases=list(old.phases),
            user_id=old.user_id, media_label=old.media_label, year=old.year,
            season=old.season, episode_number=old.episode_number,
            external_id=old.external_id,
            # Same folder: the segments the failed run fetched are reused.
            tmp_id=old.tmp_id or old.job_id,
        )
        return self._submit_job(
            job, fn, *args, **kwargs,
            temp_dir=_tmp_dir(job),
            progress_factory=self._make_progress_factory(job),
            cancel_event=job.cancel_event,
        )

    @staticmethod
    def _remember_call(job: DownloadJob, fn, args, kwargs):
        job.call = (fn, args, {k: v for k, v in kwargs.items() if k not in _JOB_BOUND_KWARGS})

    def _run_download(self, job: DownloadJob, fn, *args, **kwargs):
        # Listeners fire outside the semaphore: a listener does DB writes and
        # blocking HTTP (external notification channels), and holding a download
        # slot for that would cost real throughput. The outer try/finally makes
        # every path notify exactly once — including the job cancelled before it
        # ever started, which used to return early and notify nobody, leaving
        # anything counting completions waiting forever. An automatic retry is
        # not a path out: it loops here, so a batch still counts the episode
        # once, with its final outcome.
        try:
            while self._attempt(job, fn, args, kwargs):
                # The wait holds no download slot, and a cancel ends it at once.
                if job.cancel_event.wait(AUTO_RETRY_DELAY):
                    job.retry_at = None
                    job.status = "cancelled"
                    self._emit(job, {"type": "error", "message": "Annullato"})
                    return
                job.retry_at = None
                if "progress_factory" in kwargs:
                    # The factory carries byte totals from phase to phase; the
                    # failed attempt's must not count toward the new one.
                    kwargs = {**kwargs, "progress_factory": self._make_progress_factory(job)}
        finally:
            self._finish(job)
            self._notify_listeners(job)

    def _finish(self, job: DownloadJob) -> None:
        """Forget the persisted record once the job is terminal, and free its segments
        unless it failed: a failed job keeps them so a retry can reuse them.
        Also keeps the boot-time purge from treating a record-less folder as orphaned."""
        if job.status not in ("done", "error", "cancelled"):
            return
        if job.run_started is not None:
            job.run_seconds = round(time.monotonic() - job.run_started, 1)
            logger.info("Job %s %s after %.1f s", job.job_id, job.status, job.run_seconds)
        try:
            if job.status == "error":
                # Kept, so a restart still lists the failure and a person can run it again.
                self._persist(job)
            else:
                job_store.delete(job.job_id)
        except Exception:
            logger.exception("Could not update the persisted record of job %s", job.job_id)
        if job.status != "error":
            shutil.rmtree(_tmp_dir(job), ignore_errors=True)
            # Only a failed job can be retried, so the call (its arguments: a whole
            # season's episode list, for a batch) is kept just for those.
            job.call = None

    def _rebased(self, job: DownloadJob, fn, args):
        """The arguments aimed at the source domain configured now.

        Runs inside the download slot, before the attempt: a job restored after a
        restart still carries the domain it was started with, and rotated sources
        are reached one download at a time, not by every waiting job at once. If
        the new domain cannot be reached yet, the old arguments are used and the
        attempt fails and is retried as before.
        """
        try:
            moved = self._on_current_domain(fn, args)
        except Exception:
            logger.warning("Job %s: cannot move to the current domain yet", job.job_id, exc_info=True)
            return args
        if moved is not args:
            # Segments fetched from the old domain are not trusted: start over.
            shutil.rmtree(_tmp_dir(job), ignore_errors=True)
        return moved

    def _attempt(self, job: DownloadJob, fn, args, kwargs) -> bool:
        """Run the download once. True when it failed and should run again."""
        if not self._slots.acquire(job, on_queued=self._announce_queued):
            job.status = "cancelled"
            self._emit(job, {"type": "error", "message": "Annullato"})
            return False
        try:
            job.status = "running"
            if job.run_started is None:
                job.run_started = time.monotonic()
            self._broadcast({"type": "job_status", "job_id": job.job_id, "status": "running"})

            try:
                result = fn(*self._rebased(job, fn, args), **kwargs)
                job.status = "done"
                job.output_path = result
                # run_seconds is set by _finish(), which runs after this event, so compute it here too.
                self._emit(job, {"type": "done", "output_path": result, "run_seconds": _elapsed(job)})
            except DownloadCancelledError:
                job.status = "cancelled"
                self._emit(job, {"type": "error", "message": "Annullato"})
            except Exception as e:
                if job.retries < AUTO_RETRIES and _worth_retrying(e):
                    job.retries += 1
                    logger.warning("Job %s failed (%s); retry %d/%d in %ds",
                                   job.job_id, e, job.retries, AUTO_RETRIES, AUTO_RETRY_DELAY)
                    job.status = "queued"
                    job.error = str(e)
                    job.retry_at = datetime.now(timezone.utc) + timedelta(seconds=AUTO_RETRY_DELAY)
                    job.progress = {**job.progress, "current": 0, "pct": 0, "speed": 0,
                                    "eta": None, "bytes_done": 0}
                    self._broadcast({"type": "job_retrying", "job": self._job_to_dict(job)})
                    return True
                logger.exception(f"Job {job.job_id} failed: {e}")
                # The message first: a reader that sees "error" must find it set.
                job.error = str(e)
                job.status = "error"
                self._emit(job, {"type": "error", "message": str(e)})
        finally:
            if not job.slot_yielded:
                self._slots.release()
            job.slot_yielded = False
        return False

    def _announce_queued(self, job: DownloadJob) -> None:
        """A job joined the line for a slot — first time, or back from a retry
        wait. Its ticket is what orders the "In attesa" list."""
        self._broadcast({"type": "job_queued", "job_id": job.job_id, "queue_seq": job.queue_seq})

    def _persist(self, job: DownloadJob) -> None:
        """Write what a restart needs to run this job again (see app/job_store.py).

        A job whose arguments do not survive JSON is still run; it just cannot be
        resumed. Failing here must not fail the download itself.
        """
        if job.call is None:  # finished: _finish dropped the call, and there is nothing left to resume
            return
        fn, args, kwargs = job.call
        record = {
            "fn": _fn_path(fn),
            "args": list(args),
            "kwargs": kwargs,
            "status": job.status,
            "error": job.error,
            "job": {f: getattr(job, f) for f in _RESUME_FIELDS},
        }
        try:
            job_store.save(job.job_id, record)
        except (TypeError, ValueError):
            logger.warning("Job %s cannot be resumed after a restart: its arguments are not JSON", job.job_id)
        except Exception:
            logger.exception("Could not persist job %s", job.job_id)

    def resume_interrupted(self) -> int:
        """Run again every job a previous process left unfinished. Returns how many.

        Segments already on disk are skipped by the downloader itself, so this
        picks up where the job stopped. A job whose record can no longer be
        rebuilt is dropped, and its folder goes with it at the next purge.
        """
        resumed = 0
        for job_id, record in job_store.load_all():
            if record.get("status") == "error":
                self._restore_failed(job_id, record)
                continue
            try:
                fn = _resolve_fn(record["fn"])
                meta = {k: v for k, v in record["job"].items() if k in _RESUME_FIELDS}
                if "phases" in meta:
                    meta["phases"] = list(meta["phases"])
                job = DownloadJob(job_id=job_id, status="queued",
                                  created_at=datetime.now(timezone.utc), **meta)
            except Exception:
                logger.exception("Job %s could not be resumed; dropping it", job_id)
                job_store.delete(job_id)
                continue
            # The stored arguments, not _on_current_domain(): that may fetch a token,
            # and the lifespan does no network I/O. If the domain has rotated, the job
            # fails and a retry moves it, the same as any other failure.
            args = tuple(record["args"])
            kwargs = {**record["kwargs"],
                      "temp_dir": _tmp_dir(job),
                      "progress_factory": self._make_progress_factory(job),
                      "cancel_event": job.cancel_event}
            logger.info("Resuming download job %s after a restart", job_id)
            try:
                self._submit_job(job, fn, *args, **kwargs)
            except writable.LibraryUnavailable as e:
                # Its record stays: the job resumes at a later start, once the drive is back.
                logger.warning("Job %s waits for its library: %s", job_id, e)
                continue
            resumed += 1
        return resumed

    def _restore_failed(self, job_id: str, record: dict) -> None:
        """A failed job a restart found: listed again, and run only when someone retries it."""
        try:
            fn = _resolve_fn(record["fn"])
            meta = {k: v for k, v in record["job"].items() if k in _RESUME_FIELDS}
            if "phases" in meta:
                meta["phases"] = list(meta["phases"])
            job = DownloadJob(job_id=job_id, status="error", error=record.get("error"),
                              created_at=datetime.now(timezone.utc), **meta)
        except Exception:
            logger.exception("Failed job %s could not be listed again; dropping it", job_id)
            job_store.delete(job_id)
            return
        self._remember_call(job, fn, tuple(record["args"]), record["kwargs"])
        with self._lock:
            self._jobs[job_id] = job

    def _submit_job(self, job: DownloadJob, fn, *args, **kwargs) -> str:
        # Refused before the job exists: it would otherwise queue, download, and
        # only then write into the empty folder left by the missing drive.
        if kwargs.get("output_dir"):
            missing = writable.unmounted_library(kwargs["output_dir"])
            if missing:
                raise writable.LibraryUnavailable(
                    f"La libreria è su {missing}, che non è montato: il download non parte.")
        with self._lock:
            self._jobs[job.job_id] = job
        self._remember_call(job, fn, args, kwargs)
        self._persist(job)
        self._broadcast({"type": "job_created", "job": self._job_to_dict(job)})
        self._slots.enqueue(job, on_queued=self._announce_queued,
                            on_grant=lambda: self._executor.submit(self._run_download, job, fn, *args, **kwargs))
        return job.job_id

    def _make_job(self, title: str, type_: str, scheduled_at: Optional[datetime] = None,
                  schedule_id: Optional[str] = None, phases: list = None,
                  **meta) -> DownloadJob:
        """Build a job. ``meta`` carries the notification fields declared on
        DownloadJob (batch_id, user_id, season, …); unknown keys raise, which is
        the point — a typo must not silently vanish."""
        now = datetime.now(timezone.utc)
        sa = scheduled_at.replace(tzinfo=timezone.utc) if scheduled_at and scheduled_at.tzinfo is None else scheduled_at
        status = "scheduled" if sa and sa > now else "queued"
        return DownloadJob(
            job_id=str(uuid.uuid4()),
            title=title,
            type=type_,
            status=status,
            # Same instant `status` was decided against, and timezone-aware like
            # scheduled_at so the two stay comparable.
            created_at=now,
            scheduled_at=scheduled_at,
            schedule_id=schedule_id,
            phases=phases or [],
            **meta,
        )

    # ── Submit (immediate) ─────────────────────────────────────────────────────

    def submit_film(self, id_film: int, title: str, domain: str, year: str = None,
                    schedule_id: str = None,
                    audio_languages: list[str] = None,
                    subtitle_languages: list[str] = None,
                    strict_audio: bool = False,
                    user_id: int = None,
                    tmdb_id: int = None) -> str:
        from app.core.film import download_film

        job = self._make_job(title, "film", schedule_id=schedule_id,
                             phases=self._compute_phases(audio_languages or ["ita"]),
                             user_id=user_id, media_label=title, year=year,
                             external_id=str(id_film))
        return self._submit_job(
            job, download_film,
            id_film, title, domain,
            output_dir=_get_library_path("film"),
            temp_dir=_tmp_dir(job),
            progress_factory=self._make_progress_factory(job),
            year=year,
            cancel_event=job.cancel_event,
            audio_languages=audio_languages or ["ita"],
            subtitle_languages=subtitle_languages or ["ita", "eng"],
            strict_audio=strict_audio,
            tmdb_id=tmdb_id,
        )

    def submit_youtube(self, video_id: str, title: str, user_id: int = None,
                       batch_id: str = None, batch_kind: str = None, batch_label: str = None) -> str:
        from app.core.youtube import download_dir, download_youtube

        # Alone it is not schedulable; a playlist follow sends it in a batch so the list groups.
        job = self._make_job(title, "youtube", phases=["video", "done"],
                             user_id=user_id, batch_id=batch_id, batch_kind=batch_kind,
                             batch_label=batch_label, media_label=title, external_id=video_id)
        return self._submit_job(
            job, download_youtube,
            video_id, title,
            output_dir=download_dir(),
            temp_dir=_tmp_dir(job),
            progress_factory=self._make_progress_factory(job),
            cancel_event=job.cancel_event,
        )

    def submit_raiplay(self, video_path: str, title: str, kind: str, year: str = None,
                       series: str = None, season: str = None, episode: str = None,
                       user_id: int = None) -> str:
        from app.core.raiplay import download_raiplay

        # Like YouTube: not schedulable and not a batch, so _build_call has no branch.
        job = self._make_job(title, "raiplay", phases=["video", "done"],
                             user_id=user_id, media_label=series or title, year=year,
                             external_id=video_path)
        return self._submit_job(
            job, download_raiplay,
            video_path, title, kind,
            output_dir=_get_library_path("film" if kind == "film" else "tv"),
            temp_dir=_tmp_dir(job),
            year=year, series=series, season=season, episode=episode,
            progress_factory=self._make_progress_factory(job),
            cancel_event=job.cancel_event,
        )

    def submit_podcast_episode(self, audio_url: str, show: str, title: str, output_dir: str,
                               user_id: int = None, batch_id: str = None,
                               batch_kind: str = None, batch_label: str = None) -> str:
        from app.core.podcasts import download_episode

        # Not schedulable on its own; a follow sends it in a batch so the show groups.
        job = self._make_job(title, "podcast", phases=["video", "done"],
                             user_id=user_id, batch_id=batch_id, batch_kind=batch_kind,
                             batch_label=batch_label, media_label=show)
        return self._submit_job(
            job, download_episode,
            audio_url, show, title,
            output_dir=output_dir,
            temp_dir=_tmp_dir(job),
            progress_factory=self._make_progress_factory(job),
            cancel_event=job.cancel_event,
        )

    def submit_episode(self, tv_id: int, eps: list[dict], ep_index: int, domain: str,
                       token: str, tv_name: str, season: int, year: str = None,
                       schedule_id: str = None,
                       audio_languages: list[str] = None,
                       subtitle_languages: list[str] = None,
                       strict_audio: bool = False,
                       user_id: int = None, batch_id: str = None,
                       batch_kind: str = None, batch_label: str = None,
                       tmdb_id: int = None, first: bool = False) -> str:
        from app.core.tv import download_episode, fmt_ep

        ep = eps[ep_index]
        title = f"{tv_name} S{season:02d}E{fmt_ep(ep['n'])}"
        job = self._make_job(title, "episode", schedule_id=schedule_id,
                             phases=self._compute_phases(audio_languages or ["ita"]),
                             user_id=user_id, batch_id=batch_id, batch_kind=batch_kind,
                             batch_label=batch_label, media_label=tv_name, year=year,
                             season=season, episode_number=str(ep["n"]),
                             external_id=str(tv_id))
        if first:
            job.priority = self._slots.top_priority()
        return self._submit_job(
            job, download_episode,
            tv_id, eps, ep_index, domain, token, tv_name, season,
            output_dir=_get_library_path("tv"),
            temp_dir=_tmp_dir(job),
            progress_factory=self._make_progress_factory(job),
            cancel_event=job.cancel_event,
            year=year,
            audio_languages=audio_languages or ["ita"],
            subtitle_languages=subtitle_languages or ["ita", "eng"],
            strict_audio=strict_audio,
            tmdb_id=tmdb_id,
        )

    # AnimeUnity deliberately gains no tmdb_id: an anime here has no TMDB
    # identifier and its embed lives on a different host, so a fallback
    # provider would have nothing to resolve against.
    def submit_anime_episode(self, anime_id: str, episode: dict, anime_name: str,
                             anime_type: str = "tv", year: str = None,
                             schedule_id: str = None,
                             audio_languages: list[str] = None,
                             subtitle_languages: list[str] = None,
                             strict_audio: bool = False, library: str = "anime",
                             user_id: int = None, batch_id: str = None,
                             batch_kind: str = None, batch_label: str = None,
                             first: bool = False) -> str:
        from app.core.animeunity import download_anime_episode

        ep_num = episode.get("number", "?")
        title = f"{anime_name} E{ep_num}"
        job = self._make_job(title, "anime", schedule_id=schedule_id,
                             phases=self._compute_phases(audio_languages or ["ita"]),
                             user_id=user_id, batch_id=batch_id, batch_kind=batch_kind,
                             batch_label=batch_label, media_label=anime_name, year=year,
                             episode_number=str(ep_num), external_id=str(anime_id))
        if first:
            job.priority = self._slots.top_priority()
        return self._submit_job(
            job, download_anime_episode,
            anime_id, episode, anime_name, anime_type,
            output_dir=_get_library_path(library),
            temp_dir=_tmp_dir(job),
            progress_factory=self._make_progress_factory(job),
            cancel_event=job.cancel_event,
            year=year,
            audio_languages=audio_languages or ["ita"],
            subtitle_languages=subtitle_languages or ["ita", "eng"],
            strict_audio=strict_audio,
        )

    # ── Schedule (future) ──────────────────────────────────────────────────────

    def schedule_film(self, id_film: int, title: str, domain: str,
                      scheduled_at: datetime, year: str = None,
                      audio_languages: list[str] = None,
                      subtitle_languages: list[str] = None,
                      user_id: int = None,
                      tmdb_id: int = None) -> str:
        params = {
            "id": id_film, "title": title, "domain": domain, "year": year,
            "audio_languages": audio_languages or ["ita"],
            "subtitle_languages": subtitle_languages or ["ita", "eng"],
            # Persisted with the schedule: the cache it came from will not
            # survive until the job fires.
            "tmdb_id": tmdb_id,
        }
        return self._add_schedule("film", scheduled_at, params, title,
                                  user_id=user_id, media_label=title, year=year)

    def schedule_episode(self, tv_id: int, eps: list[dict], ep_index: int, domain: str,
                         token: str, tv_name: str, season: int,
                         scheduled_at: datetime, year: str = None,
                         audio_languages: list[str] = None,
                         subtitle_languages: list[str] = None,
                         user_id: int = None, batch_id: str = None,
                         batch_kind: str = None, batch_label: str = None,
                         tmdb_id: int = None) -> str:
        from app.core.tv import fmt_ep
        ep = eps[ep_index]
        title = f"{tv_name} S{season:02d}E{fmt_ep(ep['n'])}"
        params = {
            "tv_id": tv_id, "eps": eps, "ep_index": ep_index,
            "domain": domain, "token": token, "tv_name": tv_name,
            "season": season, "year": year,
            "audio_languages": audio_languages or ["ita"],
            "subtitle_languages": subtitle_languages or ["ita", "eng"],
            "tmdb_id": tmdb_id,
        }
        return self._add_schedule("episode", scheduled_at, params, title,
                                  user_id=user_id, batch_id=batch_id, batch_kind=batch_kind,
                                  batch_label=batch_label, media_label=tv_name, year=year,
                                  season=season, episode_number=str(ep["n"]))

    def schedule_anime_episode(self, anime_id: str, episode: dict, anime_name: str,
                               scheduled_at: datetime, anime_type: str = "tv",
                               year: str = None, library: str = "anime",
                               audio_languages: list[str] = None,
                               subtitle_languages: list[str] = None,
                               user_id: int = None, batch_id: str = None,
                               batch_kind: str = None, batch_label: str = None) -> str:
        ep_num = episode.get("number", "?")
        title = f"{anime_name} E{ep_num}"
        params = {
            "anime_id": anime_id, "episode": episode, "anime_name": anime_name,
            "anime_type": anime_type, "year": year, "library": library,
            "audio_languages": audio_languages or ["ita"],
            "subtitle_languages": subtitle_languages or ["ita", "eng"],
        }
        return self._add_schedule("anime", scheduled_at, params, title,
                                  user_id=user_id, batch_id=batch_id, batch_kind=batch_kind,
                                  batch_label=batch_label, media_label=anime_name, year=year,
                                  episode_number=str(ep_num))

    def _add_schedule(self, type_: str, scheduled_at: datetime, params: dict, title: str,
                      **meta) -> str:
        if self._schedule_store is None:
            raise RuntimeError("ScheduleStore not configured")
        schedule_id = self._schedule_store.add(type_, scheduled_at, params)
        # Firing reuses this same job object, so notification metadata set here
        # survives until the download actually runs. It does not survive a
        # restart (load_scheduled_from_store rebuilds from the JSON params), and
        # neither does the in-memory batch it would belong to.
        meta.setdefault("external_id", _schedule_external_id(params))
        job = self._make_job(title, type_, scheduled_at=scheduled_at, schedule_id=schedule_id,
                             phases=self._compute_phases(params.get("audio_languages") or ["ita"]),
                             **meta)
        with self._lock:
            self._jobs[job.job_id] = job
        self._schedule_store.set_job_id(schedule_id, job.job_id)
        self._broadcast({"type": "job_created", "job": self._job_to_dict(job)})
        return job.job_id

    def load_scheduled_from_store(self):
        """Re-hydrate pending scheduled entries from the JSON store on startup."""
        if self._schedule_store is None:
            return
        for entry in self._schedule_store.list_all():
            if entry.get("fired"):
                continue  # already dispatched in a previous session — skip
            sid = entry["schedule_id"]
            type_ = entry["type"]
            params = entry["params"]
            sa_raw = datetime.fromisoformat(entry["scheduled_at"])
            scheduled_at = sa_raw if sa_raw.tzinfo else sa_raw.replace(tzinfo=timezone.utc)
            title = params.get("title") or params.get("tv_name") or params.get("anime_name", "?")
            # What the registry needs to file the download survives in the
            # params; the rest of the notification metadata does not.
            job = self._make_job(title, type_, scheduled_at=scheduled_at, schedule_id=sid,
                                 phases=self._compute_phases(params.get("audio_languages") or ["ita"]),
                                 media_label=title, year=params.get("year"),
                                 external_id=_schedule_external_id(params))
            with self._lock:
                self._jobs[job.job_id] = job
            self._schedule_store.set_job_id(sid, job.job_id)
            logger.info("Restored scheduled job %s (schedule_id=%s) for %s", job.job_id, sid, scheduled_at)


job_manager = JobManager()
