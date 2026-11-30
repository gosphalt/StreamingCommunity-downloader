"""Podcasts: search the iTunes catalogue, read a feed, download an episode.

Audio only: an episode is one file the feed points to, so there is no playlist,
no stream and no merge. The client sends a feed link and an episode guid; the
audio URL is taken from the feed here, never from the client, and every host
it touches (feed, redirects, enclosure) must be a public one.
"""
import logging
import os
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlparse

import requests

from app.core.domain_recovery import _resolves_to_public
from app.core.ffmpeg_path import get_ffmpeg_exe
from app.core.headers import sanitize_filename
from app.core.paths import windows_path_problem
from app.progress import DownloadCancelledError

logger = logging.getLogger(__name__)

SEARCH_URL = "https://itunes.apple.com/search"
TIMEOUT = 30
MAX_REDIRECTS = 5
MAX_FEED_BYTES = 20 * 1024 * 1024
MAX_EPISODES = 2000
USER_AGENT = "scpanel-podcasts/1.0"
AUDIO_EXTENSIONS = ("mp3", "m4a", "aac", "ogg", "opus", "wav")
ITUNES = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"

class PodcastError(Exception):
    pass


def _public_url(url: str) -> str:
    url = (url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise PodcastError("Link non valido: serve un indirizzo http o https")
    if not _resolves_to_public(parsed.hostname):
        raise PodcastError("Il link non punta a un sito pubblico")
    return url


def _get(url: str, stream: bool = False) -> requests.Response:
    """GET that checks every hop itself: a redirect must not reach a private host."""
    for _ in range(MAX_REDIRECTS + 1):
        url = _public_url(url)
        r = requests.get(url, stream=stream, timeout=TIMEOUT, allow_redirects=False,
                         headers={"User-Agent": USER_AGENT})
        if r.is_redirect:
            location = urljoin(url, r.headers.get("Location", ""))
            r.close()
            url = location
            continue
        r.raise_for_status()
        return r
    raise PodcastError("Troppi reindirizzamenti")


def _text(node) -> str:
    return (node.text or "").strip() if node is not None else ""


def _extension(url: str) -> str:
    match = re.search(r"\.([A-Za-z0-9]{2,5})(?:[?#]|$)", urlparse(url).path or url)
    ext = match.group(1).lower() if match else ""
    return ext if ext in AUDIO_EXTENSIONS else "mp3"


def _is_audio(url: str, mime: str) -> bool:
    """An enclosure is an episode when it declares audio, or names an audio file."""
    if mime.startswith("audio/"):
        return True
    match = re.search(r"\.([A-Za-z0-9]{2,5})(?:[?#]|$)", urlparse(url).path or url)
    return bool(match) and match.group(1).lower() in AUDIO_EXTENSIONS


def search(term: str = "", limit: int = 100) -> list[dict]:
    """Podcasts whose name or author matches the term. The catalogue has no genre filter, so the caller narrows the results by their genre."""
    term = (term or "").strip()
    if not term:
        raise PodcastError("Scrivi il nome di un podcast o del suo autore")
    r = requests.get(SEARCH_URL, timeout=TIMEOUT, headers={"User-Agent": USER_AGENT},
                     params={"media": "podcast", "term": term, "limit": max(1, min(limit, 200))})
    r.raise_for_status()
    shows = []
    for item in r.json().get("results", []):
        if not item.get("feedUrl"):
            continue
        shows.append({
            "feed_url": item["feedUrl"],
            "title": item.get("collectionName") or item.get("trackName") or "",
            "author": item.get("artistName") or "",
            "genre": item.get("primaryGenreName") or "",
            "artwork": item.get("artworkUrl600") or item.get("artworkUrl100") or "",
            "episode_count": item.get("trackCount"),
        })
    return shows


def feed(url: str) -> dict:
    """The show and its episodes, newest first as the feed lists them."""
    r = _get(url, stream=True)
    body = bytearray()
    with r:
        for chunk in r.iter_content(chunk_size=64 * 1024):
            body.extend(chunk)
            if len(body) > MAX_FEED_BYTES:
                raise PodcastError("Il feed è troppo grande")
    try:
        root = ET.fromstring(bytes(body))
    except ET.ParseError:
        raise PodcastError("Il link non è un feed podcast valido")
    channel = root.find("channel")
    if channel is None:
        raise PodcastError("Il link non è un feed podcast valido")

    image = channel.find(ITUNES + "image")
    artwork = (image.get("href") if image is not None else "") or _text(channel.find("image/url"))
    episodes = []
    for item in channel.findall("item"):
        enclosure = item.find("enclosure")
        audio = enclosure.get("url", "") if enclosure is not None else ""
        if not audio or not _is_audio(audio, enclosure.get("type") or ""):
            continue
        guid = _text(item.find("guid")) or audio
        episodes.append({
            "guid": guid,
            "title": _text(item.find("title")) or "Episodio",
            "audio_url": audio,
            "published": _text(item.find("pubDate")),
            "duration": _text(item.find(ITUNES + "duration")),
        })
        if len(episodes) >= MAX_EPISODES:
            break
    return {
        "feed_url": url,
        "title": _text(channel.find("title")),
        "author": _text(channel.find(ITUNES + "author")),
        "artwork": artwork,
        "episodes": episodes,
    }


def episode_path(output_dir: str, show: str, title: str, ext: str) -> str:
    """Show/Episode.ext, the layout a music library reads for audio."""
    folder = sanitize_filename(show.strip()) or "Podcast"
    name = sanitize_filename(title.strip()) or "Episodio"
    return os.path.join(output_dir, folder, f"{name}.{ext}")


def write_tags(source: str, out: str, show: str, title: str) -> bool:
    """Write source to out with the show as artist and album, and the episode as title.

    Jellyfin's Music and Books libraries read these, not folder names. A stream
    copy, so no audio is re-encoded. Returns False when FFmpeg cannot write them.
    """
    cmd = [get_ffmpeg_exe(), "-y", "-loglevel", "error", "-i", source, "-map", "0", "-c", "copy",
           "-map_metadata", "0",
           "-metadata", f"artist={show}", "-metadata", f"album_artist={show}",
           "-metadata", f"album={show}", "-metadata", f"title={title}", "-metadata", "genre=Podcast",
           out]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=600)
    except (subprocess.SubprocessError, OSError) as e:
        logger.warning("Podcast tags could not be written for %s: %s", title, e)
        return False
    return True


def _tagged(source: str, show: str, title: str) -> str:
    """The episode with its tags, or the untagged source when they cannot be written.

    A missing tag must not fail a download.
    """
    out = os.path.join(os.path.dirname(source), "tagged" + os.path.splitext(source)[1])
    return out if write_tags(source, out, show, title) else source


def download_episode(audio_url: str, show: str, title: str, output_dir: str, temp_dir: str,
                     progress_factory=None, cancel_event=None) -> str:
    """Download one episode into output_dir and return the final path."""
    problem = windows_path_problem(output_dir)
    if problem:
        raise ValueError(problem)
    audio_url = _public_url(audio_url)
    ext = _extension(audio_url)
    os.makedirs(temp_dir, exist_ok=True)
    source = os.path.join(temp_dir, f"episode.{ext}")
    with _get(audio_url, stream=True) as r:
        total = int(r.headers.get("Content-Length") or 0)
        bar = progress_factory(total=max(total, 1), phase="video") if progress_factory else None
        try:
            with open(source, "wb") as out:
                for chunk in r.iter_content(chunk_size=256 * 1024):
                    if cancel_event is not None and cancel_event.is_set():
                        raise DownloadCancelledError()
                    out.write(chunk)
                    if bar is not None:
                        bar.update(n=len(chunk), bytes=len(chunk))
        finally:
            if bar is not None:
                bar.close()
    source = _tagged(source, show, title)
    final = episode_path(output_dir, show, title, ext)
    os.makedirs(os.path.dirname(final), exist_ok=True)
    # Staged as a dot-prefixed sibling, so a library scan never indexes a half-written file.
    staged = os.path.join(os.path.dirname(final), "." + os.path.basename(final))
    shutil.move(source, staged)
    os.replace(staged, final)
    return final
