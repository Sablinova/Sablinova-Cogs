from .sabbyweb import SabbyWeb


async def setup(bot):
    await bot.add_cog(SabbyWeb(bot))
