"""Discord Components V2 (LayoutView) builders for YouTube notifications."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import discord

VIDEO_CATEGORIES = {
    "1": "映画とアニメ", "2": "自動車と乗り物", "10": "音楽",
    "15": "ペットと動物", "17": "スポーツ", "19": "旅行とイベント",
    "20": "ゲーム", "22": "ブログ", "23": "コメディ",
    "24": "エンターテイメント", "25": "ニュースと政治",
    "26": "ハウツーとスタイル", "27": "教育", "28": "科学と技術",
    "29": "非営利団体と社会活動",
}
STATUS_LABELS = {
    "live": "LIVE",
    "upcoming": "配信予定",
    "archive": "アーカイブ",
}
STATUS_ICONS = {
    "upcoming": "<:Video_Schedule:1587487176193605733>",
    "live": "<:Live_Streaming:1587487103313248306>",
    "archive": "<:Archive_Streaming:1587487135751995554>",
}
SHORT_ICON = "<:Youtube_Shorts:1587487064973381652>"
VIDEO_ICON = "<:Youtube_Video:1587487030907117718>"
LIVE_START_MESSAGE = "🔴 **ライブ配信が開始されました！**"

# Mentions are only parsed on the message that should ping members.
PING_ROLES = discord.AllowedMentions(roles=True, users=False, everyone=False)
NO_PINGS = discord.AllowedMentions.none()


def youtube_timestamp(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return f"<t:{int(parsed.timestamp())}:F>"
    except (TypeError, ValueError, OverflowError):
        return None


def watch_url(item: dict[str, Any]) -> str:
    return f"https://www.youtube.com/watch?v={item['video_id']}"


def thread_name(item: dict[str, Any]) -> str:
    """Forum thread names are plain text, so Markdown must not be escaped."""
    name = " ".join((item.get("title") or "").split())[:100].strip()
    return name or f"YouTube {item['video_id']}"


def resolve_notification_role_ids(item: dict[str, Any], config: Any) -> list[int]:
    """Return the all-notification role followed by the role matching this event."""
    role_ids = [config["all_notify_role_id"]]
    status = item.get("status")
    if status == "live":
        role_ids.append(config["live_notify_role_id"])
    elif status == "video" and item.get("content_type") in {"horizontal", "short"}:
        role_ids.append(config["video_notify_role_id"])
    return list(dict.fromkeys(role_id for role_id in role_ids if role_id))


def _separator(large: bool = False) -> discord.ui.Separator:
    spacing = discord.SeparatorSpacing.large if large else discord.SeparatorSpacing.small
    return discord.ui.Separator(visible=True, spacing=spacing)


def _watch_button(item: dict[str, Any], label: str) -> discord.ui.ActionRow:
    return discord.ui.ActionRow(
        discord.ui.Button(label=label, style=discord.ButtonStyle.link, url=watch_url(item))
    )


def _add_mention_footer(
    container: discord.ui.Container,
    role_ids: list[int] | None,
    user_id: int | None,
) -> None:
    """Append role/user mentions as the very last component of the card."""
    mentions = [f"<@&{role_id}>" for role_id in (role_ids or []) if role_id]
    if user_id:
        mentions.append(f"<@{user_id}>")
    if mentions:
        container.add_item(_separator())
        container.add_item(discord.ui.TextDisplay(" ".join(mentions)))


def _wrap(container: discord.ui.Container) -> discord.ui.LayoutView:
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(container)
    return view


def _title_icon(status: str, content_type: str) -> str:
    if status in STATUS_ICONS:
        return STATUS_ICONS[status]
    return SHORT_ICON if content_type == "short" else VIDEO_ICON


def notification_layout(
    item: dict[str, Any],
    role_ids: list[int] | None = None,
    *,
    user_id: int | None = None,
) -> discord.ui.LayoutView:
    """Full notification card used as the Forum starter post and for DMs."""
    status = item.get("status", "video")
    content_type = item.get("content_type", "horizontal")
    stream_date = (
        youtube_timestamp(item.get("actual_start_time")) if status == "live"
        else youtube_timestamp(item.get("published_at")) if status == "video"
        else None
    )
    scheduled_date = (
        youtube_timestamp(item.get("scheduled_start_time")) if status == "upcoming" else None
    )
    category = VIDEO_CATEGORIES.get(str(item.get("category_id") or ""), "未分類")
    title = discord.utils.escape_markdown(item.get("title") or "タイトル未取得")[:240]
    channel = discord.utils.escape_markdown(item.get("channel_title") or "YouTube")[:100]
    thumbnail = item.get("thumbnail_url") or f"https://i.ytimg.com/vi/{item['video_id']}/hqdefault.jpg"

    info = [f"ステータス：{STATUS_LABELS.get(status, '公開')}"]
    if stream_date:
        info.append(f"配信日：{stream_date}")
    if scheduled_date:
        info.append(f"配信予定日：{scheduled_date}")
    info.append(f"ジャンル：{category}")

    footer_date = stream_date or scheduled_date
    footer = f"-# YouTubeNotice ｜ {footer_date}" if footer_date else "-# YouTubeNotice"

    container = discord.ui.Container(accent_colour=discord.Colour.red())
    container.add_item(discord.ui.TextDisplay(f"-# {channel}"))
    container.add_item(_separator())
    container.add_item(discord.ui.TextDisplay(f"## {_title_icon(status, content_type)} ｜ {title}"))
    container.add_item(_separator(large=True))
    container.add_item(discord.ui.TextDisplay("\n".join(info)))
    container.add_item(_separator(large=True))
    container.add_item(discord.ui.MediaGallery(
        discord.MediaGalleryItem(thumbnail, description="YouTube thumbnail")
    ))
    container.add_item(_separator(large=True))
    container.add_item(_watch_button(item, "YouTubeを開く"))
    container.add_item(_separator())
    container.add_item(discord.ui.TextDisplay(footer))
    _add_mention_footer(container, role_ids, user_id)
    return _wrap(container)


def live_start_layout(
    item: dict[str, Any],
    role_ids: list[int] | None = None,
) -> discord.ui.LayoutView:
    """Compact LIVE-start post: message, watch button and mentions at the bottom."""
    container = discord.ui.Container(accent_colour=discord.Colour.red())
    container.add_item(discord.ui.TextDisplay(LIVE_START_MESSAGE))
    container.add_item(_watch_button(item, "YouTube Liveで視聴する"))
    _add_mention_footer(container, role_ids, None)
    return _wrap(container)


def _iter_components(components: list[Any]):
    for component in components:
        yield component
        yield from _iter_components(getattr(component, "children", None) or [])


def legacy_card_details(message: discord.Message) -> dict[str, Any]:
    """Recover API-only fields (genre, thumbnail) from an already posted card."""
    details: dict[str, Any] = {}
    category_ids = {name: category_id for category_id, name in VIDEO_CATEGORIES.items()}
    for component in _iter_components(list(message.components)):
        if isinstance(component, discord.components.TextDisplay):
            for line in component.content.splitlines():
                if line.startswith("ジャンル："):
                    category_id = category_ids.get(line.removeprefix("ジャンル：").strip())
                    if category_id:
                        details["category_id"] = category_id
        elif isinstance(component, discord.components.MediaGalleryComponent) and component.items:
            details["thumbnail_url"] = component.items[0].media.url
    return details


def is_live_start_message(message: discord.Message) -> bool:
    """True for LIVE-start posts of any past format (plain text or LayoutView)."""
    texts = [message.content or ""]
    texts += [
        component.content
        for component in _iter_components(list(message.components))
        if isinstance(component, discord.components.TextDisplay)
    ]
    return any("開始されました" in text for text in texts)
