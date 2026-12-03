"""실제 Red 시작·확장 로드와 같은 호스트의 프로세스 간 예산 경합을 검증한다."""

import asyncio
import json
import multiprocessing
import sys
import traceback
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


async def _run_red(name, registry, pipe, race):
    import discord

    from redbot.core import _downloader, data_manager
    from redbot.core._cli import parse_cli_flags
    from redbot.core.bot import Red

    data_manager.config_file = registry
    data_manager.load_basic_configuration(name)
    bot = Red(cli_flags=parse_cli_flags([name]), intents=discord.Intents.default())
    await bot._async_setup_hook()
    await _downloader._init(bot)
    await bot._pre_login()
    await bot._pre_connect()
    ctx = SimpleNamespace(typing=MagicMock(), send=AsyncMock())
    try:
        while True:
            action = pipe.recv()
            if action == "end":
                return
            core = bot.get_cog("Core")
            if action in ("load", "unload"):
                command = bot.get_command(action)
                await command.callback(core, ctx, "voicechat")
            cog = bot.get_cog("VoiceChat")
            if action in ("race", "retry"):
                from redbot.cogs.voicechat import services

                request = AsyncMock(
                    return_value=b'{"status":"incomplete","model":"test","usage":{"input_tokens":5,"output_tokens":2}}'
                )
                engine = services.CharacterEngine(
                    cog._http, "example-key", "test", budget=cog._budget
                )
                if action == "race":
                    race.wait(timeout=20)
                with patch.object(services, "_request", request):
                    with pytest.raises(services.ServiceError):
                        await engine.respond("예시", [services.Turn("A", "00:00", "안녕")])
                pipe.send(request.await_count)
            elif action == "pending":
                from redbot.cogs.voicechat.budget import utc_month

                ticket = cog._budget.reserve("test", 50, 10)
                pipe.send(cog._budget.dispatch(ticket, utc_month()))
            elif action == "last":
                cog._budget.set_limit(cog._budget.report()["totals"]["requests"] + 1)
                pipe.send(True)
            elif action == "report":
                pipe.send(cog._budget.report())
            else:
                pipe.send(
                    (
                        await bot._config.packages(),
                        cog is not None,
                        bot.get_command("voicechat") is not None,
                        "redbot.cogs.voicechat" in sys.modules,
                        "redbot.cogs.voicechat.transport" in sys.modules,
                    )
                )
    finally:
        await bot.close()


def _child(*args):
    try:
        asyncio.run(_run_red(*args))
    except BaseException:
        args[2].send({"error": traceback.format_exc()})
        raise


def _result(pipe):
    assert pipe.poll(35), "Red 자식 프로세스 응답 시간 초과"
    value = pipe.recv()
    assert not isinstance(value, dict) or "error" not in value, value
    return value


def _call(pipe, command):
    pipe.send(command)
    return _result(pipe)


@contextmanager
def _red(ctx, name, registry, race):
    parent, child = ctx.Pipe()
    process = ctx.Process(target=_child, args=(name, registry, child, race))
    process.start()
    child.close()
    try:
        yield parent, process
    finally:
        try:
            if process.is_alive():
                parent.send("end")
                process.join(10)
        finally:
            if process.is_alive():
                process.terminate()
            process.join(10)
            process.close()
            parent.close()


def test_opt_in_and_shared_budget_across_red_processes(tmp_path):
    from redbot.cogs.voicechat.budget import BudgetLedger, budget_directory
    from redbot.core import data_manager

    registry = tmp_path / "config.json"
    registry.write_text(
        json.dumps(
            {
                name: dict(
                    data_manager.basic_config_default,
                    DATA_PATH=str(tmp_path / name),
                    STORAGE_TYPE="JSON",
                    STORAGE_DETAILS={},
                )
                for name in ("solo", "second", "never-run")
            }
        ),
        encoding="utf-8",
    )
    directory = budget_directory(tmp_path)
    ctx = multiprocessing.get_context("spawn")
    race = ctx.Barrier(2)
    with _red(ctx, "solo", registry, race) as (solo, _):
        assert _call(solo, "status") == ([], False, False, False, False)
        assert not directory.exists()
        assert not (tmp_path / "solo/cogs/VoiceChat").exists()
        assert _call(solo, "load") == (["voicechat"], True, True, True, False)
        with _red(ctx, "second", registry, race) as (second, process):
            assert _call(second, "status") == ([], False, False, False, False)
            assert _call(solo, "report")["live"] == ["solo"]
            assert _call(second, "load")[:3] == (["voicechat"], True, True)
            assert _call(solo, "report")["live"] == ["second", "solo"]
            assert _call(solo, "last")
            solo.send("race")
            second.send("race")
            assert _result(solo) + _result(second) == 1
            totals = _call(solo, "report")["totals"]
            assert (totals["requests"], totals["input_tokens"], totals["output_tokens"]) == (
                1,
                5,
                2,
            )
            assert _call(solo, "last")
            assert _call(second, "pending")
            process.kill()
            process.join(10)
        report = _call(solo, "report")
        assert report["live"] == ["solo"]
        assert (
            report["totals"]["requests"],
            report["totals"]["unknown_usage"],
            report["totals"]["pending"],
        ) == (2, 1, 0)
        with _red(ctx, "second", registry, race) as (second, _):
            assert _call(second, "status")[:3] == (["voicechat"], True, True)
            assert _call(second, "retry") == 0
            assert _call(second, "unload")[:3] == ([], False, False)
        with _red(ctx, "second", registry, race) as (second, _):
            assert _call(second, "status") == ([], False, False, False, False)
            assert _call(solo, "report")["live"] == ["solo"]
        assert _call(solo, "unload")[:3] == ([], False, False)
    saved = BudgetLedger(directory).report()
    assert saved["live"] == [] and saved["totals"]["requests"] == saved["limit"] == 2
    assert not (tmp_path / "never-run").exists()
