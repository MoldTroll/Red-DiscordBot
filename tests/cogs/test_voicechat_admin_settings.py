from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from redbot.core import _i18n
from redbot.cogs.voicechat.admin_settings import proposed_setting, read_setting, write_setting


async def test_prefix_replaces_all_in_one_scope_and_refreshes_cache(red, guild_factory):
    guild, other = guild_factory.get(), guild_factory.get()
    await red.set_prefixes(["!", "?"])
    assert await red._prefix_cache.get_prefixes(guild) == ["?", "!"]
    assert await read_setting(red, guild, "prefix") == "'?', '!' (봇 기본값)"
    await write_setting(red, guild, "prefix", "레드 ")
    assert await red._prefix_cache.get_prefixes(guild) == ["레드 "]
    assert await read_setting(red, guild, "prefix") == proposed_setting("prefix", "레드 ")
    assert await red._prefix_cache.get_prefixes(other) == ["?", "!"]
    await write_setting(red, None, "prefix", ".")
    assert await red._prefix_cache.get_prefixes(other) == ["."]
    assert await red._prefix_cache.get_prefixes(guild) == ["레드 "]


@pytest.mark.parametrize("red", [("--prefix", "!")], indirect=True)
async def test_cli_prefix_is_displayed_but_cannot_be_overwritten(red, empty_guild):
    assert await read_setting(red, None, "prefix") == "'!' (실행 옵션으로 고정)"
    with pytest.raises(ValueError, match="실행 옵션"):
        await write_setting(red, None, "prefix", "?")
    await write_setting(red, empty_guild, "prefix", "?")
    assert await red._prefix_cache.get_prefixes(empty_guild) == ["?"]


async def test_embeds_set_explicitly_without_toggling_or_touching_other_scopes(red, empty_guild):
    assert await read_setting(red, empty_guild, "embeds") == "켜짐 (봇 기본값)"
    await write_setting(red, empty_guild, "embeds", "on")
    await write_setting(red, None, "embeds", "off")
    await write_setting(red, None, "embeds", "off")
    assert await read_setting(red, empty_guild, "embeds") == "켜짐"
    assert await read_setting(red, None, "embeds") == "꺼짐"


async def test_locale_updates_cache_and_global_default_only_in_global_scope(
    red, guild_factory, monkeypatch
):
    guild, other = guild_factory.get(), guild_factory.get()
    monkeypatch.setattr(_i18n, "current_locale_default", "en-US")
    assert await red._i18n_cache.get_locale(other) == "en-US"
    await write_setting(red, None, "locale", "ko-KR")
    await write_setting(red, guild, "locale", "en-US")
    assert _i18n.current_locale_default == "ko-KR"
    assert await red._i18n_cache.get_locale(other) == "ko-KR"
    assert await red._i18n_cache.get_locale(guild) == "en-US"
    assert await read_setting(red, guild, "locale") == proposed_setting("locale", "en-US")
    assert await read_setting(red, other, "locale") == "한국어 (ko-KR) (봇 기본값)"


async def test_nickname_changes_bot_member_only():
    guild = SimpleNamespace(me=SimpleNamespace(nick=None, edit=AsyncMock()))
    assert await read_setting(None, guild, "nickname") == "별명 없음"
    await write_setting(None, guild, "nickname", "내 봇")
    guild.me.edit.assert_awaited_once_with(nick="내 봇")
    with pytest.raises(ValueError):
        await write_setting(None, None, "nickname", "내 봇")


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("prefix", ""),
        ("prefix", "/test"),
        ("prefix", "!" * 26),
        ("nickname", "가" * 33),
        ("nickname", "a\u202eb"),
        ("nickname", "a\nb"),
        ("locale", "../file"),
        ("embeds", "toggle"),
        ("token", "secret"),
    ],
)
async def test_rejects_unknown_keys_and_invalid_values_before_accessing_bot(key, value):
    with pytest.raises(ValueError):
        proposed_setting(key, value)
    with pytest.raises(ValueError):
        await write_setting(None, object(), key, value)
