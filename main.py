import asyncio
import os

import discord
from dotenv import load_dotenv

from bot.client import MyClient
from bot.config import intents

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")

if TOKEN is None:
    raise ValueError("DISCORD_TOKEN is missing from the .env file")

discord.utils.setup_logging()


async def main():
    delay = 30
    while True:
        client = MyClient(intents=intents, max_messages=None)
        try:
            async with client:
                await client.start(TOKEN)
        except discord.HTTPException as e:
            if e.status == 429:
                print(f"Rate limited (429) on login. Waiting {delay}s before retrying...")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 300)  # Cap at 5 minutes
            else:
                raise


if __name__ == "__main__":
    asyncio.run(main())