import asyncio
import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from yt_dlp.utils import DownloadError

from app import config
from app.auth.deps import require
from app.auth.permissions import Permission
from app.core import youtube
from app import youtube_follow
from app.core.paths import validate_library_path

logger = logging.getLogger(__name__)

# Per route, not on the router: a MANAGE_SETTINGS grant alone must open the PUT,
# and a DOWNLOAD grant alone must open search and the path read.
router = APIRouter(prefix="/api/youtube", tags=["youtube"])
CAN_DOWNLOAD = [Depends(require(Permission.DOWNLOAD))]
CAN_MANAGE = [Depends(require(Permission.MANAGE_SETTINGS))]


class PathUpdate(BaseModel):
    path: str = Field(max_length=1000)


@router.get("/search", dependencies=CAN_DOWNLOAD)
async def search(q: str = Query(..., min_length=1, max_length=200)):
    try:
        return await asyncio.to_thread(youtube.search, q.strip(), lang=youtube.search_lang())
    except DownloadError as e:
        logger.warning("YouTube search failed: %s", e)
        raise HTTPException(status_code=502, detail="YouTube non risponde o la ricerca è fallita")


@router.get("/path", dependencies=CAN_DOWNLOAD)
def get_path():
    return {"path": youtube.download_dir(), "default": youtube.default_dir()}


class LangUpdate(BaseModel):
    lang: str = Field(max_length=5)


@router.get("/lang", dependencies=CAN_DOWNLOAD)
def get_lang():
    return {"lang": youtube.search_lang()}


@router.put("/lang", dependencies=CAN_MANAGE)
def set_lang(body: LangUpdate):
    if body.lang not in youtube.LANGUAGES:
        raise HTTPException(status_code=400, detail="Lingua non supportata")
    config.update_data({"youtube_lang": body.lang})
    return {"lang": body.lang}


@router.put("/path", dependencies=CAN_MANAGE)
def set_path(body: PathUpdate):
    try:
        path = validate_library_path(body.path)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    config.update_data({"youtube_dir": path})
    return {"path": path}


class PlaylistFollow(BaseModel):
    url: str = Field(min_length=1, max_length=2000)
    # "new": only videos added from now on. "all": the whole playlist too.
    mode: Literal["new", "all"]


@router.get("/playlists", dependencies=CAN_DOWNLOAD)
def list_playlists():
    return {"playlists": youtube_follow.list_follows()}


@router.get("/playlists/preview", dependencies=CAN_DOWNLOAD)
async def preview_playlist(url: str = Query(..., min_length=1, max_length=2000)):
    """Title and size of a playlist, for the confirmation before following it."""
    list_id = youtube.playlist_id_from_link(url)
    if not list_id:
        raise HTTPException(status_code=400, detail="Il link non è una playlist YouTube")
    try:
        show = await asyncio.to_thread(youtube.playlist_entries, list_id)
    except DownloadError as e:
        logger.warning("YouTube playlist read failed: %s", e)
        raise HTTPException(status_code=502, detail="YouTube non risponde o la playlist non è accessibile")
    return {"playlist_id": show["playlist_id"], "title": show["title"], "count": len(show["entries"])}


@router.post("/playlists", status_code=201, dependencies=CAN_DOWNLOAD)
async def follow_playlist(body: PlaylistFollow):
    try:
        return await asyncio.to_thread(youtube_follow.follow, body.url, body.mode)
    except youtube_follow.PlaylistError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except DownloadError as e:
        logger.warning("YouTube playlist read failed: %s", e)
        raise HTTPException(status_code=502, detail="YouTube non risponde o la playlist non è accessibile")


@router.delete("/playlists/{follow_id}", dependencies=CAN_DOWNLOAD)
def unfollow_playlist(follow_id: int):
    if not youtube_follow.remove_follow(follow_id):
        raise HTTPException(status_code=404, detail="Playlist non seguita")
    return {"ok": True}
