from __future__ import annotations

import asyncio

import discord
from discord.ext import commands


# Keep these IDs stable so persistent component dispatch survives restarts.
BUTTON_ACK_ID = "yn_webhook_layout_test:ack"
BUTTON_MODAL_ID = "yn_webhook_layout_test:modal"


class WebhookTestModal(discord.ui.Modal, title="Webhook LayoutView テスト"):
    note = discord.ui.TextInput(
        label="テスト入力",
        placeholder="任意の文字を入力してください",
        max_length=100,
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(
            f"Modalの送信を受け取りました。入力文字数: {len(self.note.value)}",
            ephemeral=True,
        )


class WebhookAckButton(discord.ui.Button):
    def __init__(self) -> None:
        super().__init__(
            label="Button動作テスト",
            style=discord.ButtonStyle.primary,
            custom_id=BUTTON_ACK_ID,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(
            "Webhookから送信されたLayoutViewのButtonがYNbotで処理されました。",
            ephemeral=True,
        )


class WebhookModalButton(discord.ui.Button):
    def __init__(self) -> None:
        super().__init__(
            label="Modalを開く",
            style=discord.ButtonStyle.secondary,
            custom_id=BUTTON_MODAL_ID,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(WebhookTestModal())


class WebhookTestLayoutView(discord.ui.LayoutView):
    """Webhookから送信する、再起動後の操作確認用Persistent LayoutView."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

        container = discord.ui.Container()
        container.add_item(discord.ui.TextDisplay("# YouTubeNotice Webhook UI Test"))
        container.add_item(discord.ui.Separator())
        container.add_item(
            discord.ui.TextDisplay(
                "このメッセージはWebhookから送信されています。\n"
                "下のButtonを押して、YNbot側でInteractionが処理されるか確認してください。\n\n"
                "・「Button動作テスト」: BotからEphemeral応答\n"
                "・「Modalを開く」: Modalを表示して送信処理を確認"
            )
        )
        container.add_item(
            discord.ui.ActionRow(
                WebhookAckButton(),
                WebhookModalButton(),
            )
        )
        container.add_item(discord.ui.Separator())
        container.add_item(
            discord.ui.TextDisplay(
                "-# Persistent LayoutView / discord.py 2.6+"
            )
        )
        self.add_item(container)


class WebhookConfirmView(discord.ui.View):
    def __init__(self, author_id: int) -> None:
        super().__init__(timeout=120)
        self.author_id = author_id
        self.confirmed: bool | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "この確認画面を開始したユーザーのみ操作できます。",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(
        label="送信する",
        style=discord.ButtonStyle.success,
        custom_id="yn_webhook_test:confirm",
    )
    async def confirm(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        self.confirmed = True
        await interaction.response.edit_message(
            content="Webhookへ送信します。",
            embed=None,
            view=None,
        )
        self.stop()

    @discord.ui.button(
        label="キャンセル",
        style=discord.ButtonStyle.secondary,
        custom_id="yn_webhook_test:cancel",
    )
    async def cancel(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        self.confirmed = False
        await interaction.response.edit_message(
            content="送信をキャンセルしました。",
            embed=None,
            view=None,
        )
        self.stop()


class WebhookDCV2Test(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        # Register stable custom_ids at startup to dispatch old webhook messages.
        self.bot.add_view(WebhookTestLayoutView())

    @commands.command(name="webhooktest")
    @commands.guild_only()
    async def webhooktest(self, ctx: commands.Context) -> None:
        """YN!webhooktest — test a persistent LayoutView sent by webhook."""
        if not await self.bot.is_owner(ctx.author):
            await ctx.reply(
                "このコマンドはBot Owner専用です。",
                mention_author=False,
                delete_after=10,
            )
            return

        try:
            dm_channel = await ctx.author.create_dm()
            await dm_channel.send(
                "## Webhook LayoutView テスト\n"
                "テストに使用するWebhook URLを、このDMに送信してください。\n"
                "Webhook URLは認証情報として扱い、第三者に共有しないでください。"
            )
        except discord.Forbidden:
            await ctx.reply(
                "DMを送信できませんでした。BotからのDMを受信できる設定にしてから再実行してください。",
                mention_author=False,
            )
            return

        await ctx.reply(
            "Webhook URLの入力案内をDMに送信しました。DMを確認してください。",
            mention_author=False,
            delete_after=15,
        )

        def message_check(message: discord.Message) -> bool:
            return (
                message.author.id == ctx.author.id
                and message.channel.id == dm_channel.id
            )

        try:
            url_message = await self.bot.wait_for(
                "message",
                check=message_check,
                timeout=180,
            )
        except asyncio.TimeoutError:
            await dm_channel.send("入力期限を過ぎました。もう一度 YN!webhooktest を実行してください。")
            return

        webhook_url = url_message.content.strip()
        try:
            await url_message.delete()
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            pass

        try:
            webhook = discord.Webhook.from_url(webhook_url, client=self.bot)
            webhook_info = await webhook.fetch()
        except (ValueError, discord.HTTPException, discord.Forbidden):
            await dm_channel.send(
                "Webhookを確認できませんでした。URLが正しいか、Webhookが削除されていないか確認してください。"
            )
            return

        embed = discord.Embed(
            title="Webhook送信確認",
            description=(
                "次のWebhookへLayoutViewを送信します。\n\n"
                f"**Webhook名:** {discord.utils.escape_markdown(webhook_info.name or '不明')}\n"
                f"**Channel ID:** {webhook_info.channel_id or '取得不可'}\n\n"
                "送信してよろしいですか？"
            ),
            color=discord.Color.blurple(),
        )
        confirm_view = WebhookConfirmView(ctx.author.id)
        await dm_channel.send(embed=embed, view=confirm_view)

        await confirm_view.wait()
        if confirm_view.confirmed is not True:
            if confirm_view.confirmed is None:
                await dm_channel.send("確認画面がタイムアウトしたため、送信を中止しました。")
            return

        try:
            sent_message = await webhook.send(
                view=WebhookTestLayoutView(),
                wait=True,
            )
        except discord.HTTPException as error:
            await dm_channel.send(
                f"Webhook送信に失敗しました（HTTP {error.status}）。\n"
                "Discordの仕様上、通常のIncoming Webhookでは操作可能なButtonなどの"
                "インタラクティブコンポーネントが制限されています。\n"
                "Webhookの種類とDiscord APIの応答を確認してください。"
            )
            return
        except ValueError as error:
            await dm_channel.send(
                f"Webhook送信時の引数またはWebhook状態に問題があります: {error}"
            )
            return

        await dm_channel.send(
            "WebhookからLayoutViewを送信しました。\n"
            f"Message ID: {sent_message.id}\n"
            f"Channel ID: {sent_message.channel.id}\n\n"
            "ButtonとModalを操作してください。Botを再起動した後もButtonが動作すれば、"
            "永続化テスト成功です。"
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(WebhookDCV2Test(bot))
