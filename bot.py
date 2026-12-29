import asyncio
import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

import discord
from discord.ext import commands
from dotenv import load_dotenv


# --- Logging ---
# Keep logs in the repository working directory so they are easy to inspect via CLI.
LOG_DIR = Path("logs")
LOG_DIR.mkdir(parents=True, exist_ok=True)
LOG_FILE = LOG_DIR / "youtubenotice.log"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler(
            LOG_FILE,
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        ),
    ],
    force=True,
)
log = logging.getLogger("youtubenotice")
logging.captureWarnings(True)

# .envからトークン読み込み
load_dotenv(dotenv_path="ci/.env")
TOKEN = os.getenv("DISCORD_BOT_TOKEN")
if TOKEN is None:
    raise ValueError("DISCORD_BOT_TOKEN が見つかりません")

# Intents
intents = discord.Intents.default()
intents.members = True
intents.message_content = True
intents.guilds = True
intents.messages = True


class MyBot(commands.Bot):
    def __init__(self):
        super().__init__(
            command_prefix="YN!",
            intents=intents,
            help_command=None
        )

    async def setup_hook(self):
        failed_cogs = []

        # --- Cogをまとめてロード ---
        for folder in ("./cogs", "./SSP"):
            for root, _, files in os.walk(folder):
                for filename in files:
                    if filename.endswith(".py") and filename != "__init__.py":
                        rel_path = os.path.relpath(os.path.join(root, filename), ".")
                        # Shared utility modules are imported by Cogs, not loaded as extensions.
                        if os.path.dirname(rel_path) == os.path.join("cogs", "common"):
                            continue
                        cog_name = rel_path.replace(os.sep, ".")[:-3]

                        try:
                            await self.load_extension(cog_name)
                            log.info("Loaded extension: %s", cog_name)
                        except Exception:
                            failed_cogs.append(cog_name)
                            log.exception("Failed to load extension: %s", cog_name)

        # --- ロード結果表示 ---
        if failed_cogs:
            log.error("Cog loading completed with failures: %s", ", ".join(failed_cogs))
        else:
            log.info("All extensions loaded successfully.")

        # --- スラッシュコマンド同期 ---
        synced = await self.tree.sync()
        log.info("Slash commands synced: %d", len(synced))

    async def on_ready(self):
        log.info("Logged in: %s (ID: %s)", self.user, self.user.id if self.user else "unknown")


# --- 起動処理 ---
async def main():
    bot = MyBot()
    loop = asyncio.get_running_loop()

    def handle_asyncio_exception(event_loop, context):
        exception = context.get("exception")
        message = context.get("message", "Unhandled asyncio event-loop exception")
        if exception is not None:
            log.error(message, exc_info=(type(exception), exception, exception.__traceback__))
        else:
            log.error("%s | context=%r", message, context)

    loop.set_exception_handler(handle_asyncio_exception)

    log.info("Starting YouTubeNotice. Log file: %s", LOG_FILE.resolve())
    try:
        await bot.start(TOKEN)
    finally:
        log.info("YouTubeNotice shutdown requested.")
        await bot.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Bot stopped manually.")
    except Exception:
        log.exception("Fatal error while running YouTubeNotice.")
        raise
