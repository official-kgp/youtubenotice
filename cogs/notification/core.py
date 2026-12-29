from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp
import discord
from aiohttp import web
from discord.ext import commands, tasks
from dotenv import load_dotenv

from cogs.common.database import Database
from cogs.common.layouts import (
    PING_ROLES,
    is_live_start_message,
    legacy_card_details,
    live_start_layout,
    notification_layout,
    resolve_notification_role_ids,
    thread_name,
)

load_dotenv(dotenv_path="ci/.env")

log = logging.getLogger("youtubenotice.notification")
WEBSUB_HUB = "https://pubsubhubbub.appspot.com/subscribe"
YOUTUBE_API = "https://www.googleapis.com/youtube/v3"
ATOM_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
}
CHANNEL_ID_RE = re.compile(r"^UC[a-zA-Z0-9_-]{22}$")
VIDEO_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{11}$")
DB_PATH = Path(os.getenv("YOUTUBE_DB_PATH", "data/youtube_notice.sqlite3"))
API_KEY = os.getenv("YOUTUBE_API_KEY", "")
WEBSUB_SECRET = os.getenv("YOUTUBE_WEBSUB_SECRET", "")
CALLBACK_URL = os.getenv("YOUTUBE_CALLBACK_URL", "").rstrip("/")
WEB_HOST = os.getenv("YOUTUBE_WEB_HOST", "127.0.0.1")
WEB_PORT = int(os.getenv("YOUTUBE_WEB_PORT", "8765"))
SUBSCRIPTION_LEASE = 864000
SCAN_BATCH_SIZE = 50
LATEST_UPLOADS_PER_CHANNEL = 10
WEBSUB_QUEUE_LIMIT = 500
ERROR_REPORT_COOLDOWN = timedelta(minutes=15)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class YouTubeNotification(commands.Cog):
    """WebSub receiver, periodic reconciliation, and Forum delivery core."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.db: Database | None = None
        self.session: aiohttp.ClientSession | None = None
        self.web_runner: web.AppRunner | None = None
        self.process_lock = asyncio.Lock()
        self.layout_refresh_lock = asyncio.Lock()
        self.pending_subscriptions: dict[str, datetime] = {}
        self.pending_unsubscribes: dict[str, datetime] = {}
        self._startup_renewal = True
        self.websub_queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue(maxsize=WEBSUB_QUEUE_LIMIT)
        self.websub_worker_task: asyncio.Task | None = None
        self._queued_websub_events: set[tuple[str, str]] = set()

    async def cog_load(self) -> None:
        if not API_KEY:
            log.warning("YOUTUBE_API_KEY is not configured; API polling is disabled.")
        self.db = Database(DB_PATH)
        self.bot.youtube_db = self.db

        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=20),
            headers={"User-Agent": "YouTubeNotice/1.0"},
        )
        app = web.Application(client_max_size=256 * 1024)
        app.router.add_get("/websub", self.websub_verify)
        app.router.add_post("/websub", self.websub_receive)

        self.web_runner = web.AppRunner(app)
        await self.web_runner.setup()
        site = web.TCPSite(self.web_runner, WEB_HOST, WEB_PORT)
        await site.start()
        log.info("WebSub callback listener started at %s:%s", WEB_HOST, WEB_PORT)

        self.websub_worker_task = asyncio.create_task(self.websub_event_worker(), name="youtubenotice-websub-pipeline")
        self.renew_subscriptions.start()
        self.reconcile_channels.start()

    async def cog_unload(self) -> None:
        self.renew_subscriptions.cancel()
        self.reconcile_channels.cancel()
        if self.websub_worker_task:
            self.websub_worker_task.cancel()
            try:
                await self.websub_worker_task
            except asyncio.CancelledError:
                pass
        if self.web_runner:
            await self.web_runner.cleanup()
        if self.session and not self.session.closed:
            await self.session.close()
        if self.db:
            self.db.close()
        self.bot.youtube_db = None

    def database(self) -> Database:
        if self.db is None:
            raise RuntimeError("YouTube database has not been initialized.")
        return self.db

    @staticmethod
    def channel_id_from_topic(topic: str) -> str | None:
        match = re.search(r"(?:\?|&)channel_id=(UC[a-zA-Z0-9_-]{22})(?:&|$)", topic)
        return match.group(1) if match else None

    async def websub_verify(self, request: web.Request) -> web.Response:
        mode = request.query.get("hub.mode", "")
        topic = request.query.get("hub.topic", "")
        challenge = request.query.get("hub.challenge")
        channel_id = self.channel_id_from_topic(topic)

        if mode not in {"subscribe", "unsubscribe"} or not challenge or not channel_id:
            raise web.HTTPBadRequest(text="Invalid WebSub verification request.")
        expected_topic = f"https://www.youtube.com/xml/feeds/videos.xml?channel_id={channel_id}"
        if topic != expected_topic:
            raise web.HTTPForbidden(text="Unexpected WebSub topic.")

        if mode == "subscribe":
            tracked = self.database().fetchone(
                "SELECT 1 FROM tracked_channels WHERE channel_id=? LIMIT 1",
                (channel_id,),
            )
            pending_until = self.pending_subscriptions.get(channel_id)
            if (
                not tracked
                or pending_until is None
                or pending_until < datetime.now(timezone.utc)
            ):
                self.pending_subscriptions.pop(channel_id, None)
                raise web.HTTPForbidden(text="No matching pending subscription.")
            self.pending_subscriptions.pop(channel_id, None)
            try:
                granted_lease = max(0, int(request.query.get("hub.lease_seconds", "0")))
            except ValueError:
                granted_lease = 0
            self.database().execute(
                """INSERT OR REPLACE INTO subscriptions(
                       channel_id, requested_at, lease_seconds, last_result
                   ) VALUES(?,?,?,?)""",
                (
                    channel_id, utc_now(), granted_lease,
                    "verified" if granted_lease > 0 else "verified_unknown_lease",
                ),
            )
        else:
            pending_until = self.pending_unsubscribes.get(channel_id)
            if pending_until is None or pending_until < datetime.now(timezone.utc):
                self.pending_unsubscribes.pop(channel_id, None)
                raise web.HTTPForbidden(text="No matching pending unsubscription.")
            self.pending_unsubscribes.pop(channel_id, None)
            self.database().execute(
                "DELETE FROM subscriptions WHERE channel_id=?",
                (channel_id,),
            )

        return web.Response(text=challenge, content_type="text/plain")

    async def websub_receive(self, request: web.Request) -> web.Response:
        try:
            raw = await request.read()
            if not WEBSUB_SECRET:
                raise web.HTTPServiceUnavailable(text="WebSub signature verification is not configured.")
            signature = request.headers.get("X-Hub-Signature", "")
            algorithm, separator, supplied_digest = signature.partition("=")
            expected_digest = hmac.new(
                WEBSUB_SECRET.encode("utf-8"), raw, hashlib.sha1,
            ).hexdigest()
            if (
                not separator
                or algorithm.lower() != "sha1"
                or not hmac.compare_digest(supplied_digest, expected_digest)
            ):
                raise web.HTTPForbidden(text="Invalid WebSub signature.")
            root = ET.fromstring(raw)
        except web.HTTPException:
            raise
        except ET.ParseError:
            raise web.HTTPBadRequest(text="Invalid Atom XML.")
        except Exception:
            log.exception("Failed to read WebSub payload.")
            raise web.HTTPBadRequest(text="Invalid request body.")

        entry = root.find("atom:entry", ATOM_NS)
        if entry is None:
            return web.Response(status=204)

        video_id = (entry.findtext("yt:videoId", default="", namespaces=ATOM_NS) or "").strip()
        channel_id = (entry.findtext("yt:channelId", default="", namespaces=ATOM_NS) or "").strip()

        if not VIDEO_ID_RE.fullmatch(video_id) or not CHANNEL_ID_RE.fullmatch(channel_id):
            raise web.HTTPBadRequest(text="Invalid video or channel ID.")

        tracked = self.database().fetchone(
            "SELECT 1 FROM tracked_channels WHERE channel_id=? LIMIT 1",
            (channel_id,),
        )
        if tracked:
            event = (video_id, channel_id)
            if event not in self._queued_websub_events:
                try:
                    self.websub_queue.put_nowait(event)
                    self._queued_websub_events.add(event)
                except asyncio.QueueFull:
                    log.error("WebSub processing queue is full; event dropped: video=%s channel=%s", video_id, channel_id)
                    await self.report_operational_error(channel_id, "websub_queue_full", f"WebSubイベントを処理キューに格納できませんでした。video_id={video_id}")

        return web.Response(status=204)

    async def request_websub(self, channel_id: str, mode: str = "subscribe") -> bool:
        if not CALLBACK_URL or not self.session:
            log.warning("YOUTUBE_CALLBACK_URL is missing; WebSub request skipped.")
            return False
        if not WEBSUB_SECRET:
            log.warning("YOUTUBE_WEBSUB_SECRET is missing; refusing unsigned WebSub subscription.")
            return False

        pending_map = self.pending_subscriptions if mode == "subscribe" else self.pending_unsubscribes
        pending_map[channel_id] = datetime.now(timezone.utc) + timedelta(minutes=30)

        form = {
            "hub.callback": f"{CALLBACK_URL}/websub",
            "hub.topic": f"https://www.youtube.com/xml/feeds/videos.xml?channel_id={channel_id}",
            "hub.verify": "async",
            "hub.mode": mode,
        }
        if mode == "subscribe":
            form["hub.lease_seconds"] = str(SUBSCRIPTION_LEASE)
            form["hub.secret"] = WEBSUB_SECRET

        try:
            async with self.session.post(WEBSUB_HUB, data=form) as response:
                body = await response.text()
                if response.status not in (202, 204):
                    log.warning(
                        "WebSub %s request failed for %s: HTTP %s %s",
                        mode, channel_id, response.status, body[:300],
                    )
                    pending_map.pop(channel_id, None)
                    self.database().execute(
                        "INSERT OR REPLACE INTO subscriptions(channel_id, requested_at, lease_seconds, last_result) VALUES(?,?,?,?)",
                        (channel_id, utc_now(), SUBSCRIPTION_LEASE if mode == "subscribe" else 0, f"HTTP {response.status}"),
                    )
                    return False

            if mode == "subscribe":
                self.database().execute(
                    """INSERT INTO subscriptions(channel_id, requested_at, lease_seconds, last_result)
                       VALUES(?,?,?,?)
                       ON CONFLICT(channel_id) DO UPDATE SET
                       requested_at=CASE WHEN subscriptions.last_result='verified'
                                         THEN subscriptions.requested_at ELSE excluded.requested_at END,
                       lease_seconds=CASE WHEN subscriptions.last_result='verified'
                                          THEN subscriptions.lease_seconds ELSE excluded.lease_seconds END,
                       last_result=CASE WHEN subscriptions.last_result='verified'
                                        THEN subscriptions.last_result ELSE excluded.last_result END""",
                    (channel_id, utc_now(), SUBSCRIPTION_LEASE, "accepted"),
                )
            return True
        except (aiohttp.ClientError, asyncio.TimeoutError):
            pending_map.pop(channel_id, None)
            log.exception("WebSub request failed for %s", channel_id)
            return False

    async def websub_event_worker(self) -> None:
        """Process WebSub events through a bounded FIFO pipeline."""
        while True:
            video_id, channel_id = await self.websub_queue.get()
            event = (video_id, channel_id)
            try:
                await self.process_websub_video(video_id, channel_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("WebSub pipeline failed: video=%s channel=%s", video_id, channel_id)
                await self.report_operational_error(
                    channel_id, "websub_pipeline",
                    f"WebSubイベントの取得・通知処理に失敗しました。video_id={video_id}",
                    exception=exc,
                )
            finally:
                self._queued_websub_events.discard(event)
                self.websub_queue.task_done()

    async def process_websub_video(self, video_id: str, channel_id: str) -> None:
        item = await self.fetch_video(video_id)
        if item and item["channel_id"] == channel_id:
            await self.process_item(item, allow_new_video=True, force_new_video=True)
        else:
            await self.report_operational_error(
                channel_id, "websub_video_fetch",
                f"WebSubイベントの動画情報を取得できませんでした。video_id={video_id}",
            )

    async def report_operational_error(
        self,
        channel_id: str,
        stage: str,
        message: str,
        exception: Exception | None = None,
    ) -> None:
        """Send rate-limited operational alerts to each configured guild log channel."""
        rows = self.database().fetchall(
            """SELECT DISTINCT tc.guild_id, gc.error_log_channel_id
               FROM tracked_channels tc
               JOIN guild_config gc ON gc.guild_id=tc.guild_id
               WHERE tc.channel_id=? AND gc.error_log_channel_id IS NOT NULL""",
            (channel_id,),
        )
        now = datetime.now(timezone.utc)
        error_key = f"{stage}:{channel_id}"[:180]
        for row in rows:
            guild_id = row["guild_id"]
            previous = self.database().fetchone(
                "SELECT last_sent_at FROM error_report_state WHERE guild_id=? AND error_key=?",
                (guild_id, error_key),
            )
            if previous:
                try:
                    last_sent = datetime.fromisoformat(previous["last_sent_at"])
                    if last_sent.tzinfo is None:
                        last_sent = last_sent.replace(tzinfo=timezone.utc)
                    if now - last_sent < ERROR_REPORT_COOLDOWN:
                        continue
                except (TypeError, ValueError):
                    pass
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue
            target = guild.get_channel(row["error_log_channel_id"])
            if target is None:
                try:
                    target = await guild.fetch_channel(row["error_log_channel_id"])
                except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError):
                    log.warning(
                        "Configured error log channel unavailable: guild=%s channel=%s",
                        guild_id, row["error_log_channel_id"],
                        exc_info=True,
                    )
                    continue
            detail = message[:2500]
            if exception is not None:
                detail += f"\n\n例外: {type(exception).__name__}: {str(exception)[:500]}"
            embed = discord.Embed(
                title="⚠️ YouTubeNotice | 運用エラー",
                description=detail[:4000],
                colour=discord.Colour.orange(),
                timestamp=now,
            )
            embed.add_field(name="処理段階", value=stage[:256], inline=True)
            embed.add_field(name="YouTube Channel ID", value=channel_id[:100], inline=True)
            try:
                await target.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
                self.database().execute(
                    """INSERT INTO error_report_state(guild_id,error_key,last_sent_at)
                       VALUES(?,?,?)
                       ON CONFLICT(guild_id,error_key) DO UPDATE SET last_sent_at=excluded.last_sent_at""",
                    (guild_id, error_key, now.isoformat()),
                )
            except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError):
                # Error reporting must never raise a second exception and
                # interrupt the original notification/reconciliation flow.
                log.exception(
                    "Could not send operational error report: guild=%s channel=%s",
                    guild_id, row["error_log_channel_id"],
                )

    async def resolve_channel_id(self, raw_value: str) -> str | None:
        """Resolve a channel ID, @handle, or supported YouTube channel URL."""
        value = (raw_value or "").strip()
        if CHANNEL_ID_RE.fullmatch(value):
            return value
        handle = None
        username = None
        if value.startswith("@"):
            handle = value[1:]
        elif value.startswith(("http://", "https://")):
            parsed = urlparse(value)
            host = (parsed.hostname or "").lower()
            if host not in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
                return None
            parts = [part for part in parsed.path.split("/") if part]
            if len(parts) >= 2 and parts[0] == "channel" and CHANNEL_ID_RE.fullmatch(parts[1]):
                return parts[1]
            if parts and parts[0].startswith("@"):
                handle = parts[0][1:]
            elif len(parts) >= 2 and parts[0] == "user":
                username = parts[1]
            else:
                return None
        else:
            return None
        if handle:
            payload = await self.api_get("channels", {"part": "id", "forHandle": handle})
        elif username:
            payload = await self.api_get("channels", {"part": "id", "forUsername": username})
        else:
            return None
        items = (payload or {}).get("items") or []
        channel_id = items[0].get("id") if items else None
        return channel_id if isinstance(channel_id, str) and CHANNEL_ID_RE.fullmatch(channel_id) else None

    async def api_get(self, endpoint: str, params: dict[str, Any]) -> dict[str, Any] | None:
        if not API_KEY or not self.session:
            return None
        request_params = {**params, "key": API_KEY}
        for attempt in range(3):
            try:
                async with self.session.get(
                    f"{YOUTUBE_API}/{endpoint}", params=request_params
                ) as response:
                    payload = await response.json(content_type=None)
                    if response.status != 200:
                        log.warning(
                            "YouTube API %s returned HTTP %s: %s",
                            endpoint, response.status, str(payload)[:500],
                        )
                        return None
                    return payload
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if attempt < 2:
                    delay = attempt + 1
                    log.warning(
                        "YouTube API %s network request failed (%d/3): %s; retrying in %ds",
                        endpoint, attempt + 1, type(exc).__name__, delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                log.exception("YouTube API request failed after 3 attempts: %s", endpoint)
                return None
            except ValueError:
                log.exception("YouTube API returned invalid JSON: %s", endpoint)
                return None
        return None

    async def fetch_video(self, video_id: str) -> dict[str, Any] | None:
        payload = await self.api_get("videos", {"part": "snippet,contentDetails,liveStreamingDetails", "id": video_id})
        items = (payload or {}).get("items") or []
        if not items:
            return None
        return self.normalize_video(items[0])

    @staticmethod
    def normalize_video(raw: dict[str, Any]) -> dict[str, Any]:
        snippet = raw.get("snippet", {})
        live_state = snippet.get("liveBroadcastContent", "none")
        live_details = raw.get("liveStreamingDetails", {})
        actual_start_time = live_details.get("actualStartTime")
        actual_end_time = live_details.get("actualEndTime")
        # The API's actualStartTime/actualEndTime also appear for Premieres.
        # A completed upload is therefore classified using each guild's delivery history.
        status = live_state if live_state in {"upcoming", "live"} else "video"

        duration = raw.get("contentDetails", {}).get("duration", "")
        duration_match = re.fullmatch(
            r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", duration
        )
        duration_seconds = 0
        if duration_match:
            hours, minutes, seconds = (int(value or 0) for value in duration_match.groups())
            duration_seconds = hours * 3600 + minutes * 60 + seconds

        if status == "live":
            content_type = "live"
        elif status == "upcoming":
            # Data API does not reliably distinguish a Premiere from a scheduled live stream.
            content_type = "premiere"
        else:
            # Aspect ratio is not exposed by the Data API; duration is a best-effort heuristic.
            content_type = "short" if 0 < duration_seconds <= 180 else "horizontal"

        scheduled_start_time = live_details.get("scheduledStartTime")

        thumbnails = snippet.get("thumbnails", {})
        thumbnail = next(
            (thumbnails[key]["url"] for key in ("maxres", "standard", "high", "medium", "default")
             if key in thumbnails and thumbnails[key].get("url")),
            None,
        )
        return {
            "video_id": raw.get("id"),
            "channel_id": snippet.get("channelId"),
            "title": snippet.get("title") or "タイトル未取得",
            "channel_title": snippet.get("channelTitle") or "YouTube",
            "status": status,
            "content_type": content_type,
            "duration_seconds": duration_seconds,
            "thumbnail_url": thumbnail,
            "category_id": snippet.get("categoryId"),
            "published_at": snippet.get("publishedAt"),
            "actual_start_time": actual_start_time,
            "actual_end_time": actual_end_time,
            "scheduled_start_time": scheduled_start_time,
        }

    async def get_uploads_playlist(self, channel_id: str) -> str | None:
        cached = self.database().fetchone(
            "SELECT uploads_playlist_id FROM channel_cache WHERE channel_id=?",
            (channel_id,),
        )
        if cached:
            return cached["uploads_playlist_id"]

        payload = await self.api_get(
            "channels",
            {"part": "contentDetails,snippet", "id": channel_id},
        )
        items = (payload or {}).get("items") or []
        if not items:
            log.warning("No public channel metadata found for %s", channel_id)
            return None

        channel = items[0]
        playlist_id = (
            channel.get("contentDetails", {})
            .get("relatedPlaylists", {})
            .get("uploads")
        )
        if not playlist_id:
            return None

        channel_title = channel.get("snippet", {}).get("title")
        self.database().execute(
            """INSERT INTO channel_cache(channel_id, uploads_playlist_id, channel_title, initialized)
               VALUES(?,?,?,0)
               ON CONFLICT(channel_id) DO UPDATE SET
               uploads_playlist_id=excluded.uploads_playlist_id,
               channel_title=excluded.channel_title""",
            (channel_id, playlist_id, channel_title),
        )
        self.database().execute(
            "UPDATE tracked_channels SET channel_title=? WHERE channel_id=?",
            (channel_title, channel_id),
        )
        return playlist_id

    async def fetch_video_batch(self, video_ids: list[str]) -> list[dict[str, Any]] | None:
        normalized: list[dict[str, Any]] = []
        unique_ids = list(dict.fromkeys(video_ids))
        for start in range(0, len(unique_ids), SCAN_BATCH_SIZE):
            batch = unique_ids[start:start + SCAN_BATCH_SIZE]
            if not batch:
                continue
            payload = await self.api_get(
                "videos",
                {"part": "snippet,contentDetails,liveStreamingDetails", "id": ",".join(batch)},
            )
            if payload is None:
                return None
            normalized.extend(self.normalize_video(raw) for raw in payload.get("items", []))
        return normalized

    async def scan_channel(self, channel_id: str) -> None:
        playlist_id = await self.get_uploads_playlist(channel_id)
        if not playlist_id:
            await self.report_operational_error(
                channel_id, "uploads_playlist",
                "Uploads Playlist IDを取得できませんでした。YouTube APIの応答またはチャンネル情報を確認してください。",
            )
            return

        playlist = await self.api_get(
            "playlistItems",
            {
                "part": "contentDetails",
                "playlistId": playlist_id,
                "maxResults": LATEST_UPLOADS_PER_CHANNEL,
            },
        )
        if playlist is None:
            await self.report_operational_error(
                channel_id, "playlist_items_api",
                "playlistItems.list の取得に失敗しました。APIキー・クォータ・YouTube APIの状態を確認してください。",
            )
            return

        upload_ids = [
            item.get("contentDetails", {}).get("videoId")
            for item in playlist.get("items", [])
            if item.get("contentDetails", {}).get("videoId")
        ]

        cache = self.database().fetchone(
            "SELECT initialized FROM channel_cache WHERE channel_id=?",
            (channel_id,),
        )
        first_scan = not cache or not bool(cache["initialized"])

        # Keep scheduled broadcasts in the watch set even after they leave the
        # latest ten uploads window, so upcoming -> live transitions are found.
        upcoming_rows = self.database().fetchall(
            "SELECT video_id FROM videos WHERE channel_id=? AND status='upcoming'",
            (channel_id,),
        )
        video_ids = list(dict.fromkeys([
            *upload_ids,
            *(row["video_id"] for row in upcoming_rows),
        ]))

        if not video_ids:
            self.database().execute(
                "UPDATE channel_cache SET initialized=1, last_scanned_at=? WHERE channel_id=?",
                (utc_now(), channel_id),
            )
            return

        videos = await self.fetch_video_batch(video_ids)
        if videos is None:
            # Do not mark the initial baseline complete after a transient API
            # error; otherwise old uploads could be misclassified as new later.
            await self.report_operational_error(
                channel_id, "videos_api",
                "videos.list の取得に失敗しました。APIキー・クォータ・YouTube APIの状態を確認してください。",
            )
            return
        for item in videos:
            if item.get("channel_id") != channel_id:
                continue
            allow_new_video = not first_scan
            try:
                await self.process_item(item, allow_new_video=allow_new_video)
            except Exception as exc:
                log.exception("Video pipeline item failed: video=%s channel=%s", item.get("video_id"), channel_id)
                await self.report_operational_error(
                    channel_id, "video_delivery",
                    f"動画通知処理に失敗しました。video_id={item.get('video_id')}",
                    exception=exc,
                )

        self.database().execute(
            "UPDATE channel_cache SET initialized=1, last_scanned_at=? WHERE channel_id=?",
            (utc_now(), channel_id),
        )

    async def process_item(
        self,
        item: dict[str, Any],
        allow_new_video: bool,
        force_new_video: bool = False,
        target_guild_id: int | None = None,
    ) -> None:
        video_id = item.get("video_id")
        channel_id = item.get("channel_id")
        if not video_id or not channel_id:
            return

        async with self.process_lock:
            previous = self.database().fetchone(
                "SELECT status, notification_eligible FROM videos WHERE video_id=?",
                (video_id,),
            )
            eligible = (
                True if force_new_video
                else bool(previous["notification_eligible"]) if previous
                else bool(allow_new_video)
            )

            self.database().execute(
                """INSERT INTO videos(
                       video_id, channel_id, title, channel_title, status,
                       published_at, notification_eligible, updated_at,
                       actual_start_time, actual_end_time, scheduled_start_time, content_type,
                       thumbnail_url, category_id
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(video_id) DO UPDATE SET
                   title=excluded.title,
                   channel_title=excluded.channel_title,
                   status=excluded.status,
                   published_at=excluded.published_at,
                   notification_eligible=MAX(videos.notification_eligible, excluded.notification_eligible),
                   actual_start_time=COALESCE(excluded.actual_start_time, videos.actual_start_time),
                   actual_end_time=COALESCE(excluded.actual_end_time, videos.actual_end_time),
                   scheduled_start_time=COALESCE(excluded.scheduled_start_time, videos.scheduled_start_time),
                   content_type=excluded.content_type,
                   thumbnail_url=COALESCE(excluded.thumbnail_url, videos.thumbnail_url),
                   category_id=COALESCE(excluded.category_id, videos.category_id),
                   updated_at=excluded.updated_at""",
                (
                    video_id, channel_id, item["title"], item["channel_title"],
                    item["status"], item.get("published_at"), int(eligible), utc_now(),
                    item.get("actual_start_time"), item.get("actual_end_time"),
                    item.get("scheduled_start_time"), item.get("content_type"),
                    item.get("thumbnail_url"), item.get("category_id"),
                ),
            )

            configs = self.database().fetchall(
                """SELECT tc.guild_id, gc.forum_id, gc.short_tag_id, gc.horizontal_tag_id,
                          gc.live_tag_id, gc.premiere_tag_id, gc.live_notify_role_id,
                          gc.video_notify_role_id, gc.all_notify_role_id
                   FROM tracked_channels tc
                   JOIN guild_config gc ON gc.guild_id=tc.guild_id
                   WHERE tc.channel_id=? AND (? IS NULL OR tc.guild_id=?)""",
                (channel_id, target_guild_id, target_guild_id),
            )

            for config in configs:
                delivery_item = dict(item)
                delivery = self.database().fetchone(
                    "SELECT thread_id, last_status, webhook_url FROM deliveries WHERE guild_id=? AND video_id=?",
                    (config["guild_id"], video_id),
                )
                previous_status = delivery["last_status"] if delivery else None
                if delivery:
                    # A previously observed LIVE is unambiguously archived.
                    if previous_status in {"live", "archive"} and delivery_item["status"] == "video":
                        delivery_item["status"] = "archive"
                        delivery_item["content_type"] = "archive"
                    elif previous_status == "upcoming" and delivery_item["status"] == "video":
                        # The public Data API cannot reliably distinguish a completed
                        # Premiere from a scheduled livestream if LIVE was never observed.
                        delivery_item["content_type"] = "horizontal"
                        delivery_item["published_at"] = (
                            delivery_item.get("actual_start_time")
                            or delivery_item.get("published_at")
                        )
                        await self.report_operational_error(
                            channel_id,
                            "missed_live_transition",
                            (
                                "配信予定から公開済みへの遷移を検知しましたが、LIVE状態を観測できませんでした。"
                                f" video_id={video_id}\n"
                                f"actualStartTime={delivery_item.get('actual_start_time') or '未取得'}\n"
                                f"actualEndTime={delivery_item.get('actual_end_time') or '未取得'}\n"
                                "これはLIVE開始の取りこぼし、またはPremiere終了の可能性があります。"
                                "YouTube Data APIでは両者を確実に区別できないため、誤分類を避けて通常動画として更新しています。"
                            ),
                        )

                event_kind = None
                if delivery_item["status"] == "upcoming" and not delivery:
                    event_kind = "upcoming"
                elif delivery_item["status"] == "live" and (
                    not delivery or previous_status == "upcoming"
                ):
                    event_kind = "live"
                elif delivery_item["status"] == "video" and eligible and (
                    not delivery or previous_status == "upcoming"
                ):
                    event_kind = "video"

                if event_kind:
                    preference_cog = self.bot.get_cog("YouTubeMemberPreferences")
                    if preference_cog:
                        await preference_cog.dispatch_dm(
                            config["guild_id"], delivery_item, event_kind
                        )

                if delivery:
                    announce_start = previous_status == "upcoming" and delivery_item["status"] == "live"
                    updated = await self.update_live_thread(
                        config, delivery["thread_id"], delivery_item,
                        announce_start=announce_start, webhook_url=delivery["webhook_url"],
                    )
                    if updated:
                        self.database().execute(
                            "UPDATE deliveries SET last_status=? WHERE guild_id=? AND video_id=?",
                            (delivery_item["status"], config["guild_id"], video_id),
                        )
                    else:
                        # A stale delivery row must not permanently suppress a new
                        # Forum post when its previously recorded thread was deleted.
                        await self.recreate_missing_thread(
                            config, delivery["thread_id"], delivery_item
                        )
                    continue

                should_create = delivery_item["status"] in {"upcoming", "live"}
                if delivery_item["status"] in {"video", "archive"}:
                    should_create = eligible
                if should_create:
                    await self.create_forum_thread(config, delivery_item)

    async def ensure_forum_tags(
        self, forum: discord.ForumChannel, guild_id: int, channel_id: str,
        channel_title: str, content_type: str,
    ) -> list[discord.ForumTag]:
        """Create/reuse channel and video-type tags, respecting Discord's 20-tag limit."""
        db = self.database()
        type_names = {
            "short": "Shorts",
            "horizontal": "横動画",
            "live": "LIVE",
            "premiere": "プレミア公開",
            "archive": "アーカイブ",
        }
        type_column = {
            "short": "short_tag_id",
            "horizontal": "horizontal_tag_id",
            "live": "live_tag_id",
            "premiere": "premiere_tag_id",
            "archive": "archive_tag_id",
        }.get(content_type, "horizontal_tag_id")
        config = db.fetchone(
            f"SELECT {type_column} AS type_tag_id FROM guild_config WHERE guild_id=?",
            (guild_id,),
        )
        available = list(forum.available_tags)
        changed = False

        type_tag = next(
            (tag for tag in available if config and config["type_tag_id"] and tag.id == config["type_tag_id"]),
            None,
        )
        if type_tag is None:
            type_tag = next((tag for tag in available if tag.name == type_names.get(content_type)), None)
        if type_tag is None and len(available) < 20:
            type_tag = discord.ForumTag(name=type_names.get(content_type, "横動画"))
            available.append(type_tag)
            changed = True

        channel_row = db.fetchone(
            "SELECT channel_tag_id FROM tracked_channels WHERE guild_id=? AND channel_id=?",
            (guild_id, channel_id),
        )
        channel_tag = next(
            (tag for tag in available if channel_row and channel_row["channel_tag_id"] and tag.id == channel_row["channel_tag_id"]),
            None,
        )
        safe_channel_name = re.sub(r"[\n\r]", " ", channel_title or channel_id).strip()[:20] or channel_id
        if channel_tag is None:
            channel_tag = next((tag for tag in available if tag.name == safe_channel_name), None)
        if channel_tag is None and len(available) < 20:
            channel_tag = discord.ForumTag(name=safe_channel_name)
            available.append(channel_tag)
            changed = True
        if type_tag is None or channel_tag is None:
            log.warning(
                "Forum tag capacity reached or tag creation unavailable: guild=%s channel=%s type=%s",
                guild_id, channel_id, content_type,
            )

        if changed:
            try:
                await forum.edit(available_tags=available, reason="YouTubeNotice automatic tag provisioning")
            except discord.HTTPException:
                log.exception("Could not create automatic Forum tags for guild %s", guild_id)
                return []

        # Re-read tags after edit so IDs assigned by Discord are used.
        available = list(forum.available_tags)
        if changed:
            try:
                forum = await forum.guild.fetch_channel(forum.id)
                available = list(forum.available_tags)
            except discord.HTTPException:
                pass

        type_tag = next((tag for tag in available if tag.name == type_names.get(content_type)), type_tag)
        channel_tag = next((tag for tag in available if tag.name == safe_channel_name), channel_tag)
        if channel_tag and channel_tag.id:
            db.execute(
                "UPDATE tracked_channels SET channel_tag_id=? WHERE guild_id=? AND channel_id=?",
                (channel_tag.id, guild_id, channel_id),
            )
        if type_tag and type_tag.id:
            db.execute(
                f"UPDATE guild_config SET {type_column}=?, updated_at=CURRENT_TIMESTAMP WHERE guild_id=?",
                (type_tag.id, guild_id),
            )
        return [tag for tag in (channel_tag, type_tag) if tag is not None and tag.id]

    async def create_forum_thread(
        self, config: Any, item: dict[str, Any], sender_override: str | None = None
    ) -> bool:
        guild = self.bot.get_guild(config["guild_id"])
        if guild is None:
            return False
        forum = guild.get_channel(config["forum_id"])
        if not isinstance(forum, discord.ForumChannel):
            log.warning("Configured destination is not a ForumChannel: guild=%s", guild.id)
            return False

        applied_tags = await self.ensure_forum_tags(
            forum, guild.id, item["channel_id"], item.get("channel_title", "YouTube"),
            item.get("content_type", "horizontal"),
        )
        role_ids = await self.notification_role_ids(guild, item, config)

        webhook_row = self.database().fetchone(
            "SELECT webhook_url FROM channel_webhooks WHERE guild_id=? AND channel_id=?",
            (guild.id, item["channel_id"]),
        )
        webhook_url = webhook_row["webhook_url"] if webhook_row else None
        if sender_override == "bot":
            webhook_url = None
        elif sender_override == "webhook" and not webhook_url:
            log.error("Webhook sender requested but no mapping exists: guild=%s channel=%s", guild.id, item["channel_id"])
            return False

        try:
            if webhook_url:
                # A configured incoming webhook creates the Forum post itself.
                # Keep the URL snapshot on the delivery so later edits still use
                # the original webhook even if the channel mapping is changed.
                webhook = discord.Webhook.from_url(webhook_url, client=self.bot)
                sent_message = await webhook.send(
                    thread_name=thread_name(item),
                    view=notification_layout(item, role_ids),
                    applied_tags=applied_tags,
                    allowed_mentions=PING_ROLES,
                    wait=True,
                )
                thread_id = sent_message.channel.id
            else:
                # Backward-compatible route for channels without a webhook link.
                thread, _starter = await forum.create_thread(
                    name=thread_name(item),
                    view=notification_layout(item, role_ids),
                    applied_tags=applied_tags,
                    allowed_mentions=PING_ROLES,
                    reason="YouTubeNotice automatic notification",
                )
                thread_id = thread.id
        except (discord.HTTPException, ValueError) as exc:
            log.exception(
                "Failed to create Forum thread: guild=%s forum=%s video=%s status=%s",
                guild.id, forum.id, item.get("video_id"), item.get("status"),
            )
            await self.report_operational_error(
                item.get("channel_id", ""),
                "forum_thread_create",
                (
                    "YouTube通知スレッドの作成に失敗しました。"
                    f" guild_id={guild.id}, forum_id={forum.id}, "
                    f"video_id={item.get('video_id')}, status={item.get('status')}"
                ),
                exception=exc,
            )
            return False

        self.database().execute(
            """INSERT OR REPLACE INTO deliveries
                   (guild_id, video_id, thread_id, last_status, webhook_url)
               VALUES(?,?,?,?,?)""",
            (guild.id, item["video_id"], thread_id, item["status"], webhook_url),
        )
        return True

    async def recreate_missing_thread(
        self, config: Any, thread_id: int, item: dict[str, Any]
    ) -> None:
        """Recreate a Forum post only when its recorded thread is confirmed deleted."""
        guild = self.bot.get_guild(config["guild_id"])
        if guild is None or guild.get_thread(thread_id) is not None:
            return
        try:
            await guild.fetch_channel(thread_id)
        except discord.NotFound:
            log.warning(
                "Recorded YouTube thread no longer exists; recreating: guild=%s video=%s thread=%s",
                guild.id, item["video_id"], thread_id,
            )
            self.database().execute(
                "DELETE FROM deliveries WHERE guild_id=? AND video_id=?",
                (guild.id, item["video_id"]),
            )
            await self.create_forum_thread(config, item)
        except discord.HTTPException:
            # Transient API failures should not create duplicate threads.
            log.exception(
                "Could not verify recorded YouTube thread: guild=%s video=%s thread=%s",
                guild.id, item["video_id"], thread_id,
            )

    async def fetch_delivery_thread(
        self, guild: discord.Guild, thread_id: int
    ) -> discord.Thread | None:
        thread = guild.get_thread(thread_id)
        if thread is None:
            try:
                fetched = await guild.fetch_channel(thread_id)
            except discord.HTTPException:
                log.warning("Could not fetch existing YouTube thread %s", thread_id)
                return None
            thread = fetched if isinstance(fetched, discord.Thread) else None
        if thread is not None and thread.archived and not thread.locked:
            # Scheduled streams often outlive the Forum auto-archive window;
            # archived threads reject edits until they are reopened.
            try:
                await thread.edit(archived=False, reason="YouTubeNotice status update")
            except discord.HTTPException:
                log.warning("Could not unarchive YouTube thread %s", thread_id, exc_info=True)
        return thread

    async def rename_thread(self, thread: discord.Thread, item: dict[str, Any]) -> None:
        new_name = thread_name(item)
        if thread.name == new_name:
            return
        try:
            await thread.edit(name=new_name, reason="YouTubeNotice video title update")
        except discord.HTTPException:
            log.exception("Could not rename YouTube thread %s", thread.id)

    async def refresh_starter_message(
        self, thread: discord.Thread, item: dict[str, Any], role_ids: list[int]
    ) -> None:
        """Re-render the starter card while keeping its footer mentions.

        Discord never sends notifications for mentions added by an edit, but the
        mentions must still be parsed so clients can resolve the roles.
        """
        try:
            starter = thread.starter_message or await thread.fetch_message(thread.id)
        except discord.NotFound:
            log.warning("Starter message of YouTube thread %s was deleted; skipping refresh.", thread.id)
            return
        await starter.edit(
            content=None, embeds=[], view=notification_layout(item, role_ids),
            allowed_mentions=PING_ROLES,
        )

    async def sync_thread_tags(
        self, forum: discord.ForumChannel, thread: discord.Thread, item: dict[str, Any]
    ) -> None:
        guild_id = forum.guild.id
        old_channel = self.database().fetchone(
            "SELECT channel_tag_id FROM tracked_channels WHERE guild_id=? AND channel_id=?",
            (guild_id, item["channel_id"]),
        )
        old_config = self.database().fetchone(
            """SELECT short_tag_id, horizontal_tag_id, live_tag_id,
                      premiere_tag_id, archive_tag_id
               FROM guild_config WHERE guild_id=?""",
            (guild_id,),
        )
        managed_tag_ids = {
            row["channel_tag_id"] for row in [old_channel] if row and row["channel_tag_id"]
        }
        if old_config:
            managed_tag_ids.update(
                old_config[key] for key in old_config.keys() if old_config[key] is not None
            )
        target_tags = await self.ensure_forum_tags(
            forum, guild_id, item["channel_id"], item.get("channel_title", "YouTube"),
            item.get("content_type", "horizontal"),
        )
        kept_tags = [tag for tag in thread.applied_tags if tag.id not in managed_tag_ids]
        merged = list({tag.id: tag for tag in [*kept_tags, *target_tags]}.values())
        if [tag.id for tag in thread.applied_tags] == [tag.id for tag in merged[:5]]:
            return
        try:
            await thread.edit(applied_tags=merged[:5])
        except discord.HTTPException:
            log.exception("Status/channel tag update failed for thread %s", thread.id)

    async def update_live_thread(
        self, config: Any, thread_id: int, item: dict[str, Any],
        announce_start: bool = False, webhook_url: str | None = None,
    ) -> bool:
        """Update an existing Forum post: title, starter card, tags, then LIVE-start post."""
        guild = self.bot.get_guild(config["guild_id"])
        if guild is None:
            return False
        thread = await self.fetch_delivery_thread(guild, thread_id)
        if thread is None:
            return False

        role_ids = await self.notification_role_ids(guild, item, config)
        forum = guild.get_channel(config["forum_id"])
        try:
            await self.rename_thread(thread, item)
            if not announce_start:
                # On the LIVE transition the scheduled-slot post is kept as-is and
                # a dedicated LIVE-start post is sent below instead.
                if webhook_url:
                    webhook = discord.Webhook.from_url(webhook_url, client=self.bot)
                    await webhook.edit_message(
                        thread.id,
                        thread=thread,
                        content=None,
                        embeds=[],
                        attachments=[],
                        view=notification_layout(item, role_ids),
                        allowed_mentions=PING_ROLES,
                    )
                else:
                    await self.refresh_starter_message(thread, item, role_ids)
            if isinstance(forum, discord.ForumChannel):
                await self.sync_thread_tags(forum, thread, item)
            if announce_start:
                if webhook_url:
                    webhook = discord.Webhook.from_url(webhook_url, client=self.bot)
                    await webhook.send(
                        thread=thread,
                        view=live_start_layout(item, role_ids),
                        allowed_mentions=PING_ROLES,
                        wait=True,
                    )
                else:
                    await thread.send(
                        view=live_start_layout(item, role_ids),
                        allowed_mentions=PING_ROLES,
                    )
            return True
        except discord.HTTPException as exc:
            log.exception("Failed to update YouTube thread %s", thread_id)
            await self.report_operational_error(
                item.get("channel_id", ""),
                "forum_thread_update",
                f"フォーラム投稿の更新に失敗しました。thread_id={thread_id}, video_id={item.get('video_id')}",
                exception=exc,
            )
            return False
        except Exception as exc:
            log.exception("Unexpected error while updating YouTube thread %s", thread_id)
            await self.report_operational_error(
                item.get("channel_id", ""),
                "forum_thread_update_unexpected",
                f"フォーラム投稿の更新中に予期しないエラーが発生しました。thread_id={thread_id}, video_id={item.get('video_id')}",
                exception=exc,
            )
            return False
    async def notification_role_ids(
        self, guild: discord.Guild, item: dict[str, Any], config: Any
    ) -> list[int]:
        """Resolve mention roles, dropping roles deleted from the guild (shown as unknown-role)."""
        role_ids = resolve_notification_role_ids(item, config)
        missing = [role_id for role_id in role_ids if guild.get_role(role_id) is None]
        if missing:
            log.warning("Configured notification roles not found: guild=%s roles=%s", guild.id, missing)
            await self.report_operational_error(
                item.get("channel_id", ""),
                "notification_role_missing",
                (
                    "設定されている通知ロールがサーバーに存在しないため、メンションから除外しました。"
                    f" role_ids={', '.join(map(str, missing))}\n"
                    "YN!youtubectrl の「通知ロール」で再設定してください。"
                ),
            )
        return [role_id for role_id in role_ids if role_id not in missing]

    @staticmethod
    def stored_item(row: Any) -> dict[str, Any]:
        """Rebuild a notification item from the database without calling the YouTube API."""
        status = row["last_status"]
        return {
            "video_id": row["video_id"],
            "channel_id": row["channel_id"],
            "title": row["title"],
            "channel_title": row["channel_title"],
            "status": status,
            "content_type": "archive" if status == "archive" else row["content_type"] or "horizontal",
            "published_at": row["published_at"],
            "actual_start_time": row["actual_start_time"],
            "actual_end_time": row["actual_end_time"],
            "scheduled_start_time": row["scheduled_start_time"],
            "thumbnail_url": row["thumbnail_url"],
            "category_id": row["category_id"],
        }

    async def refresh_thread_layout(
        self, guild: discord.Guild, config: Any, row: Any
    ) -> str:
        """Re-render one delivered thread with the current layouts. Returns a result key."""
        thread = guild.get_thread(row["thread_id"])
        if thread is None:
            try:
                fetched = await guild.fetch_channel(row["thread_id"])
            except discord.NotFound:
                return "missing"
            thread = fetched if isinstance(fetched, discord.Thread) else None
        if thread is None:
            return "missing"
        if thread.locked:
            return "locked"

        was_archived = thread.archived
        if was_archived:
            await thread.edit(archived=False, reason="YouTubeNotice layout refresh")
        try:
            try:
                starter = await thread.fetch_message(thread.id)
            except discord.NotFound:
                starter = None
            item = self.stored_item(row)
            applied_tags = await self.ensure_forum_tags(
                thread.parent, guild.id, item["channel_id"],
                item.get("channel_title", "YouTube"), item.get("content_type", "horizontal")
            )
            if applied_tags:
                await thread.edit(applied_tags=applied_tags, reason="YouTubeNotice layout/tag refresh")
            if starter is not None:
                legacy = legacy_card_details(starter)
                item["thumbnail_url"] = item["thumbnail_url"] or legacy.get("thumbnail_url")
                item["category_id"] = item["category_id"] or legacy.get("category_id")
                role_ids = await self.notification_role_ids(guild, item, config)
                if row["webhook_url"]:
                    webhook = discord.Webhook.from_url(row["webhook_url"], client=self.bot)
                    await webhook.edit_message(
                        starter.id,
                        thread=thread,
                        content=None,
                        embeds=[],
                        attachments=[],
                        view=notification_layout(item, role_ids),
                        allowed_mentions=PING_ROLES,
                    )
                else:
                    await starter.edit(
                        content=None, embeds=[],
                        view=notification_layout(item, role_ids),
                        allowed_mentions=PING_ROLES,
                    )

            if item["status"] in {"live", "archive"} and self.bot.user is not None:
                live_item = {**item, "status": "live", "content_type": "live"}
                live_view_roles = await self.notification_role_ids(guild, live_item, config)
                webhook = (
                    discord.Webhook.from_url(row["webhook_url"], client=self.bot)
                    if row["webhook_url"] else None
                )
                async for message in thread.history(limit=None, oldest_first=True):
                    is_our_live_start = (
                        message.id != thread.id
                        and is_live_start_message(message)
                        and (
                            message.author.id == webhook.id if webhook
                            else message.author.id == self.bot.user.id
                        )
                    )
                    if is_our_live_start:
                        if webhook:
                            await webhook.edit_message(
                                message.id,
                                thread=thread,
                                content=None,
                                embeds=[],
                                attachments=[],
                                view=live_start_layout(live_item, live_view_roles),
                                allowed_mentions=PING_ROLES,
                            )
                        else:
                            await message.edit(
                                content=None, embeds=[],
                                view=live_start_layout(live_item, live_view_roles),
                                allowed_mentions=PING_ROLES,
                            )
        finally:
            if was_archived:
                try:
                    await thread.edit(archived=True, reason="YouTubeNotice layout refresh")
                except discord.HTTPException:
                    log.warning("Could not re-archive YouTube thread %s", thread.id, exc_info=True)
        return "updated" if starter is not None else "missing"

    async def refresh_guild_layouts(self, guild_id: int) -> tuple[bool, str]:
        """Bring every delivered notification in a guild to the latest layout (no API calls)."""
        guild = self.bot.get_guild(guild_id)
        config = self.database().fetchone(
            """SELECT guild_id, forum_id, live_notify_role_id, video_notify_role_id,
                      all_notify_role_id
               FROM guild_config WHERE guild_id=?""",
            (guild_id,),
        )
        if guild is None or config is None:
            return False, "通知先フォーラムが設定されていません。"
        if self.layout_refresh_lock.locked():
            return False, "表示形式の更新は既に実行中です。完了までお待ちください。"

        async with self.layout_refresh_lock:
            rows = self.database().fetchall(
                """SELECT d.thread_id, d.last_status, d.webhook_url, v.*
                   FROM deliveries d JOIN videos v ON v.video_id=d.video_id
                   WHERE d.guild_id=? ORDER BY d.created_at DESC""",
                (guild_id,),
            )
            results = {"updated": 0, "missing": 0, "locked": 0, "failed": 0}
            for row in rows:
                try:
                    async with self.process_lock:
                        results[await self.refresh_thread_layout(guild, config, row)] += 1
                except discord.HTTPException:
                    log.exception("Layout refresh failed for thread %s", row["thread_id"])
                    results["failed"] += 1
                await asyncio.sleep(0.5)

        message = (
            f"表示形式を更新しました：{results['updated']}件"
            f"（スレッド/投稿なし {results['missing']}件・ロック中 {results['locked']}件・失敗 {results['failed']}件）"
        )
        return results["failed"] == 0, message


    def sender_mismatch_message(self, guild_id: int, requested_sender: str) -> str:
        if requested_sender == "webhook":
            lead = "現在、Botによって投稿されていますがWebhookが新しく追加されています。下記の方法に従い、対応を選んでください。"
        else:
            lead = "現在、Webhookによって投稿されていますがBot送信が選択されています。下記の方法に従い、対応を選んでください。"
        return lead + "\n----\n[プルダウン：選択を変更する／基本形式のみにする]"
    
    def get_sender_mismatches(self, guild_id: int, requested_sender: str) -> list[tuple[str, str]]:
        rows = self.database().fetchall(
            """SELECT d.webhook_url, v.channel_id, COALESCE(tc.channel_title, v.channel_title, v.channel_id) AS channel_title
               FROM deliveries d JOIN videos v ON v.video_id=d.video_id
               LEFT JOIN tracked_channels tc ON tc.guild_id=d.guild_id AND tc.channel_id=v.channel_id
               WHERE d.guild_id=?""", (guild_id,)
        )
        mismatches = []
        for row in rows:
            current_is_webhook = bool(row["webhook_url"])
            if (requested_sender == "webhook" and not current_is_webhook) or (requested_sender == "bot" and current_is_webhook):
                mismatches.append((row["channel_id"], row["channel_title"]))
        return mismatches

    def rebuild_summary(self, preview: dict[str, Any], order: str, sender: str, fallback: str) -> str:
        order_label = {"old": "古い順", "new": "新しい順"}.get(order, order)
        sender_label = "Bot" if sender == "bot" else "Webhook"
        channels = len(preview["items_by_channel"])
        latest = sum(len(items) for items in preview["items_by_channel"].values())
        fallback_label = {
            "abort": "未連携があれば中止",
            "linked": "連携チャンネルのみ送信（未連携はスキップ）",
            "bot_all": "全チャンネルBot送信",
            "fallback_bot": "連携済みWebhook／未連携Bot",
        }.get(fallback, fallback)
        return (
            "【再構築内容の最終確認】\n"
            f"順序：{order_label}\n投稿者：{sender_label}\n"
            f"対象監視チャンネル：{channels}件\n"
            f"再作成予定：最大{latest}件（各チャンネル最新10件）\n"
            f"削除対象として確認した既存投稿：{len(preview['delete_rows'])}件\n"
            f"Webhook未連携時：{fallback_label}\n\n"
            "この操作では既存通知スレッドを削除します。実行ボタンを押すまで削除は行いません。"
        )

    async def preview_guild_rebuild(self, guild_id: int) -> tuple[bool, Any]:
        if not API_KEY:
            return False, "YOUTUBE_API_KEY が設定されていません。"
        guild = self.bot.get_guild(guild_id)
        config = self.database().fetchone(
            """SELECT guild_id, forum_id, live_notify_role_id, video_notify_role_id,
                      all_notify_role_id, short_tag_id, horizontal_tag_id,
                      live_tag_id, premiere_tag_id, archive_tag_id
               FROM guild_config WHERE guild_id=?""", (guild_id,)
        )
        if guild is None or config is None:
            return False, "サーバーまたは通知先設定を確認できません。"
        forum = guild.get_channel(config["forum_id"])
        if not isinstance(forum, discord.ForumChannel):
            try:
                forum = await guild.fetch_channel(config["forum_id"])
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return False, "設定済みの通知先フォーラムを取得できません。"
        if not isinstance(forum, discord.ForumChannel):
            return False, "設定先がForumChannelではありません。"
        me = guild.me
        perms = forum.permissions_for(me) if me else None
        if not perms or not (perms.view_channel and perms.send_messages and perms.send_messages_in_threads and perms.manage_threads and perms.manage_channels):
            return False, "Botにフォーラムの閲覧・投稿・スレッド管理・チャンネル管理権限が不足しています。"
        tracked = self.database().fetchall(
            "SELECT channel_id, channel_title FROM tracked_channels WHERE guild_id=? ORDER BY added_at",
            (guild_id,)
        )
        if not tracked:
            return False, "監視チャンネルが登録されていません。"
        items_by_channel: dict[str, list[dict[str, Any]]] = {}
        unlinked = []
        for tracked_row in tracked:
            channel_id = tracked_row["channel_id"]
            metadata = await self.api_get("channels", {"part": "contentDetails,snippet", "id": channel_id})
            meta_items = (metadata or {}).get("items") or []
            if len(meta_items) != 1 or meta_items[0].get("id") != channel_id:
                return False, f"YouTubeチャンネル情報を検証できませんでした：{tracked_row['channel_title'] or channel_id}"
            meta = meta_items[0]
            playlist_id = (meta.get("contentDetails") or {}).get("relatedPlaylists", {}).get("uploads")
            if not playlist_id:
                return False, f"Uploads Playlistを取得できません：{channel_id}"
            playlist = await self.api_get("playlistItems", {
                "part": "contentDetails,snippet", "playlistId": playlist_id, "maxResults": LATEST_UPLOADS_PER_CHANNEL
            })
            if playlist is None:
                return False, f"最新動画一覧を取得できません：{channel_id}"
            playlist_items = playlist.get("items") or []
            ids = []
            for entry in playlist_items:
                details = entry.get("contentDetails") or {}
                snippet = entry.get("snippet") or {}
                video_id = details.get("videoId")
                if video_id and (not snippet.get("resourceId") or (snippet["resourceId"].get("channelId") in (None, channel_id))):
                    ids.append(video_id)
            videos = await self.fetch_video_batch(ids)
            if videos is None or len(videos) != len(set(ids)):
                return False, f"動画詳細の取得が不完全です：{channel_id}"
            if any(v.get("channel_id") != channel_id or not v.get("video_id") for v in videos):
                return False, f"動画と監視チャンネルのIDが一致しません：{channel_id}"
            # A channel can have fewer than ten uploads; an empty list is valid only when the API explicitly returned no uploads.
            if ids and not videos:
                return False, f"動画情報を検証できません：{channel_id}"
            videos.sort(key=lambda v: v.get("published_at") or "", reverse=True)
            items_by_channel[channel_id] = videos[:LATEST_UPLOADS_PER_CHANNEL]
            mapping = self.database().fetchone(
                "SELECT webhook_url FROM channel_webhooks WHERE guild_id=? AND channel_id=?",
                (guild_id, channel_id)
            )
            webhook_valid = False
            if mapping and mapping["webhook_url"]:
                try:
                    candidate = discord.Webhook.from_url(mapping["webhook_url"], client=self.bot)
                    webhook_info = await candidate.fetch()
                    webhook_valid = (
                        webhook_info.channel_id == forum.id
                        and webhook_info.guild_id == guild_id
                    )
                except (discord.HTTPException, ValueError):
                    log.warning("Webhook preflight validation failed: guild=%s channel=%s", guild_id, channel_id)
            if not webhook_valid:
                unlinked.append((channel_id, tracked_row["channel_title"] or channel_id))
        rows = self.database().fetchall(
            """SELECT d.guild_id, d.video_id, d.thread_id, d.last_status, d.webhook_url,
                      v.channel_id, v.title, v.channel_title, v.status, v.published_at,
                      v.actual_start_time, v.actual_end_time, v.scheduled_start_time,
                      v.content_type, v.thumbnail_url, v.category_id
               FROM deliveries d LEFT JOIN videos v ON v.video_id=d.video_id
               WHERE d.guild_id=?""", (guild_id,)
        )
        delete_rows = []
        for row in rows:
            try:
                thread = guild.get_thread(row["thread_id"]) or await guild.fetch_channel(row["thread_id"])
            except discord.NotFound:
                delete_rows.append(row)
                continue
            except (discord.Forbidden, discord.HTTPException) as exc:
                return False, f"既存投稿の事前確認に失敗しました（thread_id={row['thread_id']}）：{exc}"
            if isinstance(thread, discord.Thread) and thread.parent_id == forum.id:
                delete_rows.append(row)
        return True, {
            "config": config, "forum_id": forum.id, "items_by_channel": items_by_channel,
            "delete_rows": delete_rows, "unlinked_channels": unlinked,
        }

    async def execute_guild_rebuild(
        self, guild_id: int, preview: dict[str, Any], order: str, sender: str, fallback: str
    ) -> tuple[bool, str]:
        if self.layout_refresh_lock.locked():
            return False, "表示形式の更新は既に実行中です。"
        async with self.layout_refresh_lock:
            guild = self.bot.get_guild(guild_id)
            config = self.database().fetchone(
                """SELECT guild_id, forum_id, live_notify_role_id, video_notify_role_id,
                          all_notify_role_id, short_tag_id, horizontal_tag_id,
                          live_tag_id, premiere_tag_id, archive_tag_id
                   FROM guild_config WHERE guild_id=?""", (guild_id,)
            )
            if guild is None or config is None or config["forum_id"] != preview["forum_id"]:
                return False, "設定が事前確認後に変更されたため中止しました。既存投稿は削除していません。"
            if sender == "webhook" and preview["unlinked_channels"] and fallback == "abort":
                return False, "Webhook未連携チャンネルがあるため中止しました。"
            if fallback == "linked":
                skip_channels = {channel_id for channel_id, _ in preview["unlinked_channels"]}
            else:
                skip_channels = set()
            log.info(
                "Starting guild notification rebuild: guild=%s forum=%s order=%s sender=%s delete_candidates=%s latest_items=%s",
                guild_id, preview["forum_id"], order, sender,
                len(preview["delete_rows"]),
                sum(len(items) for items in preview["items_by_channel"].values()),
            )
            deleted = 0
            for row in preview["delete_rows"]:
                thread_id = row["thread_id"]
                try:
                    thread = guild.get_thread(thread_id) or await guild.fetch_channel(thread_id)
                    if not isinstance(thread, discord.Thread) or thread.parent_id != preview["forum_id"]:
                        log.warning(
                            "Skipping delivery outside configured ForumChannel during rebuild: guild=%s thread=%s forum=%s",
                            guild_id, thread_id, preview["forum_id"],
                        )
                        continue
                    await thread.delete(reason="YouTubeNotice notification rebuild")
                    self.database().execute(
                        "DELETE FROM deliveries WHERE guild_id=? AND video_id=? AND thread_id=?",
                        (guild_id, row["video_id"], thread_id),
                    )
                    deleted += 1
                except discord.NotFound:
                    self.database().execute(
                        "DELETE FROM deliveries WHERE guild_id=? AND video_id=? AND thread_id=?",
                        (guild_id, row["video_id"], thread_id),
                    )
                    deleted += 1
                except discord.HTTPException as exc:
                    log.exception("Rebuild deletion stopped: guild=%s thread=%s", guild_id, thread_id)
                    return False, f"削除途中で停止しました。削除済み{deleted}件、未処理以降はDB記録を保持しています。thread_id={thread_id} / {exc}"
            created = 0
            failed = []
            channel_ids = list(preview["items_by_channel"])
            for channel_id in channel_ids:
                items = preview["items_by_channel"][channel_id]
                items = sorted(items, key=lambda v: v.get("published_at") or "", reverse=(order == "old"))
                for item in items:
                    if channel_id in skip_channels:
                        continue
                    # Persist fetched metadata without marking historical uploads as newly eligible.
                    self.database().execute(
                        """INSERT INTO videos(video_id,channel_id,title,channel_title,status,published_at,
                               notification_eligible,updated_at,actual_start_time,actual_end_time,
                               scheduled_start_time,content_type,thumbnail_url,category_id)
                           VALUES(?,?,?,?,?,?,0,?,?,?,?,?,?,?)
                           ON CONFLICT(video_id) DO UPDATE SET
                             title=excluded.title, channel_title=excluded.channel_title,
                             status=excluded.status, published_at=excluded.published_at,
                             actual_start_time=COALESCE(excluded.actual_start_time,videos.actual_start_time),
                             actual_end_time=COALESCE(excluded.actual_end_time,videos.actual_end_time),
                             scheduled_start_time=COALESCE(excluded.scheduled_start_time,videos.scheduled_start_time),
                             content_type=excluded.content_type,
                             thumbnail_url=COALESCE(excluded.thumbnail_url,videos.thumbnail_url),
                             category_id=COALESCE(excluded.category_id,videos.category_id),
                             updated_at=excluded.updated_at""",
                        (item["video_id"], item["channel_id"], item["title"], item["channel_title"],
                         item["status"], item.get("published_at"), utc_now(), item.get("actual_start_time"),
                         item.get("actual_end_time"), item.get("scheduled_start_time"),
                         item.get("content_type"), item.get("thumbnail_url"), item.get("category_id")),
                    )
                    unlinked_ids = {cid for cid, _ in preview["unlinked_channels"]}
                    if sender == "bot" or fallback == "bot_all" or (fallback == "fallback_bot" and channel_id in unlinked_ids):
                        route = "bot"
                    else:
                        route = "webhook"
                    try:
                        async with self.process_lock:
                            ok = await self.create_forum_thread(config, item, sender_override=route)
                        if ok:
                            created += 1
                        else:
                            failed.append(item["video_id"])
                    except Exception:
                        log.exception("Rebuild creation failed: guild=%s video=%s", guild_id, item["video_id"])
                        failed.append(item["video_id"])
                    await asyncio.sleep(0.35)
            log.info(
                "Guild notification rebuild completed: guild=%s order=%s sender=%s deleted=%s created=%s failed=%s",
                guild_id, order, sender, deleted, created, len(failed),
            )
            message = f"再構築を終了しました。削除{deleted}件／新規作成{created}件／作成失敗{len(failed)}件"
            if failed:
                message += "。失敗動画ID：" + ", ".join(failed[:10])
            return not failed, message


    async def test_latest_video(self, guild_id: int, channel_id: str) -> tuple[bool, str]:
        """Fetch one latest upload through YouTube API and run the normal delivery path."""
        if not API_KEY:
            return False, "YOUTUBE_API_KEY が設定されていません。"
        tracked = self.database().fetchone(
            "SELECT 1 FROM tracked_channels WHERE guild_id=? AND channel_id=?",
            (guild_id, channel_id),
        )
        if not tracked:
            return False, "このサーバーで監視しているチャンネルではありません。"

        config = self.database().fetchone(
            "SELECT forum_id FROM guild_config WHERE guild_id=?",
            (guild_id,),
        )
        if not config:
            return False, "通知先フォーラムが設定されていません。"

        playlist_id = await self.get_uploads_playlist(channel_id)
        if not playlist_id:
            return False, "チャンネル情報を取得できませんでした。APIキー・チャンネルID・API制限を確認してください。"

        playlist = await self.api_get(
            "playlistItems",
            {"part": "contentDetails", "playlistId": playlist_id, "maxResults": 1},
        )
        if playlist is None:
            return False, "最新動画一覧の取得に失敗しました。BotログのYouTube APIエラーを確認してください。"
        items = playlist.get("items") or []
        if not items:
            return False, "このチャンネルの公開動画を取得できませんでした。"

        video_id = (items[0].get("contentDetails") or {}).get("videoId")
        if not video_id:
            return False, "最新動画のIDがレスポンスにありませんでした。"

        video = await self.fetch_video(video_id)
        if not video or video.get("channel_id") != channel_id:
            return False, "最新動画の詳細取得に失敗したか、チャンネルIDが一致しません。"

        existing = self.database().fetchone(
            "SELECT thread_id FROM deliveries WHERE guild_id=? AND video_id=?",
            (guild_id, video_id),
        )
        if existing:
            return True, (
                f"API取得成功：**{video['title']}**\n"
                f"この動画は既に通知済みです（スレッドID: `{existing['thread_id']}`）。重複投稿は行いません。"
            )

        await self.process_item(
            video, allow_new_video=True, force_new_video=True, target_guild_id=guild_id
        )
        delivered = self.database().fetchone(
            "SELECT thread_id FROM deliveries WHERE guild_id=? AND video_id=?",
            (guild_id, video_id),
        )
        if delivered:
            return True, (
                f"テスト成功：**{video['title']}**\n"
                "YouTube API取得からDiscordフォーラムへのスレッド作成まで完了しました。"
            )
        return False, (
            f"API取得成功：**{video['title']}**\n"
            "Discordへのスレッド作成に失敗しました。Botログ、フォーラム権限、タグ設定を確認してください。"
        )
    async def add_channel(self, guild_id: int, channel_id: str) -> tuple[bool, str]:
        if not CHANNEL_ID_RE.fullmatch(channel_id):
            return False, "チャンネルIDは UC から始まる24文字で指定してください。"

        self.database().execute(
            "INSERT OR IGNORE INTO tracked_channels(guild_id, channel_id) VALUES(?,?)",
            (guild_id, channel_id),
        )
        # Subscribe immediately after adding; renewal follows the lease granted by the hub.
        subscribed = await self.request_websub(channel_id)
        # Prime channel metadata so the first reconciliation does not need to
        # wait for another cycle to resolve the uploads playlist.
        await self.get_uploads_playlist(channel_id)

        if subscribed:
            return True, "監視対象に追加し、WebSub購読リクエストを送信しました。"
        return True, "監視対象に追加しました。WebSub購読は未完了のため、Callback URLと接続状態を確認してください。"

    async def remove_channel(self, guild_id: int, channel_id: str) -> bool:
        self.database().execute(
            "DELETE FROM tracked_channels WHERE guild_id=? AND channel_id=?",
            (guild_id, channel_id),
        )
        still_used = self.database().fetchone(
            "SELECT 1 FROM tracked_channels WHERE channel_id=? LIMIT 1",
            (channel_id,),
        )
        if not still_used:
            await self.request_websub(channel_id, mode="unsubscribe")
            self.database().execute(
                "DELETE FROM subscriptions WHERE channel_id=?",
                (channel_id,),
            )
        return True

    @tasks.loop(hours=6)
    async def renew_subscriptions(self) -> None:
        if not CALLBACK_URL or not WEBSUB_SECRET:
            log.warning("Skipping WebSub renewal: callback URL or signature secret is missing.")
            return
        rows = self.database().fetchall(
            "SELECT DISTINCT channel_id FROM tracked_channels"
        )
        now = datetime.now(timezone.utc)
        force_all = self._startup_renewal
        self._startup_renewal = False
        for row in rows:
            channel_id = row["channel_id"]
            if force_all:
                await self.request_websub(channel_id)
                await asyncio.sleep(0.25)
                continue
            subscription = self.database().fetchone(
                "SELECT requested_at, lease_seconds, last_result FROM subscriptions WHERE channel_id=?",
                (channel_id,),
            )
            if subscription and subscription["last_result"] == "verified" and subscription["lease_seconds"]:
                try:
                    granted_at = datetime.fromisoformat(subscription["requested_at"])
                    if granted_at.tzinfo is None:
                        granted_at = granted_at.replace(tzinfo=timezone.utc)
                    lease_seconds = int(subscription["lease_seconds"])
                    expires_at = granted_at + timedelta(seconds=lease_seconds)
                    renew_window = timedelta(
                        seconds=min(48 * 3600, max(6 * 3600, int(lease_seconds * 0.2)))
                    )
                    if expires_at - now > renew_window:
                        continue
                except (TypeError, ValueError):
                    log.warning("Invalid stored WebSub lease for %s; renewing.", channel_id)
            await self.request_websub(channel_id)
            await asyncio.sleep(0.25)

    @renew_subscriptions.before_loop
    async def before_renew_subscriptions(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=5)
    async def reconcile_channels(self) -> None:
        if not API_KEY:
            return
        rows = self.database().fetchall(
            "SELECT DISTINCT channel_id FROM tracked_channels ORDER BY channel_id"
        )
        channel_count = max(1, len(rows))
        target_daily_units = max(1000, int(os.getenv("YOUTUBE_DAILY_QUOTA_BUDGET", "8000")))
        interval_minutes = max(
            5, int((1440 * 2 * channel_count + target_daily_units - 1) / target_daily_units)
        )
        if self.reconcile_channels.minutes != interval_minutes:
            self.reconcile_channels.change_interval(minutes=interval_minutes)
        log.info(
            "Starting reconciliation pipeline: channels=%d interval=%dm queue=%d/%d",
            len(rows), interval_minutes, self.websub_queue.qsize(), WEBSUB_QUEUE_LIMIT,
        )
        for row in rows:
            channel_id = row["channel_id"]
            try:
                await self.scan_channel(channel_id)
            except Exception as exc:
                log.exception("Reconciliation failed for channel %s", channel_id)
                await self.report_operational_error(
                    channel_id, "reconciliation",
                    "定期照合処理に失敗しました。",
                    exception=exc,
                )
            await asyncio.sleep(0.3)

    @reconcile_channels.before_loop
    async def before_reconcile_channels(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(YouTubeNotification(bot))
