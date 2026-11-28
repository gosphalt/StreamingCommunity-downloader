"""Following a YouTube playlist: the link, the baseline, the poll, and the routes."""
import pytest

from app import youtube_follow
from app.core import youtube
from app.jobs import job_manager

LIST_ID = "PLrAXtmErZgOeiKm4sgNOknGvNjby9efdf"
URL = f"https://www.youtube.com/playlist?list={LIST_ID}"


def _entry(video_id, title):
    return {"id": video_id, "title": title, "channel": "C", "duration": None}


@pytest.fixture
def playlist(monkeypatch):
    state = {"entries": [_entry("aaaaaaaaaaa", "Video A"), _entry("bbbbbbbbbbb", "Video B")]}

    def fake_entries(list_id):
        return {"playlist_id": list_id, "title": "Lista", "entries": list(state["entries"])}
    monkeypatch.setattr(youtube, "playlist_entries", fake_entries)
    return state


class _Calls(list):
    """The submitted calls, with the batch fields each one was sent with."""

    def __init__(self):
        super().__init__()
        self.batches = []


@pytest.fixture
def submitted(monkeypatch):
    calls = _Calls()
    batches = calls.batches

    def fake_submit(video_id, title, user_id=None, batch_id=None, batch_kind=None, batch_label=None):
        calls.append((video_id, title))
        batches.append((batch_id, batch_kind, batch_label))
        return f"job-{len(calls)}"
    monkeypatch.setattr(job_manager, "submit_youtube", fake_submit)
    return calls


def test_the_playlist_id_comes_from_a_youtube_link_only():
    assert youtube.playlist_id_from_link(URL) == LIST_ID
    assert youtube.playlist_id_from_link(f"youtu.be/x?list={LIST_ID}") == LIST_ID
    assert youtube.playlist_id_from_link(f"https://evil.example/playlist?list={LIST_ID}") is None
    assert youtube.playlist_id_from_link("https://www.youtube.com/playlist?list=bad id") is None
    assert youtube.playlist_id_from_link("nessun link") is None


def test_a_new_follow_treats_the_videos_already_listed_as_handled(playlist, submitted):
    row = youtube_follow.follow(URL, "new")
    assert row["mode"] == "new" and row["title"] == "Lista"
    assert youtube_follow.poll_one(row) == 0
    assert submitted == []


def test_a_video_added_later_is_queued_once(playlist, submitted):
    row = youtube_follow.follow(URL, "new")
    playlist["entries"].append(_entry("ccccccccccc", "Video C"))
    assert youtube_follow.poll_one(row) == 1
    assert youtube_follow.poll_one(row) == 0
    assert submitted == [("ccccccccccc", "Video C")]


def test_follow_all_queues_the_whole_playlist_on_the_first_poll(playlist, submitted):
    row = youtube_follow.follow(URL, "all")
    youtube_follow.poll_one(row)
    assert [c[0] for c in submitted] == ["aaaaaaaaaaa", "bbbbbbbbbbb"]


def test_the_same_playlist_cannot_be_followed_twice(playlist):
    youtube_follow.follow(URL, "new")
    with pytest.raises(youtube_follow.PlaylistError, match="già seguita"):
        youtube_follow.follow(URL, "all")


def test_an_empty_playlist_is_refused(playlist):
    playlist["entries"] = []
    with pytest.raises(youtube_follow.PlaylistError, match="vuota"):
        youtube_follow.follow(URL, "new")


def test_a_link_that_is_not_a_playlist_is_refused(playlist):
    with pytest.raises(youtube_follow.PlaylistError, match="non è una playlist"):
        youtube_follow.follow("https://www.youtube.com/watch?v=aaaaaaaaaaa", "new")


def test_one_playlist_failing_does_not_stop_the_others(playlist, submitted, monkeypatch):
    good = youtube_follow.follow(URL, "all")
    other_id = "PLBCF2DAC6FFB574DE"
    youtube_follow.follow(f"https://www.youtube.com/playlist?list={other_id}", "all")
    real = youtube.playlist_entries

    def entries(list_id):
        if list_id == other_id:
            raise RuntimeError("non raggiungibile")
        return real(list_id)
    monkeypatch.setattr(youtube, "playlist_entries", entries)
    result = youtube_follow.run_poll_cycle()
    assert result[good["id"]] == 2
    assert len(result) == 1


def test_unfollow_removes_the_playlist_and_its_handled_videos(playlist):
    row = youtube_follow.follow(URL, "new")
    assert youtube_follow.remove_follow(row["id"]) is True
    assert youtube_follow.list_follows() == []
    assert youtube_follow.remove_follow(row["id"]) is False


# ── routes ───────────────────────────────────────────────────────────────────

@pytest.fixture
def signed_in(client, admin_credentials):
    from app.auth.permissions import ALL_PERMISSIONS
    from tests.conftest import do_setup, make_user, session_for
    do_setup(client, admin_credentials)
    user = make_user("boss", "jf-boss-id", int(ALL_PERMISSIONS))
    client.cookies.clear()
    return session_for(client, user.id)


def test_a_follow_with_an_unknown_mode_is_refused(client, signed_in, playlist):
    r = client.post("/api/youtube/playlists", headers={"X-CSRF-Token": signed_in},
                    json={"url": URL, "mode": "some"})
    assert r.status_code == 422


def test_a_non_playlist_link_is_400_on_preview(client, signed_in):
    r = client.get("/api/youtube/playlists/preview", params={"url": "https://www.youtube.com/watch?v=aaaaaaaaaaa"},
                   headers={"X-CSRF-Token": signed_in})
    assert r.status_code == 400


def test_follow_then_unfollow_over_the_routes(client, signed_in, playlist):
    r = client.post("/api/youtube/playlists", headers={"X-CSRF-Token": signed_in},
                    json={"url": URL, "mode": "new"})
    assert r.status_code == 201
    follow_id = r.json()["id"]
    assert client.get("/api/youtube/playlists", headers={"X-CSRF-Token": signed_in}).json()["playlists"]
    r = client.delete(f"/api/youtube/playlists/{follow_id}", headers={"X-CSRF-Token": signed_in})
    assert r.status_code == 200
    r = client.delete(f"/api/youtube/playlists/{follow_id}", headers={"X-CSRF-Token": signed_in})
    assert r.status_code == 404


def test_a_playlists_new_videos_go_in_one_group(playlist, submitted):
    row = youtube_follow.follow(URL, "new")
    playlist["entries"].append(_entry("ccccccccccc", "Video C"))
    playlist["entries"].append(_entry("ddddddddddd", "Video D"))
    youtube_follow.poll_one(row)
    assert len({b[0] for b in submitted.batches}) == 1
    assert submitted.batches[0][1:] == ("youtube_playlist", "Lista")
