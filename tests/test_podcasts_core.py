"""Podcasts: the catalogue search, the feed and the episode download, with the network replaced."""
import pytest

from app.core import podcasts
from app.core.podcasts import PodcastError

FEED = b"""<?xml version="1.0"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
  <channel>
    <title>Show &amp; Co</title>
    <itunes:author>Anna</itunes:author>
    <itunes:image href="https://img.example.com/cover.jpg"/>
    <item>
      <title>Puntata 2</title><guid>g2</guid><pubDate>Sat, 01 Aug 2026 10:00:00 GMT</pubDate>
      <enclosure url="https://cdn.example.com/p2.mp3" type="audio/mpeg"/>
      <itunes:duration>00:42:10</itunes:duration>
    </item>
    <item>
      <title>Testo senza audio</title><guid>g-text</guid>
      <enclosure url="https://cdn.example.com/notes.pdf" type="application/pdf"/>
    </item>
    <item>
      <title>Puntata 1</title><enclosure url="https://cdn.example.com/p1.m4a"/>
    </item>
  </channel>
</rss>"""


class _Resp:
    def __init__(self, body=b"", payload=None, status=200, location=None, headers=None):
        self._body, self._payload, self.status_code = body, payload, status
        self.headers = dict(headers or {})
        if location:
            self.headers["Location"] = location

    @property
    def is_redirect(self):
        return self.status_code in (301, 302, 303, 307, 308) and "Location" in self.headers

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload

    def iter_content(self, chunk_size=0):
        for i in range(0, len(self._body), chunk_size or 1):
            yield self._body[i:i + chunk_size]

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def public_hosts(monkeypatch):
    """Every host resolves to a public address, so the checks pass without DNS."""
    monkeypatch.setattr(podcasts, "_resolves_to_public", lambda host: True)


@pytest.fixture
def net(monkeypatch, public_hosts):
    state = {"calls": [], "responses": {}}

    def fake_get(url, params=None, timeout=None, stream=False, allow_redirects=True, headers=None):
        state["calls"].append((url, params))
        return state["responses"].get(url, _Resp(status=404))
    monkeypatch.setattr(podcasts.requests, "get", fake_get)
    return state


def test_search_asks_the_catalogue_for_podcasts_and_drops_entries_without_a_feed(net):
    net["responses"][podcasts.SEARCH_URL] = _Resp(payload={"results": [
        {"feedUrl": "https://a.example/feed", "collectionName": "A", "artistName": "X",
         "primaryGenreName": "News", "artworkUrl600": "https://i/a.jpg", "trackCount": 10},
        {"collectionName": "no feed", "primaryGenreName": "News"},
    ]})
    shows = podcasts.search("news")
    assert [s["title"] for s in shows] == ["A"]
    assert shows[0]["genre"] == "News"
    assert net["calls"][0][1]["media"] == "podcast"


def test_search_refuses_an_empty_term_before_any_request(net):
    with pytest.raises(PodcastError):
        podcasts.search("   ")
    assert net["calls"] == []


def test_the_feed_gives_the_show_and_only_its_audio_episodes(net):
    net["responses"]["https://show.example/feed.xml"] = _Resp(body=FEED)
    show = podcasts.feed("https://show.example/feed.xml")
    assert show["title"] == "Show & Co"
    assert show["author"] == "Anna"
    assert show["artwork"] == "https://img.example.com/cover.jpg"
    assert [e["title"] for e in show["episodes"]] == ["Puntata 2", "Puntata 1"]
    assert show["episodes"][0]["guid"] == "g2"
    # Without a guid the audio URL is the identity of the episode.
    assert show["episodes"][1]["guid"] == "https://cdn.example.com/p1.m4a"


def test_a_feed_that_is_not_xml_or_not_a_podcast_is_refused(net):
    net["responses"]["https://bad.example/x"] = _Resp(body=b"<html>no</html>")
    with pytest.raises(PodcastError):
        podcasts.feed("https://bad.example/x")
    net["responses"]["https://bad.example/y"] = _Resp(body=b"not xml at all")
    with pytest.raises(PodcastError):
        podcasts.feed("https://bad.example/y")


def test_a_private_address_is_refused_before_any_request(monkeypatch, net):
    monkeypatch.setattr(podcasts, "_resolves_to_public", lambda host: False)
    for url in ("http://192.168.1.1/feed", "file:///etc/passwd", "https:///no-host"):
        with pytest.raises(PodcastError):
            podcasts.feed(url)
    assert net["calls"] == []


def test_a_redirect_to_a_private_host_is_refused(monkeypatch, net):
    hosts = {"show.example": True, "10.0.0.5": False}
    monkeypatch.setattr(podcasts, "_resolves_to_public", lambda host: hosts.get(host, True))
    net["responses"]["https://show.example/feed"] = _Resp(status=302, location="https://10.0.0.5/x")
    with pytest.raises(PodcastError):
        podcasts.feed("https://show.example/feed")
    assert [c[0] for c in net["calls"]] == ["https://show.example/feed"]


def test_an_episode_lands_under_its_show_and_is_staged_first(net, tmp_path, monkeypatch):
    url = "https://cdn.example.com/p2.mp3"
    net["responses"][url] = _Resp(body=b"audio-bytes", headers={"Content-Length": "11"})
    final = podcasts.download_episode(url, "Show & Co", "Puntata 2", str(tmp_path / "Podcast"),
                                      str(tmp_path / "tmp"))
    assert final == podcasts.episode_path(str(tmp_path / "Podcast"), "Show & Co", "Puntata 2", "mp3")
    assert final.endswith("Puntata 2.mp3")
    with open(final, "rb") as f:
        assert f.read() == b"audio-bytes"
    assert not any(p.name.startswith(".") for p in (tmp_path / "Podcast").rglob("*"))


def test_a_cancel_writes_no_episode(net, tmp_path):
    import threading
    from app.progress import DownloadCancelledError
    url = "https://cdn.example.com/p2.mp3"
    net["responses"][url] = _Resp(body=b"x" * 10)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(DownloadCancelledError):
        podcasts.download_episode(url, "S", "T", str(tmp_path / "P"), str(tmp_path / "tmp"),
                                  cancel_event=cancel)
    assert not any(p.suffix == ".mp3" for p in (tmp_path / "P").rglob("*")) if (tmp_path / "P").exists() else True


def test_an_episode_carries_the_show_and_the_title_as_tags(net, tmp_path, monkeypatch):
    """Real FFmpeg: the tags are written into the audio, and the bytes are a stream copy."""
    import subprocess
    from app.core.ffmpeg_path import get_ffmpeg_exe
    source = tmp_path / "in.mp3"
    subprocess.run([get_ffmpeg_exe(), "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=d=1",
                    "-c:a", "libmp3lame", str(source)], check=True)
    url = "https://cdn.example.com/p2.mp3"
    net["responses"][url] = _Resp(body=source.read_bytes())
    final = podcasts.download_episode(url, "Show & Co", "Puntata 2", str(tmp_path / "P"),
                                      str(tmp_path / "tmp"))
    info = subprocess.run([get_ffmpeg_exe(), "-i", final], capture_output=True, text=True).stderr
    assert "artist" in info and "Show & Co" in info
    assert "Puntata 2" in info and "Podcast" in info


def test_an_episode_still_lands_when_the_tags_cannot_be_written(net, tmp_path, monkeypatch):
    import subprocess
    def broken(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "ffmpeg")
    monkeypatch.setattr(podcasts.subprocess, "run", broken)
    url = "https://cdn.example.com/p2.mp3"
    net["responses"][url] = _Resp(body=b"audio-bytes")
    final = podcasts.download_episode(url, "Show", "Puntata 2", str(tmp_path / "P"), str(tmp_path / "tmp"))
    with open(final, "rb") as f:
        assert f.read() == b"audio-bytes"
