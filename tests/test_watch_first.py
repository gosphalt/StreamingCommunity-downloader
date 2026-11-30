"""An episode a followed series asks for goes next in line, ahead of everything waiting."""

import threading
from types import SimpleNamespace

from app.jobs import DownloadSlots


def _job(name, seq, priority=0):
    return SimpleNamespace(
        name=name, queue_seq=seq, priority=priority,
        pause_event=threading.Event(), cancel_event=threading.Event(),
        granted=False, slot_counted=False, on_grant=None,
    )


def _line(*jobs):
    slots = DownloadSlots(1)
    slots._busy = slots._limit
    slots._line.extend(jobs)
    for j in jobs:
        slots._waiters[id(j)] = threading.Condition(slots._cond)
    return slots


def _next_name(slots):
    return max(slots._line, key=DownloadSlots._order_key).name


def test_top_priority_is_above_every_waiting_job():
    slots = _line(_job("a", 1, priority=0), _job("b", 2, priority=5))
    assert slots.top_priority() == 6


def test_an_empty_line_gives_a_priority_above_zero():
    assert DownloadSlots(1).top_priority() == 1


def test_a_followed_episode_jumps_ahead_of_a_waiting_queue():
    slots = _line(_job("manual-1", 1), _job("manual-2", 2), _job("manual-3", 3))
    watch = _job("watch", 4, priority=slots.top_priority())
    slots._line.append(watch)
    assert _next_name(slots) == "watch"


def test_a_newer_followed_episode_is_next_before_an_older_one():
    slots = _line(_job("manual", 1))
    older = _job("watch-old", 2, priority=slots.top_priority())
    slots._line.append(older)
    newer = _job("watch-new", 3, priority=slots.top_priority())
    slots._line.append(newer)
    assert _next_name(slots) == "watch-new"


def test_the_priority_survives_a_restart_record():
    from app.jobs import _RESUME_FIELDS
    assert "priority" in _RESUME_FIELDS


def test_a_submitted_followed_episode_carries_the_top_priority(monkeypatch):
    from app import jobs
    jm = jobs.JobManager()
    seen = []
    monkeypatch.setattr(jm, "_submit_job", lambda job, fn, *a, **k: seen.append(job) or job.job_id)
    eps = [{"n": 1, "id": 1}, {"n": 2, "id": 2}]
    jm.submit_episode(1, eps, 0, "d.example", "t", "Serie", 1, first=True)
    jm.submit_episode(1, eps, 1, "d.example", "t", "Serie", 1)
    assert seen[0].priority > seen[1].priority
    assert seen[1].priority == 0
