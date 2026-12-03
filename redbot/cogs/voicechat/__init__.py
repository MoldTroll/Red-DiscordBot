import sqlite3

from redbot.core.bot import Red
from redbot.core.errors import CogLoadError

from .budget import BudgetError
from .settings import SettingsError
from .voicechat import VoiceChat


async def setup(bot: Red) -> None:
    try:
        await bot.add_cog(VoiceChat(bot))
    except (BudgetError, SettingsError) as exc:
        raise CogLoadError(str(exc)) from exc
    except (PermissionError, sqlite3.Error) as exc:
        raise CogLoadError(
            "VoiceChat 설정과 원장의 접근 권한을 확인하세요. "
            "Linux에서는 운영 가이드의 예산 디렉터리를 서비스 계정 소유와 0700 권한으로 준비하세요."
        ) from exc
