from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from redbot.cogs.customcom import customcom
from redbot.core import Config


def test_custom_command_cooldown_accepts_existing_naive_utc_record(config, mocker):
    mocker.patch.object(Config, "get_conf", return_value=config)
    cog = customcom.CustomCommands(None)
    ctx = SimpleNamespace(guild=object())
    key = ("hello", ctx.guild)
    previous = datetime(2024, 2, 29, 23, 59, 59)
    cog.cooldowns[key] = previous
    expires = previous + timedelta(seconds=2)
    clock = mocker.patch.object(customcom, "datetime", wraps=datetime)
    clock.now.return_value = expires.replace(tzinfo=timezone.utc) - timedelta(microseconds=1)
    with pytest.raises(customcom.OnCooldown):
        cog.test_cooldowns(ctx, "hello", {"guild": 2})

    clock.now.return_value = expires.replace(tzinfo=timezone.utc)
    cog.test_cooldowns(ctx, "hello", {"guild": 2})
    assert cog.cooldowns[key] == expires
