import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from redbot.core import commands, data_manager
from redbot.cogs.voicechat import configure, settings
from redbot.cogs.voicechat.budget import BudgetLedger, budget_directory
from redbot.cogs.voicechat.voicechat import VoiceChat


@pytest.fixture
def budget_paths(tmp_path, monkeypatch):
    config_dir = tmp_path / "red-config"
    monkeypatch.setattr(data_manager, "config_file", config_dir / "config.json")
    instance = tmp_path / "cog"
    instance.mkdir()
    settings.initialize(instance)
    return instance, budget_directory(config_dir)


def test_cli_budget_requires_loaded_group_and_preserves_legacy_settings(budget_paths, capsys):
    instance, directory = budget_paths
    path = instance / "voicechat.json"
    original = json.loads(path.read_bytes())
    del original["budget_group"]
    path.write_text(json.dumps(original), encoding="utf-8")
    assert settings.read_budget_group(instance) == "default"
    assert settings.read_settings(instance).budget_group == "default"
    assert configure.main(["--directory", str(instance), "budget", "usage"]) == 1
    assert not directory.exists()
    assert not capsys.readouterr().out
    path.write_text(json.dumps({**original, "budget_group": "../private"}), encoding="utf-8")
    assert configure.main(["--directory", str(instance), "budget", "limit", "1"]) == 1
    assert "private" not in capsys.readouterr().err
    with pytest.raises(settings.SettingsError):
        settings.read_budget_group(instance)
    with pytest.raises(settings.SettingsError):
        settings.read_settings(instance)
    assert not directory.exists()


async def test_cli_and_owner_use_same_group_without_registering_cli(
    red, budget_paths, monkeypatch, capsys
):
    instance, directory = budget_paths
    values = dict(settings.DEFAULT_SETTINGS, budget_group="example")
    (instance / "voicechat.json").write_text(json.dumps(values), encoding="utf-8")
    args = ["--directory", str(instance), "budget"]
    ledger = BudgetLedger(directory, "example")
    ledger.start("red-primary", {"month": "", "used": 0, "limit": 300})
    cog = VoiceChat(red)
    cog._budget = ledger
    ctx = SimpleNamespace(author=object(), send=AsyncMock())
    monkeypatch.setattr(red, "is_owner", AsyncMock(return_value=True))
    try:
        await cog.limit.callback(cog, ctx, 12)
        assert configure.main([*args, "usd", "100"]) == 0
        result = json.loads(capsys.readouterr().out)
        assert (result["group"], result["limit"], result["dollar_limit"]) == ("example", 12, "100")
        assert result["live"] == ["red-primary"]
        assert configure.main([*args, "price", "example-model", "2", "1", "4"]) == 0
        assert json.loads(capsys.readouterr().out)["prices"]["example-model"]["cached"] == "1"
        ticket = ledger.reserve("example-model", 25, 10)
        ledger.finish(ticket, "example-model", 25, 2)
        await cog.usage.callback(cog, ctx)
        message = ctx.send.await_args.args[0]
        for expected in ("red-primary", "example-model", "1/12회", "입력 25", "캐시 미보고 1건", "$100"):
            assert expected in message
        mentions = ctx.send.await_args.kwargs["allowed_mentions"]
        assert mentions.to_dict() == discord.AllowedMentions.none().to_dict()
        await cog.usd.callback(cog, ctx, "off")
        assert configure.main([*args, "usage"]) == 0
        assert json.loads(capsys.readouterr().out)["dollar_limit"] is None

        await cog.price.callback(cog, ctx, "example-model", "-2", "1", "4")
        assert configure.main([*args, "price", "example-model", "-2", "1", "4"]) == 1
        assert capsys.readouterr().err.strip() == ctx.send.await_args.args[0]
        assert ledger.report()["prices"]["example-model"]["input"] == "2"
        unpriced = ledger.reserve("second-model", 10, 3)
        ledger.finish(unpriced, "second-model", 5, 1)
        await cog.usd.callback(cog, ctx, "100")
        assert "usd off" in ctx.send.await_args.args[0]
        assert configure.main([*args, "usage"]) == 0
        report = json.loads(capsys.readouterr().out)
        assert "다음 UTC 월" in report["dollar_notice"]
        assert report["totals"]["unpriced"] == 1
        monkeypatch.setattr(red, "is_owner", AsyncMock(return_value=False))
        for command, values in (
            (cog.usage, ()),
            (cog.usd, ("200",)),
            (cog.price, ("example-model", "1", "1", "1")),
        ):
            with pytest.raises(commands.CheckFailure):
                await command.callback(cog, ctx, *values)
    finally:
        ledger.close()

    assert configure.main([*args, "usage"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["live"] == []
    assert result["instances"]["red-primary"]["requests"] == 2
