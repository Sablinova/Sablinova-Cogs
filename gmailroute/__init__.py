from redbot.core.bot import Red

from .gmailroute import GmailRoute


async def setup(bot: Red) -> None:
    await bot.add_cog(GmailRoute(bot))
