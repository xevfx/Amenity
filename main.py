import asyncio
import logging
import os

from colorama import Fore
from dotenv import load_dotenv

from core import Amenity

logger = logging.getLogger(__name__)


async def main() -> None:
    load_dotenv()
    token = os.getenv("TOKEN")
    if not token:
        logger.error("TOKEN not found in environment variables.")
        return

    async with Amenity() as bot:
        await bot.start(token)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format=Fore.CYAN + "[%(name)s] [%(module)s.%(funcName)s:%(lineno)d] → %(message)s",
    )
    asyncio.run(main())
