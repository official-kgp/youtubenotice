from __future__ import annotations

import discord
from discord.ext import commands

from cogs.common.layouts import live_start_layout, notification_layout


TEST_TYPES = {
    "live": ("LIVE", "live", "live"),
    "premiere": ("プレミア公開", "upcoming", "premiere"),
    "horizontal": ("横動画", "video", "horizontal"),
    "short": ("Shorts", "video", "short"),
    "live_start": ("LIVE開始メッセージ", "upcoming", "premiere"),
}


class TestNoticeView(discord.ui.LayoutView):
    def __init__(self, text: str):
        super().__init__(timeout=None)
        card = discord.ui.Container()
        card.add_item(discord.ui.TextDisplay(text))
        self.add_item(card)


class TestForumSelect(discord.ui.ChannelSelect):
    def __init__(self, cog):
        super().__init__(
            channel_types=[discord.ChannelType.forum],
            placeholder="テスト投稿先フォーラムを選択",
            min_values=1,
            max_values=1,
        )
        self.cog = cog

    async def callback(self, interaction: discord.Interaction):
        if not await self.cog.bot.is_owner(interaction.user):
            await interaction.response.send_message("この操作はBot Owner専用です。", ephemeral=True)
            return
        selected = self.values[0]
        forum_id = getattr(selected, "id", None)
        forum = interaction.guild.get_channel(forum_id) if forum_id else None
        if forum is None and forum_id:
            try:
                forum = await interaction.guild.fetch_channel(forum_id)
            except discord.NotFound:
                forum = None
            except discord.Forbidden:
                await interaction.response.send_message(
                    "選択されたチャンネルを確認する権限がありません。", ephemeral=True
                )
                return
            except discord.HTTPException:
                await interaction.response.send_message(
                    "チャンネル情報の取得に失敗しました。もう一度お試しください。", ephemeral=True
                )
                return
        if forum is None or forum.type != discord.ChannelType.forum:
            await interaction.response.send_message(
                "選択結果をフォーラムとして確認できませんでした。別のフォーラムを選択してください。",
                ephemeral=True,
            )
            return
        self.cog.db.execute(
            """INSERT INTO admin_test_config(guild_id,forum_id) VALUES(?,?)
               ON CONFLICT(guild_id) DO UPDATE SET
               forum_id=excluded.forum_id, updated_at=CURRENT_TIMESTAMP""",
            (interaction.guild.id, forum.id),
        )
        await interaction.response.edit_message(
            view=TestTypeView(self.cog, forum.id)
        )


class TestTypeSelect(discord.ui.Select):
    def __init__(self, cog, forum_id: int):
        self.cog = cog
        self.forum_id = forum_id
        options = [
            discord.SelectOption(label=label, value=key, description=f"{label}通知のサンプルを投稿")
            for key, (label, *_rest) in TEST_TYPES.items()
        ]
        super().__init__(
            placeholder="テストする通知タイプを選択",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        if not await self.cog.bot.is_owner(interaction.user):
            await interaction.response.send_message("この操作はBot Owner専用です。", ephemeral=True)
            return
        forum = interaction.guild.get_channel(self.forum_id)
        if forum is None:
            try:
                forum = await interaction.guild.fetch_channel(self.forum_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                forum = None
        if not isinstance(forum, discord.ForumChannel):
            await interaction.response.edit_message(
                view=TestNoticeView("保存されたテスト先が見つからないか、フォーラムではありません。YN!youtubetestを再実行してください。")
            )
            return
        await interaction.response.edit_message(
            view=TestRouteView(self.cog, interaction.guild.id, forum.id, self.values[0])
        )


class TestRouteSelect(discord.ui.Select):
    def __init__(self, cog, guild_id: int, forum_id: int, test_key: str):
        self.cog = cog
        self.guild_id = guild_id
        self.forum_id = forum_id
        self.test_key = test_key
        rows = cog.db.fetchall(
            """SELECT cw.channel_id, cw.webhook_name, tc.channel_title
               FROM channel_webhooks cw
               LEFT JOIN tracked_channels tc
                 ON tc.guild_id=cw.guild_id AND tc.channel_id=cw.channel_id
               WHERE cw.guild_id=?
               ORDER BY tc.channel_title, cw.channel_id""",
            (guild_id,),
        )
        options = [
            discord.SelectOption(
                label="Bot名義で送信",
                value="bot",
                description="従来のBot送信経路でテストします。",
                emoji="🤖",
            )
        ]
        for row in rows[:24]:
            title = row["channel_title"] or row["channel_id"]
            webhook_name = row["webhook_name"] or "Webhook"
            options.append(discord.SelectOption(
                label=f"{title} / {webhook_name}"[:100],
                value=row["channel_id"],
                description=f"YouTube channel: {row['channel_id']}"[:100],
                emoji="🔗",
            ))
        super().__init__(
            placeholder="送信元（Bot / Webhook）を選択",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        if not await self.cog.bot.is_owner(interaction.user):
            await interaction.response.send_message("この操作はBot Owner専用です。", ephemeral=True)
            return
        await interaction.response.defer()
        await self.cog.send_test(
            interaction, self.guild_id, self.forum_id, self.test_key, self.values[0]
        )


class TestRouteView(discord.ui.LayoutView):
    def __init__(self, cog, guild_id: int, forum_id: int, test_key: str):
        super().__init__(timeout=180)
        label = TEST_TYPES[test_key][0]
        rows = cog.db.fetchall(
            "SELECT COUNT(*) AS total FROM channel_webhooks WHERE guild_id=?",
            (guild_id,),
        )
        count = rows[0]["total"] if rows else 0
        card = discord.ui.Container()
        card.add_item(discord.ui.TextDisplay("### テスト送信元の選択"))
        card.add_item(discord.ui.TextDisplay(
            f"テスト内容：**{label}**\n"
            f"テスト先フォーラム：<#{forum_id}>\n"
            "Bot名義、または登録済みWebhookを選択してください。\n"
            "Webhookは、選択したテスト先フォーラムに紐付いている必要があります。"
        ))
        if count == 0:
            card.add_item(discord.ui.TextDisplay(
                "このサーバーにはWebhook連携がありません。Bot名義でのテストのみ選択できます。"
            ))
        card.add_item(discord.ui.ActionRow(
            TestRouteSelect(cog, guild_id, forum_id, test_key)
        ))
        self.add_item(card)


class TestForumView(discord.ui.LayoutView):
    def __init__(self, cog):
        super().__init__(timeout=180)
        card = discord.ui.Container()
        card.add_item(discord.ui.TextDisplay("### テスト投稿先の初期設定"))
        card.add_item(discord.ui.TextDisplay(
            "初回のみ、テスト通知を投稿するフォーラムを選択してください。\n"
            "選択したフォーラムIDはサーバーごとに保存され、次回以降は通知タイプの選択だけになります。"
        ))
        card.add_item(discord.ui.ActionRow(TestForumSelect(cog)))
        self.add_item(card)


class TestTypeView(discord.ui.LayoutView):
    def __init__(self, cog, forum_id: int):
        super().__init__(timeout=180)
        card = discord.ui.Container()
        card.add_item(discord.ui.TextDisplay("### 通知タイプのテスト"))
        card.add_item(discord.ui.TextDisplay(
            f"テスト先フォーラム：<#{forum_id}>\n"
            "投稿するサンプル通知を選択してください。実際のYouTube APIや通知履歴には触れません。"
        ))
        card.add_item(discord.ui.ActionRow(TestTypeSelect(cog, forum_id)))
        self.add_item(card)


class YouTubeOwnerTest(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @property
    def db(self):
        db = getattr(self.bot, "youtube_db", None)
        if db is None:
            raise RuntimeError("Notification database is not ready.")
        return db

    async def send_test(
        self, interaction: discord.Interaction, guild_id: int,
        forum_id: int, test_key: str, route: str,
    ):
        forum = interaction.guild.get_channel(forum_id)
        if forum is None:
            try:
                forum = await interaction.guild.fetch_channel(forum_id)
            except discord.HTTPException:
                forum = None
        if not isinstance(forum, discord.ForumChannel):
            await interaction.edit_original_response(
                view=TestNoticeView("❌ テスト先フォーラムを取得できませんでした。")
            )
            return

        label, status, content_type = TEST_TYPES[test_key]
        webhook = None
        channel_title = "YouTubeNotice Test Channel"
        if route != "bot":
            mapping = self.db.fetchone(
                """SELECT cw.webhook_url, cw.webhook_name, cw.channel_id, tc.channel_title
                   FROM channel_webhooks cw
                   LEFT JOIN tracked_channels tc
                     ON tc.guild_id=cw.guild_id AND tc.channel_id=cw.channel_id
                   WHERE cw.guild_id=? AND cw.channel_id=?""",
                (guild_id, route),
            )
            if mapping is None:
                await interaction.edit_original_response(
                    view=TestNoticeView("❌ 選択したWebhook連携が見つかりません。設定パネルから再登録してください。")
                )
                return
            try:
                webhook = discord.Webhook.from_url(mapping["webhook_url"], client=self.bot)
                webhook_info = await webhook.fetch()
            except (ValueError, discord.HTTPException, discord.Forbidden):
                await interaction.edit_original_response(
                    view=TestNoticeView("❌ Webhookを取得できませんでした。Webhookが有効か確認してください。")
                )
                return
            if webhook_info.channel_id != forum.id:
                await interaction.edit_original_response(
                    view=TestNoticeView(
                        "❌ 選択したWebhookの送信先とテスト先フォーラムが異なります。"
                        "Webhook連携先と同じフォーラムをテスト先に設定してください。"
                    )
                )
                return
            channel_title = mapping["channel_title"] or mapping["channel_id"]

        item = {
            "video_id": "TEST0000001",
            "channel_id": route if route != "bot" else "UC0000000000000000000000",
            "title": f"YouTubeNotice {label} 通知テスト",
            "channel_title": channel_title,
            "status": status,
            "content_type": content_type,
            "published_at": "2026-01-01T12:00:00Z",
            "actual_start_time": "2026-01-01T12:00:00Z" if status == "live" else None,
            "scheduled_start_time": "2026-01-02T12:00:00Z" if status == "upcoming" else None,
            "category_id": "20",
            "thumbnail_url": "https://placehold.co/1280x720/png",
        }
        try:
            if webhook is not None:
                sent_message = await webhook.send(
                    thread_name=f"[TEST] {label} 通知",
                    view=notification_layout(item),
                    wait=True,
                )
                thread_id = sent_message.channel.id
                if test_key == "live_start":
                    await webhook.send(
                        thread=thread_id,
                        view=live_start_layout({
                            **item, "status": "live", "content_type": "live"
                        }),
                        wait=True,
                    )
                route_label = f"Webhook「{mapping['webhook_name'] or '名称未設定'}」"
            else:
                thread, _starter = await forum.create_thread(
                    name=f"[TEST] {label} 通知",
                    view=notification_layout(item),
                    reason=f"YouTubeNotice owner-only {label} UI test",
                )
                if test_key == "live_start":
                    await thread.send(
                        view=live_start_layout({
                            **item, "status": "live", "content_type": "live"
                        })
                    )
                route_label = "Bot名義"

            result = f"✅ **{label}** のテスト通知を {forum.mention} に投稿しました。"
            result += f"\n送信元：{route_label}"
            result += "\nYouTube API、通常の通知処理、通知履歴は使用していません。"
            await interaction.edit_original_response(view=TestNoticeView(result))
        except discord.Forbidden:
            await interaction.edit_original_response(view=TestNoticeView(
                "❌ 投稿できませんでした。WebhookまたはBotのフォーラム投稿権限を確認してください。"
            ))
        except (discord.HTTPException, AttributeError):
            await interaction.edit_original_response(view=TestNoticeView(
                "❌ Discordへの投稿に失敗しました。Webhookの送信先・権限・Botログを確認してください。"
            ))

    @commands.command(name="youtubetest")
    @commands.guild_only()
    async def youtubetest(self, ctx: commands.Context):
        if not await self.bot.is_owner(ctx.author):
            await ctx.reply("このコマンドはBot Owner専用です。", mention_author=False)
            return
        config = self.db.fetchone(
            "SELECT forum_id FROM admin_test_config WHERE guild_id=?",
            (ctx.guild.id,),
        )
        if config:
            forum = ctx.guild.get_channel(config["forum_id"])
            if isinstance(forum, discord.ForumChannel):
                await ctx.send(view=TestTypeView(self, forum.id))
                return
        await ctx.send(view=TestForumView(self))


async def setup(bot: commands.Bot):
    await bot.add_cog(YouTubeOwnerTest(bot))
