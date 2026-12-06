"""봇 소유자가 자연어로 관리하는 Red 설정과 각 설정에 대응하는 명령."""

from redbot.core import _i18n
from redbot.core.core_commands import MAX_PREFIX_LENGTH

from .settings import SettingsError


COMMANDS = {
    "prefix": "set serverprefix",
    "nickname": "set bot nickname",
    "embeds": "embedset server",
    "locale": "set locale server",
}
GLOBAL_COMMANDS = {
    "prefix": "set prefix",
    "embeds": "embedset global",
    "locale": "set locale global",
}
_LOCALES = {"ko-KR": "한국어 (ko-KR)", "en-US": "영어 (en-US)"}


def _check_scope(guild, key):
    if key not in (GLOBAL_COMMANDS if guild is None else COMMANDS):
        raise ValueError("이 범위에서 지원하지 않는 설정입니다.")


def proposed_setting(key: str, value: str) -> str:
    """표시와 저장에 동일한 값 검사를 적용한다."""
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError("빈 값이나 보이지 않는 제어 문자는 사용할 수 없습니다.")
    if key == "prefix":
        if len(value) > MAX_PREFIX_LENGTH or value.startswith("/"):
            raise ValueError(f"접두사는 /로 시작하지 않는 1~{MAX_PREFIX_LENGTH}자로 지정하세요.")
        return repr(value)
    if key == "nickname":
        if len(value) > 32 or value != value.strip():
            raise ValueError("별명은 앞뒤 공백 없이 1~32자로 지정하세요.")
        return repr(value)
    if key == "embeds" and value in ("on", "off"):
        return "켜짐" if value == "on" else "꺼짐"
    if key == "locale" and value in _LOCALES:
        return _LOCALES[value]
    raise ValueError("지원하지 않는 설정 또는 값입니다.")


async def read_setting(bot, guild, key: str) -> str:
    """서버에 지정한 값과 봇 기본값을 구별해 표시한다."""
    _check_scope(guild, key)
    if key == "nickname":
        return repr(guild.me.nick) if guild.me.nick else "별명 없음"
    scope = bot._config if guild is None else bot._config.guild(guild)
    if key == "prefix":
        prefixes = await scope.prefix()
        if guild is None:
            override = bot._prefix_cache._global_prefix_override
            if override:
                return ", ".join(map(repr, override)) + " (실행 옵션으로 고정)"
        if prefixes:
            return ", ".join(map(repr, prefixes))
        if guild is None:
            return "없음"
    elif key == "embeds":
        enabled = await scope.embeds()
        if enabled is not None:
            return "켜짐" if enabled else "꺼짐"
    elif key == "locale":
        locale = await scope.locale()
        if locale is not None:
            return _LOCALES.get(locale, locale)
    if guild is None:
        raise ValueError("봇 기본값을 읽지 못했습니다.")
    return f"{await read_setting(bot, None, key)} (봇 기본값)"


async def write_setting(bot, guild, key: str, value: str) -> None:
    """승인된 단일 설정을 기존 명령과 같은 저장소와 캐시에 반영한다."""
    _check_scope(guild, key)
    proposed_setting(key, value)
    if key == "prefix":
        if guild is None and bot._prefix_cache._global_prefix_override:
            raise SettingsError("봇 실행 옵션으로 고정한 기본 접두사는 변경할 수 없습니다.")
        await bot.set_prefixes(guild=guild, prefixes=[value])
    elif key == "nickname":
        await guild.me.edit(nick=value)
    elif key == "embeds":
        scope = bot._config if guild is None else bot._config.guild(guild)
        await scope.embeds.set(value == "on")
    elif key == "locale":
        await bot._i18n_cache.set_locale(guild, value)
        if guild is None:
            _i18n.set_global_locale(value)
