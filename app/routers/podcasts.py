"""Podcasts: search the catalogue, read a show, follow it, download an episode.

The client names a show by its feed link and an episode by its guid. The audio
URL is looked up in the feed here, so a request cannot point the download at a
host of its own.
"""
import asyncio
import logging
from typing import Literal

import requests
from fastapi import APIRouter, Depends, HTTPException, Query, Request as HttpRequest
from pydantic import BaseModel, Field

from app import podcast_store, podcast_watch
from app.auth.deps import require
from app.auth.permissions import Permission
from app.core import podcasts
from app.core.podcasts import PodcastError
from app.jobs import job_manager
from app.routers.downloads import _acting_user_id

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/podcasts", tags=["podcasts"])
CAN_DOWNLOAD = [Depends(require(Permission.DOWNLOAD))]


def _upstream(exc: Exception) -> HTTPException:
    logger.warning("Podcast request failed: %s", exc)
    return HTTPException(status_code=502, detail="Il servizio dei podcast non risponde")


class FollowRequest(BaseModel):
    feed_url: str = Field(min_length=1, max_length=2000)
    # "new": only episodes published from now on. "all": the whole archive too.
    mode: Literal["new", "all"]


class DownloadRequest(BaseModel):
    feed_url: str = Field(min_length=1, max_length=2000)
    guid: str = Field(min_length=1, max_length=2000)


@router.get("/search", dependencies=CAN_DOWNLOAD)
async def search(q: str = Query(..., min_length=1, max_length=200)):
    try:
        return {"shows": await asyncio.to_thread(podcasts.search, q)}
    except PodcastError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except requests.RequestException as e:
        raise _upstream(e)


@router.get("/feed", dependencies=CAN_DOWNLOAD)
async def feed(url: str = Query(..., min_length=1, max_length=2000)):
    try:
        return await asyncio.to_thread(podcasts.feed, url)
    except PodcastError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except requests.RequestException as e:
        raise _upstream(e)


@router.get("/follows", dependencies=CAN_DOWNLOAD)
def list_follows():
    return {"follows": podcast_store.list_follows()}


@router.post("/follows", status_code=201, dependencies=CAN_DOWNLOAD)
async def follow(body: FollowRequest):
    try:
        row = await asyncio.to_thread(podcast_watch.follow, body.feed_url, body.mode)
    except PodcastError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except requests.RequestException as e:
        raise _upstream(e)
    return row


@router.delete("/follows/{follow_id}", dependencies=CAN_DOWNLOAD)
def unfollow(follow_id: int):
    if not podcast_store.remove_follow(follow_id):
        raise HTTPException(status_code=404, detail="Podcast non seguito")
    return {"ok": True}


@router.post("/download", status_code=202, dependencies=CAN_DOWNLOAD)
async def download(body: DownloadRequest, http_request: HttpRequest):
    """Download one episode now. The audio URL comes from the feed, never from the client."""
    try:
        show = await asyncio.to_thread(podcasts.feed, body.feed_url)
        library = podcast_watch.podcast_library()
    except PodcastError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except requests.RequestException as e:
        raise _upstream(e)
    episode = next((e for e in show["episodes"] if e["guid"] == body.guid), None)
    if episode is None:
        raise HTTPException(status_code=404, detail="Puntata non trovata nel feed")
    job_id = job_manager.submit_podcast_episode(
        episode["audio_url"], show["title"], episode["title"], library,
        user_id=_acting_user_id(http_request))
    return {"job_id": job_id}
