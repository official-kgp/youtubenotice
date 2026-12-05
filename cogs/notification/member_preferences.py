from __future__ import annotations

import asyncio
import logging

import aiohttp
from typing import Any

import discord
from discord.ext import commands

log = logging.getLogger("youtubenotice.preferences")

CATEGORIES = {
    "dm": ("DM通知", "配信予定・配信開始・通常動画をDMで受け取ります。"),
    "live": ("LIVE・プレミア公開", "配信開始時のみ通知します。"),
    "video": ("横動画・Shorts", "通常公開された横動画・Shortsを通知します。"),
    "all": ("すべての通知", "配信枠の作成・配信開始・通常動画公開を通知します。"),
}
ROLE_COLUMNS = {
    "dm": "dm_notify_role_id",
    "live": "live_notify_role_id",
    "video": "video_notify_role_id",
    "all": "all_notify_role_id",
}


class SimpleNoticeView(discord.ui.LayoutView):
    def __init__(self, text: str):
        super().__init__(timeout=None)
        card = discord.ui.Container()
        card.add_item(discord.ui.TextDisplay(text))
        self.add_item(card)


class PublicPanelButton(discord.ui.Button):
    def __init__(self):
        super().__init__(
            label="通知をカスタマイズする",
            style=discord.ButtonStyle.primary,
            custom_id="yn:member-preferences:open",
        )

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("YouTubeMemberPreferences")
        if cog is None or interaction.guild is None:
            await interaction.response.send_message(
                "このパネルはサーバー内で使用してください。", ephemeral=True
            )
            return
        try:
            channels = cog.db.fetchall(
                """SELECT channel_id, channel_title FROM tracked_channels
                   WHERE guild_id=? ORDER BY channel_title, channel_id""",
                (interaction.guild.id,),
            )
            if not channels:
                await interaction.response.send_message(
                    "現在、通知設定が可能なYouTubeチャンネルはありません。",
                    ephemeral=True,
                )
                return

            view = ChannelSelectView(
                cog, interaction.guild.id, channels, user_id=interaction.user.id
            )
            # Send the ephemeral view as the initial response so the active view
            # instance is registered directly for the interaction message.
            await interaction.response.send_message(view=view, ephemeral=True)
            try:
                view.message = await interaction.original_response()
            except discord.HTTPException:
                log.exception("Could not cache member preference interaction message.")
        except Exception:
            log.exception("Could not open member notification preferences.")
            message = "通知設定を開けませんでした。Botログを確認してください。"
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)


class PublicNotificationPanel(discord.ui.LayoutView):
    def __init__(self):
        super().__init__(timeout=None)
        card = discord.ui.Container()
        card.add_item(discord.ui.TextDisplay("# YouTubeNotice | 通知設定"))
        card.add_item(discord.ui.Separator())
        card.add_item(discord.ui.TextDisplay(
            "登録されているYouTubeチャンネルごとに、受け取りたい通知を設定できます。\n"
            "「通知をカスタマイズする」から編集画面を開いてください。\n"
            "設定画面は本人にのみ表示され、複数メンバーが同時に利用できます。"
        ))
        card.add_item(discord.ui.ActionRow(PublicPanelButton()))
        card.add_item(discord.ui.TextDisplay("-# YouTubeNotice · Member Notification Preferences"))
        self.add_item(card)


class BackToChannelsButton(discord.ui.Button):
    def __init__(self, parent):
        super().__init__(label="チャンネル選択に戻る", style=discord.ButtonStyle.secondary)
        self.owner_view = parent

    async def callback(self, interaction: discord.Interaction):
        await self.owner_view.back_to_channels(interaction)


class FinishPreferenceButton(discord.ui.Button):
    def __init__(self, parent):
        super().__init__(label="終了する", style=discord.ButtonStyle.primary)
        self.owner_view = parent

    async def callback(self, interaction: discord.Interaction):
        await self.owner_view.finish(interaction)


class ChannelSelect(discord.ui.Select):
    def __init__(self, parent: "ChannelSelectView"):
        self.owner_view = parent
        page = parent.channels[parent.offset:parent.offset + 25]
        options = [
            discord.SelectOption(
                label=(row["channel_title"] or row["channel_id"])[:100],
                value=row["channel_id"],
                description=row["channel_id"][:100],
            )
            for row in page
        ]
        super().__init__(
            placeholder="YouTubeチャンネルを選択",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        view = CategorySelectView(
            self.owner_view.cog, self.owner_view.guild_id,
            self.owner_view.user_id, self.values[0],
        )
        view.message = interaction.message
        await interaction.response.edit_message(view=view)


class ChannelPageButton(discord.ui.Button):
    def __init__(self, parent: "ChannelSelectView", offset: int, label: str):
        super().__init__(label=label, style=discord.ButtonStyle.secondary)
        self.owner_view = parent
        self.offset = offset

    async def callback(self, interaction: discord.Interaction):
        view = ChannelSelectView(
            self.owner_view.cog, self.owner_view.guild_id,
            self.owner_view.channels, self.offset, user_id=self.owner_view.user_id,
        )
        view.message = interaction.message
        await interaction.response.edit_message(view=view)


class MemberPreferenceView(discord.ui.LayoutView):
    def __init__(self, guild_id: int, user_id: int, timeout: float = 300):
        super().__init__(timeout=timeout)
        self.guild_id = guild_id
        self.user_id = user_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild is None or interaction.guild.id != self.guild_id:
            await interaction.response.send_message(
                "この設定画面は元のサーバー内で使用してください。", ephemeral=True
            )
            return False
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "この通知設定画面を操作できるのは、開いた本人だけです。",
                ephemeral=True,
            )
            return False
        return True

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        log.error(
            "Member notification panel interaction failed.",
            exc_info=(type(error), error, error.__traceback__),
        )
        message = "通知設定の処理中にエラーが発生しました。パネルを開き直してください。"
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)


class ChannelSelectView(MemberPreferenceView):
    def __init__(
        self, cog, guild_id: int, channels: list[Any], offset: int = 0,
        *, user_id: int,
    ):
        super().__init__(guild_id=guild_id, user_id=user_id, timeout=300)
        self.cog = cog
        self.channels = channels
        self.offset = offset
        self.message = None
        card = discord.ui.Container()
        card.add_item(discord.ui.TextDisplay("## YouTube通知設定\n### チャンネル選択"))
        card.add_item(discord.ui.TextDisplay("設定を変更するYouTubeチャンネルを選択してください。"))
        card.add_item(discord.ui.ActionRow(ChannelSelect(self)))
        if len(channels) > 25:
            buttons = []
            if offset > 0:
                buttons.append(ChannelPageButton(self, max(0, offset - 25), "前へ"))
            if offset + 25 < len(channels):
                buttons.append(ChannelPageButton(self, offset + 25, "次へ"))
            if buttons:
                card.add_item(discord.ui.ActionRow(*buttons))
            card.add_item(discord.ui.TextDisplay(
                f"-# {offset + 1}〜{min(offset + 25, len(channels))} / {len(channels)}チャンネル"
            ))
        self.add_item(card)

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(view=PublicNotificationPanel())
            except discord.HTTPException:
                pass


class PreferenceCategorySelect(discord.ui.Select):
    def __init__(self, parent: "CategorySelectView"):
        self.owner_view = parent
        options = [
            discord.SelectOption(label=label, value=key, description=description)
            for key, (label, description) in CATEGORIES.items()
        ]
        super().__init__(
            placeholder="変更する通知カテゴリを選択",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        view = PreferenceEditorView(
            self.owner_view.cog, self.owner_view.guild_id,
            interaction.user.id, self.owner_view.channel_id, self.values[0],
        )
        view.message = interaction.message
        await interaction.response.edit_message(view=view)


class CategorySelectView(MemberPreferenceView):
    def __init__(self, cog, guild_id: int, user_id: int, channel_id: str):
        super().__init__(guild_id=guild_id, user_id=user_id, timeout=300)
        self.cog = cog
        self.channel_id = channel_id
        self.message = None
        card = discord.ui.Container()
        card.add_item(discord.ui.TextDisplay("### 通知カテゴリ"))
        card.add_item(discord.ui.TextDisplay(
            "変更したいカテゴリを選択してください。各カテゴリは個別に有効・無効を設定できます。"
        ))
        card.add_item(discord.ui.ActionRow(PreferenceCategorySelect(self)))
        card.add_item(discord.ui.ActionRow(BackToChannelsButton(self)))
        self.add_item(card)

    async def back_to_channels(self, interaction: discord.Interaction):
        rows = self.cog.db.fetchall(
            """SELECT channel_id, channel_title FROM tracked_channels
               WHERE guild_id=? ORDER BY channel_title, channel_id""",
            (self.guild_id,),
        )
        view = ChannelSelectView(
            self.cog, self.guild_id, rows, user_id=self.user_id
        )
        view.message = interaction.message
        await interaction.response.edit_message(view=view)

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(view=PublicNotificationPanel())
            except discord.HTTPException:
                pass


class PreferenceToggleButton(discord.ui.Button):
    def __init__(self, parent: "PreferenceEditorView", enabled: bool):
        super().__init__(
            label="通知をOFFにする" if enabled else "通知をONにする",
            style=discord.ButtonStyle.danger if enabled else discord.ButtonStyle.success,
        )
        self.owner_view = parent

    async def callback(self, interaction: discord.Interaction):
        await self.owner_view.toggle(interaction)


class PreferenceEditorView(MemberPreferenceView):
    def __init__(
        self, cog, guild_id: int, user_id: int, channel_id: str,
        category: str, notice: str | None = None,
    ):
        super().__init__(guild_id=guild_id, user_id=user_id, timeout=300)
        self.cog = cog
        self.channel_id = channel_id
        self.category = category
        self.message = None
        row = self._get_row()
        column = "all_notifications" if category == "all" else category
        enabled = bool(row[column]) if row else False
        channel = cog.db.fetchone(
            "SELECT channel_title FROM tracked_channels WHERE guild_id=? AND channel_id=?",
            (guild_id, channel_id),
        )
        channel_title = channel["channel_title"] if channel else channel_id
        label, description = CATEGORIES[category]
        card = discord.ui.Container()
        card.add_item(discord.ui.TextDisplay(f"### {label}"))
        card.add_item(discord.ui.TextDisplay(
            f"**対象チャンネル：** {channel_title}\n{description}\n\n"
            f"**現在の設定：** {'有効' if enabled else '無効'}"
            + (f"\n\n{notice}" if notice else "")
        ))
        card.add_item(discord.ui.ActionRow(PreferenceToggleButton(self, enabled)))
        card.add_item(discord.ui.ActionRow(
            BackToChannelsButton(self),
            FinishPreferenceButton(self),
        ))
        self.add_item(card)

    def _get_row(self):
        return self.cog.db.fetchone(
            """SELECT dm, live, video, all_notifications
               FROM user_notification_preferences
               WHERE guild_id=? AND user_id=? AND channel_id=?""",
            (self.guild_id, self.user_id, self.channel_id),
        )

    async def toggle(self, interaction: discord.Interaction):
        column = "all_notifications" if self.category == "all" else self.category
        row = self._get_row()
        current = bool(row[column]) if row else False
        new_value = 0 if current else 1
        self.cog.db.execute(
            f"""INSERT INTO user_notification_preferences
                (guild_id,user_id,channel_id,{column},updated_at)
                VALUES(?,?,?,?,CURRENT_TIMESTAMP)
                ON CONFLICT(guild_id,user_id,channel_id) DO UPDATE SET
                {column}=excluded.{column}, updated_at=CURRENT_TIMESTAMP""",
            (self.guild_id, self.user_id, self.channel_id, new_value),
        )
        role_ok, role_message = await self.cog.sync_category_role(
            interaction.guild, interaction.user, self.category, bool(new_value)
        )
        notice = f"設定を{'有効' if new_value else '無効'}にしました。"
        if not role_ok:
            notice += f"\n{role_message}"
        view = PreferenceEditorView(
            self.cog, self.guild_id, self.user_id, self.channel_id,
            self.category, notice=notice,
        )
        view.message = interaction.message
        await interaction.response.edit_message(view=view)

    async def back_to_channels(self, interaction: discord.Interaction):
        rows = self.cog.db.fetchall(
            """SELECT channel_id, channel_title FROM tracked_channels
               WHERE guild_id=? ORDER BY channel_title, channel_id""",
            (self.guild_id,),
        )
        view = ChannelSelectView(
            self.cog, self.guild_id, rows, user_id=self.user_id
        )
        view.message = interaction.message
        await interaction.response.edit_message(view=view)

    async def finish(self, interaction: discord.Interaction):
        await interaction.response.edit_message(view=SimpleNoticeView(
            "通知設定を終了しました。設定内容は保存されています。"
        ))

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(view=PublicNotificationPanel())
            except discord.HTTPException:
                pass


class YouTubeMemberPreferences(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @property
    def db(self):
        db = getattr(self.bot, "youtube_db", None)
        if db is None:
            raise RuntimeError("Notification database is not ready.")
        return db

    async def cog_load(self):
        self.bot.add_view(PublicNotificationPanel())

    async def sync_category_role(
        self, guild: discord.Guild | None, user: discord.abc.User,
        category: str, enabled: bool,
    ) -> tuple[bool, str]:
        if guild is None:
            return False, "サーバー情報を取得できませんでした。"
        config = self.db.fetchone(
            f"SELECT {ROLE_COLUMNS[category]} AS role_id FROM guild_config WHERE guild_id=?",
            (guild.id,),
        )
        role_id = config["role_id"] if config else None
        if not role_id:
            return False, "対応する通知ロールが未設定のため、ロール同期は行われていません。"
        role = guild.get_role(role_id)
        if role is None:
            return False, "設定された通知ロールが見つかりません。"
        preference_column = "all_notifications" if category == "all" else category
        preference = self.db.fetchone(
            f"""SELECT MAX({preference_column}) AS enabled
                FROM user_notification_preferences WHERE guild_id=? AND user_id=?""",
            (guild.id, user.id),
        )
        should_have_role = bool(preference["enabled"]) if preference else bool(enabled)
        member = user if isinstance(user, discord.Member) else guild.get_member(user.id)
        if member is None:
            try:
                member = await guild.fetch_member(user.id)
            except discord.HTTPException:
                return False, "メンバー情報を取得できませんでした。"
        try:
            if should_have_role and role not in member.roles:
                await member.add_roles(role, reason="YouTubeNotice notification preference enabled")
            elif not should_have_role and role in member.roles:
                await member.remove_roles(role, reason="YouTubeNotice notification preference disabled")
            return True, "通知ロールを同期しました。"
        except discord.Forbidden:
            return False, "Botのロール管理権限、またはBotのロール位置を確認してください。"
        except discord.HTTPException:
            log.exception("Could not sync notification role.")
            return False, "通知ロールの同期に失敗しました。"

    async def dispatch_dm(self, guild_id: int, item: dict[str, Any], event_kind: str):
        """Send one DM per user/video/event, without touching Forum delivery history."""
        if event_kind not in {"upcoming", "live", "video"}:
            return
        rows = self.db.fetchall(
            """SELECT user_id, dm, live, video, all_notifications
               FROM user_notification_preferences WHERE guild_id=? AND channel_id=?""",
            (guild_id, item["channel_id"]),
        )
        from cogs.notification.core import notification_layout

        for row in rows:
            enabled = (
                bool(row["dm"]) or bool(row["all_notifications"])
                or (event_kind == "live" and bool(row["live"]))
                or (event_kind == "video" and bool(row["video"]))
            )
            if not enabled:
                continue
            exists = self.db.fetchone(
                """SELECT 1 FROM user_notification_deliveries
                   WHERE guild_id=? AND user_id=? AND video_id=? AND event_kind=?""",
                (guild_id, row["user_id"], item["video_id"], event_kind),
            )
            if exists:
                continue
            try:
                user = self.bot.get_user(row["user_id"]) or await self.bot.fetch_user(row["user_id"])
                await user.send(
                    view=notification_layout(item, user_id=row["user_id"])
                )
                self.db.execute(
                    """INSERT OR IGNORE INTO user_notification_deliveries
                       (guild_id,user_id,video_id,event_kind,created_at)
                       VALUES(?,?,?,?,CURRENT_TIMESTAMP)""",
                    (guild_id, row["user_id"], item["video_id"], event_kind),
                )
            except discord.Forbidden:
                log.info("DM is closed for user %s.", row["user_id"])
            except discord.HTTPException:
                log.exception("Could not send notification DM to user %s.", row["user_id"])
            except (aiohttp.ClientError, asyncio.TimeoutError):
                # A temporary network/DNS failure for one DM must not abort
                # the remaining notifications or the Forum delivery pipeline.
                log.exception("Network error while sending notification DM to user %s.", row["user_id"])

    async def publish_panel(self, guild: discord.Guild, target_channel: discord.abc.Messageable | None = None) -> tuple[bool, str]:
        """Create or update the public member preference panel."""
        existing = self.db.fetchone(
            """SELECT member_panel_channel_id, member_panel_message_id
               FROM guild_config WHERE guild_id=?""",
            (guild.id,),
        )
        if not existing:
            return False, "先に YN!youtubectrl で通知先フォーラムを設定してください。"

        old_channel = None
        old_message = None
        if existing["member_panel_channel_id"] and existing["member_panel_message_id"]:
            old_channel = guild.get_channel(existing["member_panel_channel_id"])
            if old_channel:
                try:
                    old_message = await old_channel.fetch_message(existing["member_panel_message_id"])
                except discord.NotFound:
                    old_message = None
                except discord.HTTPException:
                    log.exception("Could not fetch existing member panel.")
                    return False, "既存パネルを確認できませんでした。Botの権限を確認してください。"

        channel = target_channel or old_channel
        if channel is None or not hasattr(channel, "send"):
            return False, "送信先チャンネルを選択してください。"

        if old_message and old_channel and old_channel.id == channel.id:
            try:
                await old_message.edit(view=PublicNotificationPanel())
                return True, f"既存の通知設定パネルを更新しました（{channel.mention}）。"
            except discord.HTTPException:
                log.exception("Could not update existing member panel.")
                return False, "既存パネルの更新に失敗しました。Botの権限を確認してください。"

        try:
            message = await channel.send(view=PublicNotificationPanel())
        except discord.HTTPException as exc:
            log.exception("Could not publish member preference panel.")
            return False, f"通知設定パネルを送信できませんでした（Discord API {exc.status}）。Botの送信権限とチャンネル種別を確認してください。"

        self.db.execute(
            """UPDATE guild_config SET member_panel_channel_id=?, member_panel_message_id=?,
               updated_at=CURRENT_TIMESTAMP WHERE guild_id=?""",
            (message.channel.id, message.id, guild.id),
        )
        if old_message and old_channel and old_channel.id != channel.id:
            try:
                await old_message.delete()
            except discord.HTTPException:
                log.warning("Could not delete moved member panel message %s", old_message.id)
        return True, f"通知設定パネルを {message.channel.mention} に設置しました。"

    @commands.command(name="youtubepanel")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def youtubepanel(self, ctx: commands.Context):
        ok, message = await self.publish_panel(ctx.guild, ctx.channel)
        await ctx.reply(("✅ " if ok else "❌ ") + message, mention_author=False)


async def setup(bot: commands.Bot):
    await bot.add_cog(YouTubeMemberPreferences(bot))
