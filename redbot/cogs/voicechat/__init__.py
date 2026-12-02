from redbot.core.bot import Red

from .voicechat import VoiceChat


async def setup(bot: Red) -> None:
    await bot.add_cog(VoiceChat(bot))
