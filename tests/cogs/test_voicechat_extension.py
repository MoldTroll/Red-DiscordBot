import asyncio
import json
from contextlib import nullcontext
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from redbot.core import _downloader, data_manager
from redbot.core._cli import parse_cli_flags
from redbot.core.bot import Red, init_events


def test_voicechat_extension_lifecycle(tmp_path):
    # 각 부팅에서 JSON 저장소와 모듈을 새로 읽도록 프로세스를 분리한다.
    for stage in ("new", "restore", "unloaded"):
        subprocess.run(
            [sys.executable, "-m", __name__, str(tmp_path), stage], check=True, timeout=45
        )


async def owner_command(red, name, *args):
    command = red.get_command(name)
    ctx = SimpleNamespace(
        bot=red,
        cog=command.cog,
        guild=None,
        author=discord.Object(id=7),
        bot_permissions=discord.Permissions.all(),
        typing=nullcontext,
        send=AsyncMock(),
    )
    assert await command.requires.verify(ctx)
    await command.callback(command.cog, ctx, *args)
    ctx.send.assert_awaited()


async def ask(red, cog):
    from .test_voicechat_services import model_response, reported_usage

    channel = MagicMock(spec=discord.TextChannel)
    guild = channel.guild = MagicMock(spec=discord.Guild)
    guild.id, guild.owner_id, guild.unavailable = 123, 7, False
    channel.id = 456
    channel.permissions_for.return_value = discord.Permissions.all()
    guild.me = MagicMock(spec=discord.Member)
    guild.me.id = 100000000000000001
    red._connection.user = guild.me
    red._connection._guilds[guild.id] = guild
    guild.get_channel_or_thread.return_value = channel
    msg = discord.Message(
        state=red._connection,
        channel=channel,
        data={
            "type": 0,
            "id": str(discord.utils.time_snowflake(discord.utils.utcnow())),
            "content": f"<@{guild.me.id}> 안녕?",
        },
    )
    msg.author = MagicMock(spec=discord.Member)
    msg.author.id, msg.author.guild, msg.author.bot = 7, guild, False
    guild.get_member.return_value = msg.author
    msg.mentions = [guild.me]
    sent = asyncio.Event()
    posted = MagicMock(spec=discord.Message)

    async def post(*args, **kwargs):
        sent.set()
        return posted

    channel.send = AsyncMock(side_effect=post)
    reply = {"text": "반가워요!", "tone": "happy"}
    response = {**model_response(reply), **reported_usage()}
    with patch(
        "redbot.cogs.voicechat.services._request", return_value=json.dumps(response).encode()
    ) as request:
        red.dispatch("message", msg)
        await asyncio.wait_for(sent.wait(), 5)
        await asyncio.wait_for(asyncio.gather(*cog._text._active), 5)
        request.assert_awaited_once()
        payload = request.await_args.kwargs["json"]
        assert "다정한 사서" in payload["instructions"]
        assert [turn["text"] for turn in json.loads(payload["input"])] == ["안녕?"]
    channel.send.assert_awaited_once()
    assert channel.send.await_args.args == (reply["text"],)
    posted.delete.assert_not_awaited()
    usage = cog._budget.report()["totals"]
    assert (
        usage["requests"],
        usage["input_tokens"],
        usage["output_tokens"],
        usage["cached_tokens"],
    ) == (1, 87, 15, 32)


async def use_remaining_voice_request(cog):
    from redbot.cogs.voicechat import services, settings
    from .test_voicechat_services import model_response, reported_usage

    for name in ("stt.token", "tts.token"):
        (cog.directory / "secrets" / name).write_text("example-worker", encoding="ascii")
    clients = await cog._services(settings.read_settings(cog.directory))
    turns = [services.Turn("A", "12:00", "음성 질문")]
    response = {
        **model_response({"text": "음성 대답", "tone": "neutral"}),
        **reported_usage(input_tokens=10, output_tokens=4, cached_tokens=3),
    }
    with patch.object(services, "_request", return_value=json.dumps(response).encode()) as request:
        assert (await clients.engine.respond("다정한 사서", turns)).text == "음성 대답"
        with pytest.raises(services.ServiceError, match="한도"):
            await clients.engine.respond("다정한 사서", turns)
        request.assert_awaited_once()
    report = cog._budget.report()
    assert report["limit"] == 2
    for usage in (
        report["totals"],
        report["instances"]["example"],
        report["models"]["test-model-2026-01-01"],
    ):
        assert (
            usage["requests"],
            usage["input_tokens"],
            usage["output_tokens"],
            usage["cached_tokens"],
        ) == (2, 97, 19, 35)


async def boot(directory, stage):
    data_manager.config_file = directory / "config.json"
    if stage == "new":
        instance = dict(
            data_manager.basic_config_default,
            DATA_PATH=str(directory / "instance"),
            STORAGE_TYPE="JSON",
            STORAGE_DETAILS={},
        )
        data_manager.config_file.write_text(json.dumps({"example": instance}), encoding="utf-8")
    data_manager.load_basic_configuration("example")
    red = Red(
        cli_flags=parse_cli_flags(["example"]), intents=discord.Intents.default(), owner_ids={7}
    )
    await red._async_setup_hook()
    await _downloader._init(red)
    await red._pre_connect()
    init_events(red, red._cli_flags)
    cog_dir = data_manager.cog_data_path() / "VoiceChat"
    try:
        if stage in ("new", "unloaded"):
            assert await red._config.packages() == []
            assert red.get_cog("VoiceChat") is None and red.get_command("voicechat") is None
            assert not red.extra_events.get("on_unhandled_message")
            assert "redbot.cogs.voicechat" not in sys.modules
        if stage == "new":
            assert not cog_dir.exists()
            await owner_command(red, "load", "voicechat")
            assert await red._config.packages() == ["voicechat"]
            await owner_command(red, "voicechat allow", 123)
            await owner_command(red, "voicechat limit", 2)
            (cog_dir / "character.md").write_text("다정한 사서", encoding="utf-8")
            (cog_dir / "secrets").mkdir()
            (cog_dir / "secrets" / "openai.key").write_text("example-key", encoding="ascii")
            await ask(red, red.get_cog("VoiceChat"))
        elif stage == "restore":
            cog = red.get_cog("VoiceChat")
            assert cog is not None and red.get_command("voicechat").cog is cog
            assert cog._is_allowed(123) and cog._budget.report()["limit"] == 2
            assert await red._config.packages() == ["voicechat"]
            await use_remaining_voice_request(cog)
            await owner_command(red, "unload", "voicechat")
            assert cog._http.closed and red.get_cog("VoiceChat") is None
            assert await red._config.packages() == []
        else:
            assert cog_dir.is_dir()
    finally:
        await red.close()


if __name__ == "__main__":
    with patch(
        "aiohttp.ClientSession._request", side_effect=AssertionError("외부 HTTP 요청")
    ) as request:
        asyncio.run(boot(Path(sys.argv[1]), sys.argv[2]))
        request.assert_not_called()
