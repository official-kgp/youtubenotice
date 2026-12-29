from __future__ import annotations

import logging
from typing import Literal

import discord
from discord.ext import commands

log = logging.getLogger("youtubenotice.rebirth")

TAG_COLUMNS = (
    "upcoming_tag_id", "live_tag_id", "video_tag_id", "short_tag_id",
    "horizontal_tag_id", "premiere_tag_id", "archive_tag_id",
)


class RebirthButton(discord.ui.Button):
    def __init__(self, owner, callback_name: str, **kwargs):
        super().__init__(**kwargs)
        self.owner = owner
        self.callback_name = callback_name

    async def callback(self, interaction: discord.Interaction):
        await getattr(self.owner, self.callback_name)(interaction)


class RebirthView(discord.ui.LayoutView):
    def __init__(self, cog, guild_id: int, owner_id: int, mode: Literal["all", "forum"], guild_name: str, phase: int = 1):
        super().__init__(timeout=180)
        self.cog, self.guild_id, self.owner_id = cog, guild_id, owner_id
        self.mode, self.phase = mode, phase
        self.guild_name = guild_name
        title = "ギルド設定の全初期化" if mode == "all" else "フォーラムのみ再構築"
        box = discord.ui.Container(accent_colour=discord.Colour.red())
        if phase == 1:
            box.add_item(discord.ui.TextDisplay(f"## ⚠️ {title}"))
            box.add_item(discord.ui.TextDisplay(
                f"**対象サーバー：** {discord.utils.escape_markdown(self.guild_name)}\n**操作：** {title}"
            ))
            box.add_item(discord.ui.Separator())
            if mode == "all":
                desc = (
                    "• 設定フォーラムを削除し、同じ名前・カテゴリ・権限で新規作成\n"
                    "• 監視チャンネル、ロールID、タグID、Webhook連携、通知設定を削除\n"
                    "• 古いフォーラム投稿の配信記録を削除\n"
                    "• 他サーバーと共有するYouTube動画・チャンネルキャッシュは維持"
                )
            else:
                desc = (
                    "• フォーラムを同じ名前・カテゴリ・権限・基本設定で新規作成\n"
                    "• タグ名・絵文字を引き継ぎ、新しいタグIDを保存\n"
                    "• 監視チャンネルのタグIDと設定タグIDを更新\n"
                    "• Webhookを新フォーラムに作り直して連携情報を更新\n"
                    "• 旧スレッドIDを含む配信記録のみ削除"
                )
            box.add_item(discord.ui.TextDisplay(desc))
            box.add_item(discord.ui.TextDisplay("**第1確認：** 内容を確認して「次へ」を押してください。"))
            box.add_item(discord.ui.ActionRow(
                RebirthButton(self, "next_step", label="次へ", style=discord.ButtonStyle.danger, custom_id=f"rebirth:{mode}:next"),
                RebirthButton(self, "cancel", label="キャンセル", style=discord.ButtonStyle.secondary, custom_id=f"rebirth:{mode}:cancel"),
            ))
        else:
            box.add_item(discord.ui.TextDisplay("## ⛔ 最終確認"))
            box.add_item(discord.ui.Separator())
            box.add_item(discord.ui.TextDisplay(
                f"**{title}を実行します。**\nこの操作は元に戻せません。"
                "\n**第2確認：** 実行する場合のみ「実行を確定」を押してください。"
            ))
            box.add_item(discord.ui.ActionRow(
                RebirthButton(self, "execute", label="実行を確定", style=discord.ButtonStyle.danger, custom_id=f"rebirth:{mode}:execute"),
                RebirthButton(self, "cancel", label="キャンセル", style=discord.ButtonStyle.secondary, custom_id=f"rebirth:{mode}:cancel2"),
            ))
        self.add_item(box)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if (
            interaction.guild is None or interaction.guild.id != self.guild_id
            or interaction.user.id != self.owner_id
            or interaction.guild.owner_id != interaction.user.id
        ):
            await interaction.response.send_message("実行を開始したサーバーオーナー本人のみ操作できます。", ephemeral=True)
            return False
        return True

    async def next_step(self, interaction: discord.Interaction):
        await interaction.response.edit_message(view=RebirthView(self.cog, self.guild_id, self.owner_id, self.mode, self.guild_name, 2))

    async def cancel(self, interaction: discord.Interaction):
        await interaction.response.edit_message(view=None)
        await interaction.followup.send("キャンセルしました。設定は変更されていません。", ephemeral=True)

    async def execute(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            result = await self.cog.perform_rebirth(interaction.guild, self.mode)
        except Exception:
            log.exception("Rebirth failed for guild %s (%s)", self.guild_id, self.mode)
            result = "❌ 処理中にエラーが発生しました。Botログとフォーラムの状態を確認してください。"
        await interaction.followup.send(result, ephemeral=True)
        try:
            await interaction.message.edit(view=None)
        except discord.HTTPException:
            pass
        self.stop()

    async def on_timeout(self):
        for container in self.children:
            if isinstance(container, discord.ui.Container):
                for row in container.children:
                    if isinstance(row, discord.ui.ActionRow):
                        for child in row.children:
                            child.disabled = True


class Rebirth(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @property
    def db(self):
        db = getattr(self.bot, "youtube_db", None)
        if db is None:
            raise RuntimeError("YouTube database is not ready.")
        return db

    async def start(self, ctx: commands.Context, mode: Literal["all", "forum"]):
        guild = ctx.guild
        if guild is None:
            return
        if ctx.author.id != guild.owner_id:
            await ctx.reply(
                "❌ このコマンドを実行できるのは**サーバーオーナー本人のみ**です。"
                "Botオーナー権限・サーバー管理権限では代用できません。",
                mention_author=False,
            )
            return
        if self.bot.get_cog("YouTubeNotification") is None:
            await ctx.reply("❌ 通知コアが起動していません。", mention_author=False)
            return
        try:
            # Components V2 messages cannot include legacy content or embeds.
            # Put all visible text in the LayoutView's TextDisplay components.
            await ctx.send(
                view=RebirthView(self, guild.id, ctx.author.id, mode, guild.name)
            )
        except Exception:
            log.exception(
                "Could not send rebirth confirmation view (guild=%s, mode=%s)",
                guild.id,
                mode,
            )
            await ctx.reply(
                "❌ 確認画面の送信に失敗しました。Botログを確認してください。",
                mention_author=False,
            )

    async def replace_forum(self, guild: discord.Guild, keep_tags: bool, keep_webhooks: bool):
        cfg = self.db.fetchone("SELECT forum_id FROM guild_config WHERE guild_id=?", (guild.id,))
        if cfg is None:
            raise RuntimeError("通知先フォーラムが設定されていません。")
        old = guild.get_channel(cfg["forum_id"])
        if old is None:
            old = await guild.fetch_channel(cfg["forum_id"])
        if not isinstance(old, discord.ForumChannel):
            raise RuntimeError("設定済み通知先がフォーラムチャンネルではありません。")

        me = guild.me
        if me is None or not me.guild_permissions.manage_channels:
            raise RuntimeError("Botに「チャンネルの管理」権限がありません。")
        hooks = self.db.fetchall(
            "SELECT channel_id, webhook_name FROM channel_webhooks WHERE guild_id=?", (guild.id,)
        ) if keep_webhooks else []
        if hooks and not me.guild_permissions.manage_webhooks:
            raise RuntimeError("Webhookを再作成するため、Botに「Webhookの管理」権限が必要です。")

        old_tags = list(old.available_tags)
        tag_templates = [
            discord.ForumTag(name=t.name, emoji=t.emoji, moderated=t.moderated)
            for t in old_tags
        ] if keep_tags else []
        old_id, old_name, old_position = old.id, old.name, old.position
        staging_name = (old_name[:82] + "・再構築中")[:100]
        replacement = None
        try:
            forum_kwargs = {
                "name": staging_name,
                "category": old.category,
                "overwrites": old.overwrites,
                "topic": old.topic,
                "position": old_position,
                "nsfw": old.nsfw,
                "slowmode_delay": old.slowmode_delay,
                "default_auto_archive_duration": old.default_auto_archive_duration,
                "default_thread_slowmode_delay": old.default_thread_slowmode_delay,
                "available_tags": tag_templates,
                "default_layout": old.default_layout,
                "reason": "YouTubeNotice rebirth",
            }

            # discord.py does not accept None for this argument. A ForumChannel
            # without a configured default reaction returns None, so omit it.
            default_reaction_emoji = old.default_reaction_emoji
            if isinstance(default_reaction_emoji, (discord.Emoji, discord.PartialEmoji, str)):
                forum_kwargs["default_reaction_emoji"] = default_reaction_emoji
            elif default_reaction_emoji is not None:
                log.warning(
                    "Unsupported default_reaction_emoji type %s for Forum %s; omitting it",
                    type(default_reaction_emoji).__name__,
                    old.id,
                )

            replacement = await guild.create_forum(**forum_kwargs)

            id_map = {}
            if keep_tags:
                new_tags = list(replacement.available_tags)
                if len(old_tags) != len(new_tags):
                    raise RuntimeError("タグの引き継ぎ数が一致しません。旧フォーラムは維持されています。")
                for before, after in zip(old_tags, new_tags):
                    if before.name != after.name or str(before.emoji or "") != str(after.emoji or ""):
                        raise RuntimeError("タグの照合に失敗しました。旧フォーラムは維持されています。")
                    id_map[before.id] = after.id

            new_hooks = []
            if keep_webhooks:
                for row in hooks:
                    hook = await replacement.create_webhook(
                        name=(row["webhook_name"] or "YouTubeNotice")[:80],
                        reason="YouTubeNotice forum rebirth",
                    )
                    new_hooks.append((guild.id, row["channel_id"], hook.id, hook.name, hook.url))

            await old.delete(reason="YouTubeNotice forum rebirth")
            rename_warning = ""
            try:
                await replacement.edit(name=old_name, position=old_position, reason="Restore Forum name and position")
            except discord.HTTPException:
                rename_warning = "（フォーラム名の復元に失敗したため、一時名称です）"

            con = self.db.connection
            try:
                con.execute("BEGIN")
                con.execute(
                    "UPDATE guild_config SET forum_id=?, updated_at=CURRENT_TIMESTAMP WHERE guild_id=?",
                    (replacement.id, guild.id),
                )
                if keep_tags:
                    for column in TAG_COLUMNS:
                        row = con.execute(f"SELECT {column} FROM guild_config WHERE guild_id=?", (guild.id,)).fetchone()
                        if row and row[0] in id_map:
                            con.execute(f"UPDATE guild_config SET {column}=? WHERE guild_id=?", (id_map[row[0]], guild.id))
                    rows = con.execute(
                        "SELECT channel_id, channel_tag_id FROM tracked_channels WHERE guild_id=?", (guild.id,)
                    ).fetchall()
                    for row in rows:
                        new_tag_id = id_map.get(row["channel_tag_id"]) if row["channel_tag_id"] else None
                        con.execute(
                            "UPDATE tracked_channels SET channel_tag_id=? WHERE guild_id=? AND channel_id=?",
                            (new_tag_id, guild.id, row["channel_id"]),
                        )
                    for gid, channel_id, hook_id, hook_name, hook_url in new_hooks:
                        con.execute(
                            """UPDATE channel_webhooks SET webhook_id=?, webhook_name=?, webhook_url=?,
                               updated_at=CURRENT_TIMESTAMP WHERE guild_id=? AND channel_id=?""",
                            (hook_id, hook_name, hook_url, gid, channel_id),
                        )
                con.execute("DELETE FROM deliveries WHERE guild_id=?", (guild.id,))
                if keep_tags:
                    con.execute(
                        "UPDATE admin_test_config SET forum_id=? WHERE guild_id=? AND forum_id=?",
                        (replacement.id, guild.id, old_id),
                    )
                else:
                    for table in (
                        "tracked_channels", "channel_webhooks", "user_notification_preferences",
                        "user_notification_deliveries", "admin_test_config", "error_report_state", "guild_config",
                    ):
                        con.execute(f"DELETE FROM {table} WHERE guild_id=?", (guild.id,))
                con.commit()
            except Exception:
                con.rollback()
                raise
            return replacement, old_id, rename_warning
        except Exception:
            if replacement is not None and guild.get_channel(old_id) is not None:
                try:
                    await replacement.delete(reason="YouTubeNotice rebirth aborted")
                except discord.HTTPException:
                    log.exception("Could not remove staging Forum %s", replacement.id)
            raise

    async def perform_rebirth(self, guild: discord.Guild, mode: Literal["all", "forum"]) -> str:
        core = self.bot.get_cog("YouTubeNotification")
        if core is None:
            return "❌ 通知コアが起動していません。"

        if mode == "forum":
            forum, old_id, warning = await self.replace_forum(guild, True, True)
            return (
                "✅ フォーラムを再構築しました。\n"
                f"旧ID：{old_id} → 新ID：{forum.id}\n"
                "タグID・監視チャンネルのタグID・Webhook連携を更新し、旧投稿の配信記録を削除しました。"
                + warning
            )

        channels = self.db.fetchall("SELECT channel_id FROM tracked_channels WHERE guild_id=?", (guild.id,))
        config = self.db.fetchone("SELECT forum_id FROM guild_config WHERE guild_id=?", (guild.id,))
        forum = None
        old_id = None
        if config:
            forum, old_id, _ = await self.replace_forum(guild, False, False)
        else:
            # Even if the configured Forum was already removed manually, clear
            # every guild-scoped record requested by the all mode.
            con = self.db.connection
            con.execute("BEGIN")
            try:
                for table in (
                    "deliveries", "tracked_channels", "channel_webhooks",
                    "user_notification_preferences", "user_notification_deliveries",
                    "admin_test_config", "error_report_state", "guild_config",
                ):
                    con.execute(f"DELETE FROM {table} WHERE guild_id=?", (guild.id,))
                con.commit()
            except Exception:
                con.rollback()
                raise

        # Keep global cache and subscriptions needed by other guilds.
        for row in channels:
            channel_id = row["channel_id"]
            if not self.db.fetchone("SELECT 1 FROM tracked_channels WHERE channel_id=? LIMIT 1", (channel_id,)):
                try:
                    await core.request_websub(channel_id, "unsubscribe")
                except Exception:
                    log.exception("WebSub unsubscribe failed for channel %s", channel_id)

        result = "✅ このサーバーのYouTubeNotice保存情報を初期化しました。"
        if forum:
            result += f"\n旧フォーラムID：{old_id} → 新フォーラムID：{forum.id}"
        else:
            result += "\n通知先フォーラムが未設定のため、フォーラムの再作成は行っていません。"
        result += "\n監視チャンネル・ロールID・タグID・Webhook連携・通知設定を削除しました。"
        result += "\n他サーバーと共有するYouTube動画・チャンネルキャッシュは維持しています。"
        return result

    @commands.group(name="rebirth", invoke_without_command=True)
    @commands.guild_only()
    async def rebirth(self, ctx: commands.Context):
        # Fallback dispatch: also handles environments where Cog command
        # registration did not attach nested subcommands as expected.
        parts = (ctx.message.content or "").strip().split()
        action = parts[1].lower() if len(parts) >= 2 else ""
        if action in {"all", "forum"}:
            await self.start(ctx, action)
            return
        await ctx.reply(
            "使用方法：YN!rebirth all（全初期化） / YN!rebirth forum（フォーラムのみ再構築）",
            mention_author=False,
        )

    @rebirth.command(name="all")
    async def rebirth_all(self, ctx: commands.Context):
        await self.start(ctx, "all")

    @rebirth.command(name="forum")
    async def rebirth_forum(self, ctx: commands.Context):
        await self.start(ctx, "forum")


async def setup(bot: commands.Bot):
    await bot.add_cog(Rebirth(bot))
