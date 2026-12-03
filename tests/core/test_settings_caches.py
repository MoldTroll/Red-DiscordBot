import asyncio
from types import SimpleNamespace

import discord
import pytest

from redbot.core._settings_caches import DisabledCogCache, IgnoreManager


def pause_first_read(monkeypatch, value):
    entered, release = asyncio.Event(), asyncio.Event()
    read = value._driver.get

    async def delayed(identifier):
        result = await read(identifier)
        if identifier == value.identifier_data and not entered.is_set():
            entered.set()
            await release.wait()
        return result

    monkeypatch.setattr(value._driver, "get", delayed)
    return entered, release


@pytest.mark.parametrize("scope", ["channel", "category", "guild"])
async def test_ignore_cache_miss_preserves_newer_policy(config, monkeypatch, scope):
    guild = discord.Object(id=100)
    channel = SimpleNamespace(id=101, category=discord.Object(id=102))
    cache = IgnoreManager(config)
    if scope == "guild":
        target = guild
        value = config.guild(guild).ignored
        read, write = cache.get_ignored_guild, cache.set_ignored_guild
    else:
        target = channel if scope == "channel" else channel.category
        value = config.channel_from_id(target.id).ignored
        read, write = cache.get_ignored_channel, cache.set_ignored_channel
    await value.set(False)
    entered, release = pause_first_read(monkeypatch, value)
    source = guild if scope == "guild" else channel
    loading = asyncio.create_task(read(source))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await write(target, True)
    finally:
        release.set()
        assert await asyncio.wait_for(loading, 3)
    assert await read(source)


@pytest.mark.parametrize("scope", ["guild", "default"])
async def test_disabled_cog_cache_miss_preserves_newer_policy(config, monkeypatch, scope):
    cache = DisabledCogCache(config)
    config.init_custom("COG_DISABLE_SETTINGS", 2)
    config.register_custom("COG_DISABLE_SETTINGS", disabled=None)
    cog, guild_id = "Example", 100
    value = config.custom("COG_DISABLE_SETTINGS", cog, guild_id if scope == "guild" else 0)
    await value.disabled.set(False)
    entered, release = pause_first_read(monkeypatch, value.disabled)
    loading = asyncio.create_task(cache.cog_disabled_in_guild(cog, guild_id))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        if scope == "guild":
            assert await cache.disable_cog_in_guild(cog, guild_id)
        else:
            await cache.default_disable(cog)
    finally:
        release.set()
        assert await asyncio.wait_for(loading, 3)
    assert await cache.cog_disabled_in_guild(cog, guild_id)
