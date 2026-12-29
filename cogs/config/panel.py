from __future__ import annotations

import asyncio
import logging
import re

import discord
from discord.ext import commands

log = logging.getLogger("youtubenotice.config")
CLEAR_VALUES = {"解除", "off", "none", "clear", "未設定"}
ROLE_FIELDS = {
    "dm_notify_role_id": "DM通知ロール",
    "live_notify_role_id": "LIVE・プレミア公開ロール",
    "video_notify_role_id": "横動画・Shortsロール",
    "all_notify_role_id": "全通知ロール",
}
TAG_FIELDS = {
    "short_tag_id": "Shortsタグ",
    "horizontal_tag_id": "横動画タグ",
    "live_tag_id": "LIVEタグ",
    "premiere_tag_id": "プレミア公開タグ",
}
ID_FIELDS = {
    "forum_id": "通知先フォーラム",
    "dm_notify_role_id": "DM通知ロール",
    "live_notify_role_id": "LIVE・プレミア公開ロール",
    "video_notify_role_id": "横動画・Shortsロール",
    "all_notify_role_id": "全通知ロール",
    "error_log_channel_id": "エラーログ送信先",
    "short_tag_id": "Shortsタグ",
    "horizontal_tag_id": "横動画タグ",
    "live_tag_id": "LIVEタグ",
    "premiere_tag_id": "プレミア公開タグ",
}


def snowflake(value: str) -> int | None:
    match = re.search(r"\d{15,22}", value or "")
    return int(match.group(0)) if match else None


def is_clear(value: str) -> bool:
    return value.strip().lower() in CLEAR_VALUES


def display_id(value: int | None, kind: str) -> str:
    if not value:
        return "未設定"
    if kind == "role":
        return f"<@&{value}>"
    if kind == "channel":
        return f"<#{value}>"
    return str(value)


def is_config_admin(interaction: discord.Interaction, guild_id: int) -> bool:
    """Allow guild_id=0 for persistent views restored without a guild binding."""
    guild = interaction.guild
    return bool(
        guild
        and guild_id in (0, guild.id)
        and interaction.user.guild_permissions.manage_guild
    )


class ConfigFieldButton(discord.ui.Button):
    def __init__(self, cog, guild_id: int, field: str):
        current = cog.get_config_value(guild_id, field)
        super().__init__(label="変更する" if current else "設定する",
                         style=discord.ButtonStyle.primary,
                         custom_id=f"yn:config:field:{field}")
        self.cog, self.guild_id, self.field = cog, guild_id, field

    async def callback(self, interaction: discord.Interaction):
        if not is_config_admin(interaction, self.guild_id):
            await interaction.response.send_message("サーバー管理権限が必要です。", ephemeral=True)
            return
        await interaction.response.defer()
        try:
            await self.cog.run_config_input(interaction, self.field, refresh_detail=True)
        except Exception:
            log.exception("Config input interaction failed for field %s.", self.field)
            await interaction.followup.send("❌ 設定処理中にエラーが発生しました。Botログを確認してください。")


class ConfigBackButton(discord.ui.Button):
    def __init__(self, cog, guild_id: int):
        super().__init__(label="戻る", style=discord.ButtonStyle.secondary, custom_id="yn:config:back")
        self.cog, self.guild_id = cog, guild_id

    async def callback(self, interaction: discord.Interaction):
        if not is_config_admin(interaction, self.guild_id):
            await interaction.response.send_message("サーバー管理権限が必要です。", ephemeral=True)
            return
        await interaction.response.edit_message(
            view=YouTubeConfigPanel(self.cog, interaction.guild.id)
        )


class ConfigCategorySelect(discord.ui.Select):
    def __init__(self, cog, guild_id: int):
        self.cog, self.guild_id = cog, guild_id
        options = [
            discord.SelectOption(label="通知先フォーラム", value="forum", emoji="📌"),
            discord.SelectOption(label="通知ロール", value="roles", emoji="🔔"),
            discord.SelectOption(label="フォーラムタグ", value="tags", emoji="🏷️"),
            discord.SelectOption(label="エラーログ送信先", value="errorlog", emoji="🧾"),
            discord.SelectOption(label="メンバー向け通知パネル", value="memberpanel", emoji="📨"),
            discord.SelectOption(label="監視チャンネル", value="channels", emoji="📺"),
            discord.SelectOption(label="Webhook連携", value="webhooks", emoji="🔗"),
            discord.SelectOption(
                label="通知の表示形式を最新に更新", value="refresh_layout", emoji="🔄",
                description="通知の順序・投稿者・表示形式を更新します",
            ),
        ]
        super().__init__(placeholder="変更する設定カテゴリーを選択してください",
                         options=options, min_values=1, max_values=1,
                         custom_id="yn:config:category")

    async def callback(self, interaction: discord.Interaction):
        if not is_config_admin(interaction, self.guild_id):
            await interaction.response.send_message("サーバー管理権限が必要です。", ephemeral=True)
            return
        if self.values[0] == "refresh_layout":
            await self.cog.run_layout_refresh(interaction)
            return
        await interaction.response.edit_message(
            view=make_config_detail_view(self.cog, interaction.guild.id, self.values[0])
        )


def make_config_detail_view(cog, guild_id: int, category: str):
    cfg = cog.db.fetchone(
        """SELECT forum_id, error_log_channel_id,
                  dm_notify_role_id, live_notify_role_id, video_notify_role_id,
                  all_notify_role_id, short_tag_id, horizontal_tag_id,
                  live_tag_id, premiere_tag_id, member_panel_channel_id,
                  member_panel_message_id
           FROM guild_config WHERE guild_id=?""", (guild_id,)
    )
    channels = cog.db.fetchall(
        "SELECT channel_id, channel_title FROM tracked_channels WHERE guild_id=? ORDER BY channel_title, channel_id",
        (guild_id,)
    )

    def current(field, kind):
        return display_id(cfg[field] if cfg else None, kind)

    titles = {
        "forum": "通知先フォーラム│Config",
        "roles": "通知ロール│Config",
        "tags": "フォーラムタグ│Config",
        "errorlog": "エラーログ送信先│Config",
        "memberpanel": "メンバー向け通知パネル│Config",
        "channels": "監視チャンネル│Config",
        "webhooks": "Webhook連携│Config",
    }
    view = discord.ui.LayoutView(timeout=None)
    card = discord.ui.Container()
    card.add_item(discord.ui.TextDisplay("## " + titles[category]))
    card.add_item(discord.ui.Separator())

    if category == "forum":
        card.add_item(discord.ui.TextDisplay(
            "通知を投稿するフォーラムチャンネルを設定します。\n\n"
            + "**通知先フォーラム：** " + current("forum_id", "channel")
        ))
        card.add_item(discord.ui.ActionRow(ConfigFieldButton(cog, guild_id, "forum_id")))
    elif category == "roles":
        card.add_item(discord.ui.TextDisplay("通知カテゴリーごとのロールを設定します。"))
        for field, label in [
            ("dm_notify_role_id", "DM"),
            ("live_notify_role_id", "LIVE・プレミア公開"),
            ("video_notify_role_id", "横動画・Shorts"),
            ("all_notify_role_id", "全通知"),
        ]:
            card.add_item(discord.ui.Separator(spacing=discord.SeparatorSpacing.small))
            card.add_item(discord.ui.TextDisplay("**" + label + "ロール：** " + current(field, "role")))
            card.add_item(discord.ui.ActionRow(ConfigFieldButton(cog, guild_id, field)))
    elif category == "tags":
        card.add_item(discord.ui.TextDisplay(
            "フォーラムタグのIDを変更できます。\n各ジャンルの設定又は変更ボタンを押して編集してください。"
        ))
        for field, label in [
            ("short_tag_id", "Shortsタグ"),
            ("horizontal_tag_id", "横動画タグ"),
            ("live_tag_id", "LIVEタグ"),
            ("premiere_tag_id", "プレミア公開タグ"),
        ]:
            card.add_item(discord.ui.Separator(spacing=discord.SeparatorSpacing.small))
            card.add_item(discord.ui.TextDisplay("**" + label + "：** " + current(field, "tag")))
            card.add_item(discord.ui.ActionRow(ConfigFieldButton(cog, guild_id, field)))
    elif category == "errorlog":
        card.add_item(discord.ui.TextDisplay(
            "エラー通知を送信するテキストチャンネルを設定します。\n\n"
            + "**エラーログ送信先：** " + current("error_log_channel_id", "channel")
        ))
        card.add_item(discord.ui.ActionRow(ConfigFieldButton(cog, guild_id, "error_log_channel_id")))
    elif category == "memberpanel":
        stored = cfg["member_panel_channel_id"] if cfg else None
        selected = cog._member_panel_targets.get(guild_id, stored)
        selected_text = ("<#" + str(selected) + ">") if selected else "未選択"
        stored_text = ("<#" + str(stored) + ">") if stored else "未設置"
        card.add_item(discord.ui.TextDisplay(
            "通知設定パネルを送信するチャンネルを選択してください。\n\n"
            + "**現在の設置先：** " + stored_text + "\n**送信先選択：** " + selected_text
        ))
        card.add_item(discord.ui.ActionRow(MemberPanelTargetSelect(cog, guild_id, selected)))
        card.add_item(discord.ui.ActionRow(PublishMemberPanelButton(cog)))
    elif category == "webhooks":
        webhook_rows = cog.db.fetchall(
            """SELECT cw.channel_id, cw.webhook_id, cw.webhook_name, tc.channel_title
               FROM channel_webhooks cw
               LEFT JOIN tracked_channels tc
                 ON tc.guild_id=cw.guild_id AND tc.channel_id=cw.channel_id
               WHERE cw.guild_id=?
               ORDER BY tc.channel_title, cw.channel_id""",
            (guild_id,),
        )
        lines = [
            "• " + (row["channel_title"] or row["channel_id"])
            + " → " + (row["webhook_name"] or "Webhook")
            + " (ID: " + str(row["webhook_id"]) + ")"
            for row in webhook_rows[:15]
        ] or ["未設定"]
        if len(webhook_rows) > 15:
            lines.append("ほか " + str(len(webhook_rows) - 15) + " 件")
        card.add_item(discord.ui.TextDisplay(
            "監視対象YouTubeチャンネルごとに、通知を送信するWebhookを紐付けます。\n"
            "Webhookの送信先は、上で設定した通知先フォーラムである必要があります。\n\n"
            + "**現在の連携：** " + str(len(webhook_rows)) + "件\n"
            + "\n".join(lines)
            + "\n\nWebhook URLは認証情報です。入力はBotとのDMで行い、画面には表示しません。"
        ))
        card.add_item(discord.ui.ActionRow(ConfigWebhookOperationSelect(cog)))
    elif category == "channels":
        lines = [
            "• " + (row["channel_title"] or row["channel_id"]) + " (" + row["channel_id"] + ")"
            for row in channels[:20]
        ] or ["未登録"]
        if len(channels) > 20:
            lines.append("ほか " + str(len(channels) - 20) + " チャンネル")
        card.add_item(discord.ui.TextDisplay(
            "**監視チャンネル：** " + str(len(channels)) + "件\n" + "\n".join(lines)
        ))
        card.add_item(discord.ui.ActionRow(ConfigOperationSelect(cog)))
    card.add_item(discord.ui.Separator())
    card.add_item(discord.ui.ActionRow(ConfigBackButton(cog, guild_id)))
    view.add_item(card)
    return view


class MemberPanelTargetSelect(discord.ui.ChannelSelect):
    def __init__(self, cog, guild_id: int, selected_channel_id: int | None = None):
        self.cog = cog
        self.guild_id = guild_id
        super().__init__(
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            placeholder="通知設定パネルの送信先チャンネルを選択",
            min_values=1, max_values=1, custom_id="yn:config:memberpanel:target",
        )
        if selected_channel_id:
            self.default_values = [discord.SelectDefaultValue(
                id=selected_channel_id, type=discord.SelectDefaultValueType.channel
            )]

    async def callback(self, interaction: discord.Interaction):
        if not is_config_admin(interaction, self.guild_id):
            await interaction.response.send_message("サーバー管理権限が必要です。", ephemeral=True)
            return
        target = self.values[0]
        guild_id = interaction.guild.id
        if target.guild.id != guild_id or not isinstance(target, (discord.TextChannel, discord.NewsChannel)):
            await interaction.response.send_message("テキストチャンネルまたはアナウンスチャンネルを選択してください。", ephemeral=True)
            return
        self.cog._member_panel_targets[guild_id] = target.id
        await interaction.response.edit_message(
            view=make_config_detail_view(self.cog, guild_id, "memberpanel")
        )


class PublishMemberPanelButton(discord.ui.Button):
    def __init__(self, cog):
        super().__init__(label="通知設定パネルを送信・更新", style=discord.ButtonStyle.success,
                         custom_id="yn:config:memberpanel:publish")
        self.cog = cog

    async def callback(self, interaction: discord.Interaction):
        if not interaction.guild or not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message("サーバー管理権限が必要です。", ephemeral=True)
            return
        await interaction.response.defer()
        channel_id = self.cog._member_panel_targets.get(interaction.guild.id)
        target = interaction.guild.get_channel(channel_id) if channel_id else None
        if target is None and channel_id:
            try:
                target = await interaction.guild.fetch_channel(channel_id)
            except discord.HTTPException:
                log.exception("Could not resolve selected member panel destination %s.", channel_id)
                await interaction.followup.send("送信先を取得できませんでした。もう一度チャンネルを選択してください。")
                return
        if channel_id and not isinstance(target, (discord.TextChannel, discord.NewsChannel)):
            await interaction.followup.send("送信先を取得できませんでした。もう一度チャンネルを選択してください。")
            return
        member_cog = self.cog.bot.get_cog("YouTubeMemberPreferences")
        if member_cog is None:
            await interaction.followup.send("メンバー通知機能が読み込まれていません。")
            return
        # With no in-memory selection, publish_panel reuses the saved destination.
        # This keeps the persistent config panel functional after a bot restart.
        ok, result = await member_cog.publish_panel(interaction.guild, target)
        if ok:
            await interaction.message.edit(
                view=make_config_detail_view(self.cog, interaction.guild.id, "memberpanel")
            )
        await interaction.followup.send(("✅ " if ok else "❌ ") + result)


class ConfigOperationSelect(discord.ui.Select):
    def __init__(self, cog):
        self.cog = cog
        options = [
            discord.SelectOption(label="YouTubeチャンネルを追加", value="add", emoji="➕"),
            discord.SelectOption(label="YouTubeチャンネルを削除", value="remove", emoji="➖"),
            discord.SelectOption(label="最新動画でテスト通知", value="test", emoji="🧪"),
        ]
        super().__init__(placeholder="その他の操作を選択してください", min_values=1, max_values=1,
                         options=options, custom_id="yn:config:operation")

    async def callback(self, interaction: discord.Interaction):
        if not interaction.guild or not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message("サーバー管理権限が必要です。", ephemeral=True)
            return
        action = self.values[0]
        await interaction.response.defer()
        try:
            if action in {"add", "remove", "test"}:
                await self.cog.run_channel_operation(interaction, action)
                return
        except Exception:
            log.exception("Config operation failed: %s", action)
            await interaction.followup.send("❌ 操作中にエラーが発生しました。Botログを確認してください。")
            return


class ConfigWebhookOperationSelect(discord.ui.Select):
    def __init__(self, cog):
        self.cog = cog
        super().__init__(
            placeholder="Webhook連携の操作を選択",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(label="Webhookを設定・変更", value="set", emoji="🔗"),
                discord.SelectOption(label="Webhook連携を解除", value="remove", emoji="🗑️"),
            ],
            custom_id="yn:config:webhook:operation",
        )

    async def callback(self, interaction: discord.Interaction):
        if not is_config_admin(interaction, 0):
            await interaction.response.send_message("サーバー管理権限が必要です。", ephemeral=True)
            return
        await interaction.response.defer()
        try:
            await self.cog.run_webhook_operation(interaction, self.values[0])
        except Exception:
            log.exception("Webhook configuration operation failed.")
            await interaction.followup.send(
                "❌ Webhook連携の処理中にエラーが発生しました。Botログを確認してください。"
            )


class YouTubeConfigPanel(discord.ui.LayoutView):
    def __init__(self, cog, guild_id: int):
        super().__init__(timeout=None)
        self.cog, self.guild_id = cog, guild_id
        cfg = cog.db.fetchone(
            """SELECT forum_id, all_notify_role_id FROM guild_config WHERE guild_id=?""",
            (guild_id,),
        )
        channels = cog.db.fetchone(
            "SELECT COUNT(*) AS total FROM tracked_channels WHERE guild_id=?",
            (guild_id,),
        )
        forum_id = cfg["forum_id"] if cfg else None
        all_notify_role_id = cfg["all_notify_role_id"] if cfg else None
        card = discord.ui.Container()
        card.add_item(discord.ui.TextDisplay("# YouTubeNotice | Config"))
        card.add_item(discord.ui.Separator())
        card.add_item(discord.ui.TextDisplay(
            "**通知先フォーラム：** " + (f"<#{forum_id}>" if forum_id else "未設定")
            + "\n**監視チャンネル：** " + str(channels["total"] if channels else 0) + "件"
            + "\n**全通知ロール：** " + (f"<@&{all_notify_role_id}>" if all_notify_role_id else "未設定")
        ))
        card.add_item(discord.ui.TextDisplay(
            "ボタンから各種設定を変更できます。設定変更にはサーバー管理権限が必要です。"
        ))
        card.add_item(discord.ui.Separator())
        card.add_item(discord.ui.ActionRow(ConfigCategorySelect(cog, guild_id)))
        self.add_item(card)




class RebuildSetupView(discord.ui.View):
    def __init__(self, cog, guild_id: int):
        super().__init__(timeout=300)
        self.cog, self.guild_id = cog, guild_id
        self.order = "keep"
        self.sender = "bot"
        self.fallback = "abort"
        self.preview = None

    @discord.ui.select(
        placeholder="通知の並び順・更新方法",
        options=[
            discord.SelectOption(label="古い順", value="old"),
            discord.SelectOption(label="新しい順", value="new"),
            discord.SelectOption(label="そのまま", value="keep"),
        ],
    )
    async def order_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        self.order = select.values[0]
        await interaction.response.defer()

    @discord.ui.select(
        placeholder="投稿者（送信方式）",
        options=[
            discord.SelectOption(label="Bot", value="bot"),
            discord.SelectOption(label="Webhook", value="webhook"),
        ],
    )
    async def sender_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        self.sender = select.values[0]
        await interaction.response.defer()

    @discord.ui.button(label="内容を確認する", style=discord.ButtonStyle.primary)
    async def review(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_config_admin(interaction, self.guild_id):
            await interaction.response.send_message("サーバー管理権限が必要です。", ephemeral=True)
            return
        core = self.cog.bot.get_cog("YouTubeNotification")
        if core is None:
            await interaction.response.send_message("通知コアが起動していません。", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if self.order == "keep":
            mismatch = core.get_sender_mismatches(self.guild_id, self.sender)
            if mismatch:
                await interaction.followup.send(
                    "現在、既存の通知投稿者と選択された送信方式が異なります。Webhookが新しく追加された場合も含め、下記の方法に従い対応を選択してください。\n----\n[プルダウン：選択を変更する／基本形式のみにする]",
                    view=KeepMismatchView(self.cog, self.guild_id, mismatch),
                    ephemeral=True,
                )
                return
            await interaction.followup.send(
                "既存スレッドを削除・再作成せず、現在の通知レイアウト・通知ロール・フォーラムタグを更新します。",
                view=RebuildConfirmView(self.cog, self.guild_id, "keep", self.sender, "abort", None),
                ephemeral=True,
            )
            return
        ok, preview = await core.preview_guild_rebuild(self.guild_id)
        if not ok:
            await interaction.followup.send("事前確認に失敗しました。既存スレッドは変更していません。\n" + str(preview), ephemeral=True)
            return
        self.preview = preview
        unlinked = preview["unlinked_channels"]
        if self.sender == "webhook" and unlinked:
            names = "\n".join(f"・{name}（{channel_id}）" for channel_id, name in unlinked)
            await interaction.followup.send(
                "Webhook未連携の監視チャンネルがあります。\n" + names
                + "\n送信方法を選択してください。選択と最終確認が完了するまで既存投稿は削除しません。",
                view=RebuildFallbackView(self.cog, self.guild_id, self.order, self.sender, preview),
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            core.rebuild_summary(preview, self.order, self.sender, "abort"),
            view=RebuildConfirmView(self.cog, self.guild_id, self.order, self.sender, "abort", preview),
            ephemeral=True,
        )


class RebuildFallbackView(discord.ui.View):
    def __init__(self, cog, guild_id: int, order: str, sender: str, preview: dict):
        super().__init__(timeout=300)
        self.cog, self.guild_id, self.order, self.sender, self.preview = cog, guild_id, order, sender, preview
        self.policy = "abort"

    @discord.ui.select(
        placeholder="Webhook未連携チャンネルの扱い",
        options=[
            discord.SelectOption(label="中止する", value="abort"),
            discord.SelectOption(label="連携チャンネルのみ送信", value="linked"),
            discord.SelectOption(label="どちらもBotから送信", value="bot_all"),
            discord.SelectOption(label="登録済▶Webhook、未登録▶Bot", value="fallback_bot"),
        ],
    )
    async def policy_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        self.policy = select.values[0]
        await interaction.response.defer()

    @discord.ui.button(label="この設定で確認へ進む", style=discord.ButtonStyle.primary)
    async def continue_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_config_admin(interaction, self.guild_id):
            await interaction.response.send_message("サーバー管理権限が必要です。", ephemeral=True)
            return
        if self.policy == "abort":
            await interaction.response.edit_message(content="処理を中止しました。既存投稿は変更していません。", view=None)
            return
        core = self.cog.bot.get_cog("YouTubeNotification")
        await interaction.response.edit_message(
            content=core.rebuild_summary(self.preview, self.order, self.sender, self.policy),
            view=RebuildConfirmView(self.cog, self.guild_id, self.order, self.sender, self.policy, self.preview),
        )


class RebuildConfirmView(discord.ui.View):
    def __init__(self, cog, guild_id: int, order: str, sender: str, fallback: str, preview):
        super().__init__(timeout=300)
        self.cog, self.guild_id = cog, guild_id
        self.order, self.sender, self.fallback, self.preview = order, sender, fallback, preview

    @discord.ui.button(label="最終確認：実行する", style=discord.ButtonStyle.danger)
    async def execute(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_config_admin(interaction, self.guild_id):
            await interaction.response.send_message("サーバー管理権限が必要です。", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        core = self.cog.bot.get_cog("YouTubeNotification")
        if core is None:
            await interaction.followup.send("通知コアが起動していません。", ephemeral=True)
            return
        if self.order == "keep":
            ok, result = await core.refresh_guild_layouts(self.guild_id)
        else:
            ok, result = await core.execute_guild_rebuild(
                self.guild_id, self.preview, self.order, self.sender, self.fallback
            )
        await interaction.followup.send(("✅ " if ok else "⚠️ ") + result, ephemeral=True)

    @discord.ui.button(label="キャンセル", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="キャンセルしました。既存投稿は変更していません。", view=None)


class KeepMismatchView(discord.ui.View):
    def __init__(self, cog, guild_id: int, mismatch):
        super().__init__(timeout=300)
        self.cog, self.guild_id, self.mismatch = cog, guild_id, mismatch

    @discord.ui.select(
        placeholder="対応を選択してください",
        options=[
            discord.SelectOption(label="選択を変更する", value="change"),
            discord.SelectOption(label="基本形式のみにする", value="basic"),
        ],
    )
    async def choice(self, interaction: discord.Interaction, select: discord.ui.Select):
        if not is_config_admin(interaction, self.guild_id):
            await interaction.response.send_message("サーバー管理権限が必要です。", ephemeral=True)
            return
        if select.values[0] == "change":
            await interaction.response.edit_message(
                content="選択を変更する場合は、再構築設定に戻って「新しい順」または「古い順」を選択してください。",
                view=RebuildSetupView(self.cog, self.guild_id)
            )
            return
        await interaction.response.edit_message(
            content="基本形式のみを更新します。既存投稿の投稿者・スレッドは変更しません。",
            view=RebuildConfirmView(self.cog, self.guild_id, "keep", "keep", "abort", None),
        )


class YouTubeConfig(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._input_sessions: set[tuple[int, int, int]] = set()
        self._member_panel_targets: dict[int, int] = {}

    @property
    def db(self):
        db = getattr(self.bot, "youtube_db", None)
        if db is None:
            raise RuntimeError("Notification database is not ready.")
        return db

    def get_config_value(self, guild_id: int, field: str):
        if field not in ID_FIELDS:
            return None
        row = self.db.fetchone(f"SELECT {field} FROM guild_config WHERE guild_id=?", (guild_id,))
        return row[field] if row else None

    @commands.Cog.listener()
    async def on_ready(self):
        # Register persistent components only after every extension has loaded.
        # The notification core creates youtube_db in its own cog_load; relying on
        # extension filesystem order here can prevent this Cog from loading.
        if getattr(self.bot, "youtube_db", None) is None:
            log.error("YouTubeConfig persistent view registration skipped: database is unavailable.")
            return
        if getattr(self, "_persistent_view_registered", False):
            return
        try:
            self.bot.add_view(YouTubeConfigPanel(self, 0))
            for category in ("forum", "roles", "tags", "errorlog", "memberpanel", "channels", "webhooks"):
                self.bot.add_view(make_config_detail_view(self, 0, category))
            self._persistent_view_registered = True
            log.info("YouTubeConfig persistent view registered.")
        except Exception:
            log.exception("Could not register YouTubeConfig persistent view.")

    async def refresh_panel(self, interaction: discord.Interaction):
        if interaction.message and interaction.guild:
            await interaction.message.edit(
                view=YouTubeConfigPanel(self, interaction.guild.id)
            )

    async def read_channel_message(self, interaction: discord.Interaction, title: str) -> str | None:
        guild, channel = interaction.guild, interaction.channel
        if guild is None or channel is None:
            return None
        key = (guild.id, interaction.user.id, channel.id)
        if key in self._input_sessions:
            await interaction.followup.send("このチャンネルでは既に入力待ちです。")
            return None
        self._input_sessions.add(key)
        prompt = None
        try:
            prompt = await channel.send(
                "**" + title + "を送信してください▶︎**\n"
                "入力内容をこのチャンネルに送信してください。解除する場合は「解除」と入力します。（120秒以内）"
            )
            def check(message: discord.Message):
                return message.author.id == interaction.user.id and message.channel.id == channel.id and message.guild is not None and message.guild.id == guild.id
            try:
                message = await self.bot.wait_for("message", check=check, timeout=120)
            except asyncio.TimeoutError:
                await channel.send("⌛ 入力がタイムアウトしました。設定は変更されていません。")
                return None
            raw = message.content.strip()
            try:
                await message.delete()
            except discord.Forbidden:
                await channel.send("⚠️ 入力メッセージを削除できません。Botにメッセージ管理権限を付与してください。")
            except discord.HTTPException:
                log.warning("Could not delete config input message %s", message.id)
            return raw
        finally:
            self._input_sessions.discard(key)
            if prompt:
                try:
                    await prompt.delete()
                except discord.HTTPException:
                    pass

    async def run_config_input(self, interaction: discord.Interaction, field: str, refresh_detail: bool = False):
        guild = interaction.guild
        if guild is None or field not in ID_FIELDS:
            return
        if field != "forum_id" and not self.db.fetchone("SELECT 1 FROM guild_config WHERE guild_id=?", (guild.id,)):
            await interaction.followup.send("最初に通知先フォーラムを設定してください。")
            return
        raw = await self.read_channel_message(interaction, ID_FIELDS[field])
        if raw is None:
            return
        if is_clear(raw):
            if field == "forum_id":
                await interaction.followup.send("通知先フォーラムは解除できません。")
                return
            self.db.execute(
                f"UPDATE guild_config SET {field}=NULL, updated_at=CURRENT_TIMESTAMP WHERE guild_id=?",
                (guild.id,)
            )
            if refresh_detail and interaction.message:
                await interaction.message.edit(view=make_config_detail_view(self, guild.id, "tags" if field in TAG_FIELDS else "roles" if field in ROLE_FIELDS else "forum" if field == "forum_id" else "errorlog"))
            else:
                await self.refresh_panel(interaction)
            await interaction.followup.send("✅ " + ID_FIELDS[field] + "を解除しました。")
            return

        if field == "forum_id":
            target_id = snowflake(raw)
            target = guild.get_channel(target_id) if target_id else None
            if target is None and target_id:
                try:
                    target = await guild.fetch_channel(target_id)
                except discord.HTTPException:
                    target = None
            if not isinstance(target, discord.ForumChannel):
                await interaction.followup.send("❌ このサーバーのフォーラムチャンネルIDまたはメンションを入力してください。")
                return
            self.db.execute(
                """INSERT INTO guild_config(guild_id, forum_id) VALUES(?,?)
                   ON CONFLICT(guild_id) DO UPDATE SET forum_id=excluded.forum_id, updated_at=CURRENT_TIMESTAMP""",
                (guild.id, target.id)
            )
        elif field in ROLE_FIELDS:
            role_id = snowflake(raw)
            role = guild.get_role(role_id) if role_id else None
            if role is None:
                await interaction.followup.send("❌ このサーバーに存在するロールIDまたはロールメンションを入力してください。")
                return
            self.db.execute(
                f"UPDATE guild_config SET {field}=?, updated_at=CURRENT_TIMESTAMP WHERE guild_id=?",
                (role.id, guild.id)
            )
        elif field == "error_log_channel_id":
            channel_id = snowflake(raw)
            target = guild.get_channel(channel_id) if channel_id else None
            if target is None and channel_id:
                try:
                    target = await guild.fetch_channel(channel_id)
                except discord.HTTPException:
                    target = None
            if not isinstance(target, discord.TextChannel):
                await interaction.followup.send("❌ このサーバーのテキストチャンネルIDまたはメンションを入力してください。")
                return
            self.db.execute(
                "UPDATE guild_config SET error_log_channel_id=?, updated_at=CURRENT_TIMESTAMP WHERE guild_id=?",
                (target.id, guild.id)
            )
        elif field in TAG_FIELDS:
            cfg = self.db.fetchone("SELECT forum_id FROM guild_config WHERE guild_id=?", (guild.id,))
            forum = guild.get_channel(cfg["forum_id"]) if cfg else None
            if not isinstance(forum, discord.ForumChannel):
                await interaction.followup.send("❌ 先に通知先フォーラムを設定してください。")
                return
            tag = next((item for item in forum.available_tags if item.name == raw), None)
            if tag is None:
                tag_id = snowflake(raw)
                tag = next((item for item in forum.available_tags if item.id == tag_id), None) if tag_id else None
            if tag is None:
                await interaction.followup.send("❌ フォーラムに存在するタグ名またはタグIDを入力してください。")
                return
            self.db.execute(
                f"UPDATE guild_config SET {field}=?, updated_at=CURRENT_TIMESTAMP WHERE guild_id=?",
                (tag.id, guild.id)
            )
        if refresh_detail and interaction.message:
            category = "tags" if field in TAG_FIELDS else "roles" if field in ROLE_FIELDS else "forum" if field == "forum_id" else "errorlog"
            await interaction.message.edit(view=make_config_detail_view(self, guild.id, category))
        else:
            await self.refresh_panel(interaction)
        await interaction.followup.send("✅ " + ID_FIELDS[field] + "を更新しました。")


    async def read_webhook_url_dm(self, interaction: discord.Interaction) -> str | None:
        """Read the secret webhook URL in DM so it is never posted in the guild."""
        try:
            dm = await interaction.user.create_dm()
            await dm.send(
                "## Webhook URLの入力\n"
                "連携するWebhook URLをこのDMに送信してください。\n"
                "Webhook URLはパスワードと同等の認証情報です。第三者に共有しないでください。"
            )
        except discord.Forbidden:
            await interaction.followup.send(
                "BotからDMを送信できませんでした。DMを受信できる設定にしてから再度お試しください。"
            )
            return None

        def check(message: discord.Message) -> bool:
            return message.author.id == interaction.user.id and message.channel.id == dm.id

        try:
            message = await self.bot.wait_for("message", check=check, timeout=180)
        except asyncio.TimeoutError:
            await dm.send("入力期限を過ぎました。Webhook連携は変更されていません。")
            return None

        value = message.content.strip()
        try:
            await message.delete()
        except discord.HTTPException:
            log.warning("Could not delete a webhook URL message from the user's DM.")
        return value

    async def run_webhook_operation(self, interaction: discord.Interaction, action: str):
        guild = interaction.guild
        if guild is None:
            return
        if action not in {"set", "remove"}:
            return

        raw_channel_id = await self.read_channel_message(
            interaction,
            "Webhookを紐付けるYouTubeチャンネルのID・@ハンドル・チャンネルURL"
        )
        if raw_channel_id is None:
            return
        core = self.bot.get_cog("YouTubeNotification")
        if core is None:
            await interaction.followup.send("通知コアが起動していません。")
            return
        channel_id = await core.resolve_channel_id(raw_channel_id)
        if not channel_id:
            await interaction.followup.send(
                "❌ UCから始まるチャンネルID、@ハンドル、またはYouTubeチャンネルURLを確認してください。"
            )
            return
        tracked = self.db.fetchone(
            "SELECT channel_title FROM tracked_channels WHERE guild_id=? AND channel_id=?",
            (guild.id, channel_id),
        )
        if tracked is None:
            await interaction.followup.send(
                "❌ このサーバーで監視登録されているYouTubeチャンネルIDを入力してください。"
            )
            return

        if action == "remove":
            cursor = self.db.execute(
                "DELETE FROM channel_webhooks WHERE guild_id=? AND channel_id=?",
                (guild.id, channel_id),
            )
            await interaction.followup.send(
                "✅ Webhook連携を解除しました。" if cursor.rowcount
                else "このYouTubeチャンネルにはWebhook連携が設定されていません。"
            )
            await interaction.message.edit(
                view=make_config_detail_view(self, guild.id, "webhooks")
            )
            return

        webhook_url = await self.read_webhook_url_dm(interaction)
        if not webhook_url:
            return
        try:
            webhook = discord.Webhook.from_url(webhook_url, client=self.bot)
            webhook_info = await webhook.fetch()
        except (ValueError, discord.HTTPException, discord.Forbidden):
            await interaction.followup.send(
                "❌ Webhookを確認できませんでした。URLが正しいか、Webhookが削除されていないか確認してください。"
            )
            return

        config = self.db.fetchone(
            "SELECT forum_id FROM guild_config WHERE guild_id=?", (guild.id,)
        )
        if not config:
            await interaction.followup.send("先に通知先フォーラムを設定してください。")
            return
        destination = guild.get_channel(webhook_info.channel_id)
        if destination is None:
            try:
                destination = await guild.fetch_channel(webhook_info.channel_id)
            except discord.HTTPException:
                destination = None
        if (
            webhook_info.channel_id != config["forum_id"]
            or not isinstance(destination, discord.ForumChannel)
        ):
            await interaction.followup.send(
                "❌ このWebhookの送信先は、設定済みの通知先フォーラムと一致しません。"
                "通知先フォーラムに作成したWebhook URLを入力してください。"
            )
            return

        self.db.execute(
            """INSERT INTO channel_webhooks
                   (guild_id, channel_id, webhook_id, webhook_name, webhook_url, updated_at)
               VALUES(?,?,?,?,?,CURRENT_TIMESTAMP)
               ON CONFLICT(guild_id, channel_id) DO UPDATE SET
                   webhook_id=excluded.webhook_id,
                   webhook_name=excluded.webhook_name,
                   webhook_url=excluded.webhook_url,
                   updated_at=CURRENT_TIMESTAMP""",
            (guild.id, channel_id, webhook_info.id, webhook_info.name, webhook_url),
        )
        await interaction.message.edit(
            view=make_config_detail_view(self, guild.id, "webhooks")
        )
        await interaction.followup.send(
            "✅ " + (tracked["channel_title"] or channel_id)
            + " にWebhook「" + (webhook_info.name or "名称未設定") + "」を連携しました。"
        )

    async def run_layout_refresh(self, interaction: discord.Interaction):
        guild = interaction.guild
        core = self.bot.get_cog("YouTubeNotification")
        if guild is None or core is None:
            await interaction.response.send_message("通知コアが起動していません。", ephemeral=True)
            return
        await interaction.response.send_message(
            "更新方法と投稿者を選択してください。古い順・新しい順では、最終確認後に既存の通知スレッドを削除して再作成します。",
            view=RebuildSetupView(self, guild.id),
            ephemeral=True,
        )

    async def run_channel_operation(self, interaction: discord.Interaction, action: str):
        guild = interaction.guild
        if guild is None:
            return
        if not self.db.fetchone("SELECT 1 FROM guild_config WHERE guild_id=?", (guild.id,)):
            await interaction.followup.send("最初に通知先フォーラムを設定してください。")
            return
        core = self.bot.get_cog("YouTubeNotification")
        if core is None:
            await interaction.followup.send("通知コアが起動していません。")
            return
        labels = {
            "add": "追加するYouTubeチャンネルのID・@ハンドル・チャンネルURL",
            "remove": "削除するYouTubeチャンネルのID・@ハンドル・チャンネルURL",
            "test": "テスト通知するYouTubeチャンネルのID・@ハンドル・チャンネルURL",
        }
        raw = await self.read_channel_message(interaction, labels[action])
        if raw is None:
            return
        channel_id = await core.resolve_channel_id(raw)
        if not channel_id:
            await interaction.followup.send("❌ UCから始まるID、@ハンドル、またはYouTubeチャンネルURLを確認してください。")
            return
        if action == "add":
            ok, result = await core.add_channel(guild.id, channel_id)
        elif action == "remove":
            exists = self.db.fetchone("SELECT 1 FROM tracked_channels WHERE guild_id=? AND channel_id=?", (guild.id, channel_id))
            if not exists:
                ok, result = False, "このサーバーでは監視されていないチャンネルです。"
            else:
                await core.remove_channel(guild.id, channel_id)
                ok, result = True, "監視対象から削除しました。"
        else:
            ok, result = await core.test_latest_video(guild.id, channel_id)
        await self.refresh_panel(interaction)
        await interaction.followup.send(("✅ " if ok else "❌ ") + result)

    @commands.command(name="youtubectrl", aliases=["ynconfig"])
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def youtubectrl(self, ctx: commands.Context):
        await ctx.send(view=YouTubeConfigPanel(self, ctx.guild.id))


async def setup(bot: commands.Bot):
    await bot.add_cog(YouTubeConfig(bot))
