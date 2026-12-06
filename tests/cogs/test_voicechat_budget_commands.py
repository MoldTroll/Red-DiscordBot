import json
import shutil
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from discord.ext.commands.view import StringView

from redbot.core import commands, data_manager
from redbot.cogs.voicechat import configure, settings
from redbot.cogs.voicechat.budget import BudgetLedger, budget_directory, utc_month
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


@pytest.mark.parametrize("operation", [("usage",), ("price", "example-model", "1", "1", "2")])
@pytest.mark.parametrize(
    "replacement",
    ["missing", "different-generation", "before-group-start", "same-generation-copy"],
)
def test_cli_rechecks_existing_ledger_before_action(
    budget_paths, tmp_path, monkeypatch, capsys, operation, replacement
):
    instance, directory = budget_paths
    ledger = BudgetLedger(directory)
    previous = {"month": "", "used": 0, "limit": 23}
    other = BudgetLedger(directory, "other")
    other.start("second", previous)
    other.close()
    snapshot = tmp_path / "snapshot.sqlite3"
    if replacement == "before-group-start":
        # 원장 세대는 일치하지만 대상 그룹을 처음 로드하기 전에 만든 백업이다.
        shutil.copyfile(ledger.path, snapshot)
    elif replacement == "different-generation":
        alternate = BudgetLedger(tmp_path / "alternate")
        alternate.start("first", previous)
        alternate.close()
        shutil.copyfile(alternate.path, snapshot)
    ledger.start("first", previous)
    ledger.close()
    if replacement == "same-generation-copy":
        shutil.copyfile(ledger.path, snapshot)

    connect = sqlite3.connect
    prefix = ledger.path.resolve().as_uri() + "?mode="
    modes = []

    def replace_before_next_connection(database, *args, **kwargs):
        if isinstance(database, str) and database.startswith(prefix):
            if len(modes) == 1:
                # CLI가 최초 검사를 마치고 실행할 때 운영자가 다른 스냅샷으로 복원한다.
                if replacement == "missing":
                    ledger.path.unlink()
                elif replacement == "same-generation-copy":
                    snapshot.replace(ledger.path)
                else:
                    # SQLite 복원은 같은 파일에 다른 세대나 과거 그룹 상태를 쓸 수 있다.
                    with closing(connect(snapshot)) as source, closing(
                        connect(ledger.path)
                    ) as dest:
                        source.backup(dest)
            modes.append(database[len(prefix) :])
        return connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", replace_before_next_connection)
    assert configure.main(["--directory", str(instance), "budget", *operation]) == 1
    assert not capsys.readouterr().out
    assert modes == ["rw", "rw"]
    if replacement == "missing":
        assert not ledger.path.exists()
    else:
        with closing(connect(ledger.path)) as db:
            assert db.execute("SELECT COUNT(*) FROM prices").fetchone() == (0,)
            groups = dict(db.execute("SELECT name, started FROM groups"))
            if replacement == "before-group-start":
                assert groups == {"default": 0, "other": 1}
            elif replacement == "different-generation":
                assert groups == {"default": 1}
            else:
                assert groups == {"default": 1, "other": 1}


def test_cli_concurrent_group_changes_and_reports_remain_separate(budget_paths):
    instance, directory = budget_paths
    args = []
    for group, amount in (("first", "10"), ("second", "20")):
        target = instance / group
        target.mkdir()
        (target / "voicechat.json").write_text(
            json.dumps({"budget_group": group}), encoding="utf-8"
        )
        ledger = BudgetLedger(directory, group)
        ledger.start(group, {"month": "", "used": 0, "limit": 300})
        ledger.close()
        args.append(SimpleNamespace(directory=target, operation="usd", amount=amount))
        args.append(SimpleNamespace(directory=target, operation="usage"))
    with ThreadPoolExecutor(max_workers=len(args)) as pool:
        results = [json.loads(result) for result in pool.map(configure._budget, args)]
    assert [report["group"] for report in results] == ["first", "first", "second", "second"]
    for report, amount in zip(results, ("10", "10", "20", "20")):
        assert report["dollar_limit"] in (None, amount)
        assert report["live"] == []
    for query, amount in ((args[1], "10"), (args[3], "20")):
        assert json.loads(configure._budget(query))["dollar_limit"] == amount


async def test_cli_and_discord_toggle_unlimited_requests(red, budget_paths, monkeypatch, capsys):
    instance, directory = budget_paths
    monkeypatch.setattr("redbot.cogs.voicechat.budget.utc_month", lambda: "2030-01")
    args = ["--directory", str(instance), "budget"]
    cog = VoiceChat(red)
    cog.limit.cog = cog
    ctx = SimpleNamespace(
        author=object(), send=AsyncMock(), message=SimpleNamespace(attachments=[])
    )
    monkeypatch.setattr(red, "is_owner", AsyncMock(return_value=True))

    async def limit(argument):
        ctx.view = StringView(argument)
        await cog.limit._parse_arguments(ctx)
        await cog.limit.callback(*ctx.args, **ctx.kwargs)
        return ctx.send.await_args.args[0]

    with closing(BudgetLedger(directory)) as ledger:
        ledger.start("red", {"month": "2030-01", "used": 105, "limit": 300})
        cog._budget = ledger
        assert configure.main([*args, "limit", "off"]) == 0
        assert json.loads(capsys.readouterr().out)["limit"] is None
        message = await limit("")
        assert "GPT 요청 105" in message and "무제한" in message
        assert "105/300회" in await limit("300")
        with pytest.raises(commands.TooManyArguments):
            await limit("off 300")
        assert "무제한" in await limit("off")
        assert configure.main([*args, "usage"]) == 0
        assert json.loads(capsys.readouterr().out)["limit"] is None
        assert configure.main([*args, "limit", "0"]) == 0
        assert json.loads(capsys.readouterr().out)["limit"] == 0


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
        assert (result["voicechat_loaded_count"], result["live"]) == (1, ["red-primary"])
        assert configure.main([*args, "price", "gpt-4.1-mini", "2", "1", "4"]) == 0
        assert json.loads(capsys.readouterr().out)["prices"]["gpt-4.1-mini"]["cached"] == "1"
        ticket = ledger.reserve("gpt-4.1-mini", 25, 10)
        assert ledger.dispatch(ticket, utc_month())
        ledger.finish(ticket, "gpt-4.1-mini", 25, 2, standard_tier=True, writes=(0, 0))
        await cog.usage.callback(cog, ctx)
        message = ctx.send.await_args.args[0]
        for expected in ("red-primary", "gpt-4.1-mini", "1/12회", "입력 25", "캐시 미보고 1건", "$100"):
            assert expected in message
        mentions = ctx.send.await_args.kwargs["allowed_mentions"]
        assert mentions.to_dict() == discord.AllowedMentions.none().to_dict()
        await cog.usd.callback(cog, ctx, "off")
        assert configure.main([*args, "usage"]) == 0
        assert json.loads(capsys.readouterr().out)["dollar_limit"] is None

        await cog.price.callback(cog, ctx, "gpt-4.1-mini", "-2", "1", "4")
        assert configure.main([*args, "price", "gpt-4.1-mini", "-2", "1", "4"]) == 1
        assert capsys.readouterr().err.strip() == ctx.send.await_args.args[0]
        assert ledger.report()["prices"]["gpt-4.1-mini"]["input"] == "2"
        unpriced = ledger.reserve("second-model", 10, 3)
        assert ledger.dispatch(unpriced, utc_month())
        ledger.finish(unpriced, "second-model", 5, 1, standard_tier=True, writes=(0, 0))
        await cog.usd.callback(cog, ctx, "100")
        assert "usd off" in ctx.send.await_args.args[0]
        assert configure.main([*args, "usage"]) == 0
        report = json.loads(capsys.readouterr().out)
        assert "다음 UTC 월" in report["dollar_notice"]
        assert report["totals"]["unpriced"] == 1
        monkeypatch.setattr(red, "is_owner", AsyncMock(return_value=False))
        for command, values in (
            (cog.limit, ("off",)),
            (cog.usage, ()),
            (cog.usd, ("200",)),
            (cog.price, ("gpt-4.1-mini", "1", "1", "1")),
        ):
            with pytest.raises(commands.CheckFailure):
                await command.callback(cog, ctx, *values)
    finally:
        ledger.close()

    assert configure.main([*args, "usage"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert (result["voicechat_loaded_count"], result["live"]) == (0, [])
    assert result["instances"]["red-primary"]["requests"] == 2
