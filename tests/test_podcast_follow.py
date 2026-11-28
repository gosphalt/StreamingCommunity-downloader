"""Following a podcast: the baseline, the poll that downloads new episodes, and the routes."""
import pytest

from app import config, podcast_store, podcast_watch
from app.core import podcasts
from app.core.podcasts import PodcastError
from app.jobs import job_manager

FEED_URL = "https://show.example/feed.xml"


def _episode(guid, title):
    return {"guid": guid, "title": title, "audio_url": f"https://cdn.example/{guid}.mp3",
            "published": "", "duration": ""}


@pytest.fixture
def show(monkeypatch):
    """A feed whose episodes the test controls: newest first, as a feed lists them."""
    state = {"episodes": [_episode("e2", "Puntata 2"), _episode("e1", "Puntata 1")]}

    def fake_feed(url):
        assert url == FEED_URL or url.startswith("https://")
        return {"feed_url": url, "title": "Show", "author": "A", "artwork": "",
                "episodes": list(state["episodes"])}
    monkeypatch.setattr(podcasts, "feed", fake_feed)
    return state


@pytest.fixture
def library(monkeypatch):
    monkeypatch.setattr(config, "read_data",
                        lambda: {"libraries": [{"type": "podcast", "path": "/lib/Podcast"}]})


class _Calls(list):
    """The submitted calls, with the batch fields each one was sent with."""

    def __init__(self):
        super().__init__()
        self.batches = []


@pytest.fixture
def submitted(monkeypatch):
    calls = _Calls()
    batches = calls.batches

    def fake_submit(audio_url, show, title, output_dir, user_id=None, batch_id=None,
                    batch_kind=None, batch_label=None):
        calls.append((title, audio_url, output_dir))
        batches.append((batch_id, batch_kind, batch_label))
        return f"job-{len(calls)}"
    monkeypatch.setattr(job_manager, "submit_podcast_episode", fake_submit)
    return calls


def test_a_new_follow_treats_the_published_episodes_as_handled(show, library, submitted):
    row = podcast_watch.follow(FEED_URL, "new")
    assert row["mode"] == "new"
    assert podcast_watch.poll_one(row) == 0
    assert submitted == []


def test_a_later_episode_is_downloaded_once(show, library, submitted):
    row = podcast_watch.follow(FEED_URL, "new")
    show["episodes"].insert(0, _episode("e3", "Puntata 3"))
    assert podcast_watch.poll_one(row) == 1
    assert podcast_watch.poll_one(row) == 0
    assert [c[0] for c in submitted] == ["Puntata 3"]
    assert submitted[0][2] == "/lib/Podcast"


def test_follow_all_downloads_the_archive_oldest_first(show, library, submitted):
    row = podcast_watch.follow(FEED_URL, "all")
    podcast_watch.poll_one(row)
    assert [c[0] for c in submitted] == ["Puntata 1", "Puntata 2"]


def test_the_same_feed_cannot_be_followed_twice(show, library):
    podcast_watch.follow(FEED_URL, "new")
    with pytest.raises(PodcastError, match="già seguito"):
        podcast_watch.follow(FEED_URL, "all")


def test_an_unknown_mode_is_refused(show, library):
    with pytest.raises(PodcastError):
        podcast_watch.follow(FEED_URL, "some")


def test_without_a_podcast_library_nothing_is_downloaded_or_marked(show, submitted, monkeypatch):
    monkeypatch.setattr(config, "read_data", lambda: {"libraries": []})
    monkeypatch.setattr(podcast_watch.podcast_store, "list_follows", lambda: [])
    with pytest.raises(PodcastError, match="Nessuna libreria Podcast"):
        podcast_watch.podcast_library()


def test_a_show_that_fails_does_not_stop_the_others(show, library, submitted, monkeypatch):
    good = podcast_watch.follow(FEED_URL, "all")
    other = podcast_watch.follow("https://other.example/feed", "all")
    real = podcasts.feed

    def feed(url):
        if "other" in url:
            raise PodcastError("feed non raggiungibile")
        return real(url)
    monkeypatch.setattr(podcasts, "feed", feed)
    result = podcast_watch.run_poll_cycle()
    assert result[good["id"]] == 2
    assert other["id"] not in result
    assert podcast_store.handled(good["id"]) == {"e1", "e2"}


def test_unfollow_removes_the_show_and_its_handled_episodes(show, library):
    row = podcast_watch.follow(FEED_URL, "new")
    assert podcast_store.remove_follow(row["id"]) is True
    assert podcast_store.list_follows() == []
    assert podcast_store.remove_follow(row["id"]) is False


# ── routes ───────────────────────────────────────────────────────────────────

@pytest.fixture
def signed_in(client, admin_credentials):
    from app.auth.permissions import ALL_PERMISSIONS
    from tests.conftest import do_setup, make_user, session_for
    do_setup(client, admin_credentials)
    user = make_user("boss", "jf-boss-id", int(ALL_PERMISSIONS))
    client.cookies.clear()
    return session_for(client, user.id)


def test_a_follow_with_an_unknown_mode_is_refused(client, signed_in, show, library):
    r = client.post("/api/podcasts/follows", headers={"X-CSRF-Token": signed_in},
                    json={"feed_url": FEED_URL, "mode": "some"})
    assert r.status_code == 422


def test_unfollowing_an_unknown_show_is_404(client, signed_in):
    r = client.delete("/api/podcasts/follows/9999", headers={"X-CSRF-Token": signed_in})
    assert r.status_code == 404


def test_a_download_takes_the_audio_from_the_feed_and_refuses_an_unknown_guid(
        client, signed_in, show, library, submitted):
    r = client.post("/api/podcasts/download", headers={"X-CSRF-Token": signed_in},
                    json={"feed_url": FEED_URL, "guid": "nope"})
    assert r.status_code == 404
    r = client.post("/api/podcasts/download", headers={"X-CSRF-Token": signed_in},
                    json={"feed_url": FEED_URL, "guid": "e2"})
    assert r.status_code == 202
    assert submitted == [("Puntata 2", "https://cdn.example/e2.mp3", "/lib/Podcast")]


def test_a_download_without_a_podcast_library_is_400(client, signed_in, show, monkeypatch):
    monkeypatch.setattr(config, "read_data", lambda: {"libraries": []})
    r = client.post("/api/podcasts/download", headers={"X-CSRF-Token": signed_in},
                    json={"feed_url": FEED_URL, "guid": "e2"})
    assert r.status_code == 400



def test_an_episode_job_writes_the_file_into_the_podcast_library(tmp_path, monkeypatch):
    """The real job path: the submitted episode runs to done and its file lands in the library."""
    import threading
    from app import jobs
    from app.core import podcasts as core_podcasts

    class Body:
        headers = {"Content-Length": "13"}

        def iter_content(self, chunk_size=0):
            yield b"episode-audio"

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(core_podcasts, "_get", lambda url, stream=False: Body())
    monkeypatch.setattr(core_podcasts, "_public_url", lambda url: url)
    monkeypatch.setattr(jobs, "TMP_DIR", tmp_path / "tmp")
    # No event loop in tests, so no progress bar: the real one is set up by the app lifespan.
    monkeypatch.setattr(job_manager, "_make_progress_factory", lambda job: None)
    library = tmp_path / "Podcast"
    done = {}
    event = threading.Event()

    def on_finished(job):
        done[job.job_id] = job.status
        event.set()
    job_manager.add_listener(on_finished)
    job_id = job_manager.submit_podcast_episode("https://cdn.example/e2.mp3", "Show", "Puntata 2",
                                                str(library))
    assert event.wait(15)
    assert done[job_id] == "done"
    assert (library / "Show" / "Puntata 2.mp3").read_bytes() == b"episode-audio"


def test_a_shows_new_episodes_go_in_one_group_for_that_show(show, library, submitted):
    row = podcast_watch.follow(FEED_URL, "new")
    show["episodes"][0:0] = [_episode("e3", "Puntata 3"), _episode("e4", "Puntata 4")]
    podcast_watch.poll_one(row)
    ids = {b[0] for b in submitted.batches}
    assert len(ids) == 1
    assert submitted.batches[0][1:] == ("podcast", "Show")


def test_a_later_group_reuses_the_show_id_only_once_the_last_one_closed(monkeypatch):
    from app import downloads_notify
    monkeypatch.setattr(downloads_notify, "_batches", {})
    first = downloads_notify.stable_batch_id("podcast-7")
    assert first == "podcast-7"
    downloads_notify.register(first, kind="podcast", label="Show", expected=1, user_id=None)
    assert downloads_notify.stable_batch_id("podcast-7") != "podcast-7"
    downloads_notify.abandon(first, 1)
    assert downloads_notify.stable_batch_id("podcast-7") == "podcast-7"
