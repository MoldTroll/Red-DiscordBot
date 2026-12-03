import asyncio
import hashlib
import os
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from redbot.cogs import voicechat as extension
from redbot.cogs.voicechat import configure, settings, voicechat
from redbot.cogs.voicechat.character_directory import character_management_supported
from redbot.core import commands, data_manager


@pytest.fixture
async def character_cog(red, tmp_path, monkeypatch):
    if not character_management_supported():
        pytest.skip("Windows·Linux 캐릭터 관리 검사")
    monkeypatch.setattr(data_manager, "config_file", tmp_path / "config.json")
    monkeypatch.setattr(data_manager, "_instance_name", "red-a")
    red.owner_ids.add(7)
    await extension.setup(red)
    cog = red.get_cog("VoiceChat")
    monkeypatch.setattr(cog._http, "get", MagicMock())
    try:
        yield cog
    finally:
        await red.remove_cog("VoiceChat")
        await cog.config.clear_all_globals()


def context(cog, *, guild=None):
    return SimpleNamespace(
        author=SimpleNamespace(id=7, send=AsyncMock()),
        bot=cog.bot,
        cog=cog,
        guild=guild,
        message=SimpleNamespace(attachments=[]),
        bot_permissions=discord.Permissions.all(),
        send=AsyncMock(),
    )


def attachment(filename, size):
    return SimpleNamespace(
        filename=filename,
        size=size,
        url="https://cdn.discordapp.com/attachments/123/456/example.md?ex=test-signature",
    )


async def test_character_commands_require_actual_owner_before_io(character_cog, monkeypatch):
    cog = character_cog
    ctx = context(cog)
    ctx.author.id = 8
    ctx.message.attachments = [attachment("example.md", 12)]
    monkeypatch.setattr(cog.bot, "verify_permissions_hooks", AsyncMock(return_value=True))
    read = MagicMock()
    monkeypatch.setattr(configure, "read_character", read)
    monkeypatch.setattr(configure, "character_revision", read)
    for name in ("character", "character download", "character upload"):
        command = cog.voicechat.get_command(name)
        assert not await command.requires.verify(ctx)
        with pytest.raises(commands.CheckFailure):
            await command.callback(cog, ctx)
    cog.bot.verify_permissions_hooks.assert_not_awaited()
    read.assert_not_called()
    cog._http.get.assert_not_called()
    ctx.author.send.assert_not_awaited()
    ctx.send.assert_not_awaited()


@pytest.mark.parametrize("in_guild", [True, False])
@pytest.mark.usefixtures("supports_acl_change")
async def test_character_round_trip_and_stale_edit(character_cog, monkeypatch, in_guild, caplog):
    cog = character_cog
    ctx = context(cog, guild=discord.Object(id=123) if in_guild else None)
    path = cog.directory / "character.md"
    original = "\ufeff # 사서\r\n".encode()
    path.write_bytes(original)
    received = []
    await cog.bot.set_prefixes(["??"])

    async def receive_dm(instruction, *, file, **kwargs):
        assert "??voicechat character upload" in instruction
        received.append((file.filename, file.fp.read()))

    ctx.author.send.side_effect = receive_dm
    for command in (cog.character, cog.character_download):
        await command.callback(cog, ctx)
    filename = f"character-{hashlib.sha256(original).hexdigest()}.md"
    assert received == [(filename, original)] * 2

    updated = "# 천문학자\r\n".encode()
    download = AsyncMock(return_value=updated)
    monkeypatch.setattr(voicechat, "_read_attachment", download)
    ctx.message.attachments = [attachment(filename, len(updated))]
    await cog.character_upload.callback(cog, ctx)
    assert path.read_bytes() == updated
    path.write_text("다른 오너의 변경", encoding="utf-8")
    ctx.message.attachments = [attachment(filename[:-3] + " (1).md", len(updated))]
    await cog.character_upload.callback(cog, ctx)
    assert path.read_text(encoding="utf-8") == "다른 오너의 변경"
    assert download.await_count == 1
    replies = repr(ctx.send.await_args_list) + caplog.text
    for private in ("사서", "천문학자", "다른 오너의 변경", "test-signature"):
        assert private not in replies
    assert all("file" not in call.kwargs for call in ctx.send.await_args_list)


async def test_blocked_character_dm_keeps_guild_reply_private(character_cog):
    cog = character_cog
    ctx = context(cog, guild=discord.Object(id=123))
    ctx.author.send.side_effect = discord.Forbidden(MagicMock(), "blocked")
    await cog.character_download.callback(cog, ctx)
    ctx.send.assert_awaited_once()
    assert "file" not in ctx.send.await_args.kwargs
    assert "DM" in ctx.send.await_args.args[0]
    assert settings.read_settings(cog.directory).character not in ctx.send.await_args.args[0]


@pytest.mark.usefixtures("supports_acl_change")
async def test_arbitrary_markdown_is_scoped_and_checks_edits_during_download(
    character_cog, monkeypatch, tmp_path
):
    cog = character_cog
    other = tmp_path / "other"
    other.mkdir()
    settings.initialize(other)
    untouched = (other / "character.md").read_bytes()
    ctx = context(cog)
    ctx.message.attachments = [attachment("my-character.md", 3)]
    path = cog.directory / "character.md"

    async def concurrent_edit(*args):
        path.write_bytes(b"SFTP")
        return b"new"

    monkeypatch.setattr(voicechat, "_read_attachment", concurrent_edit)
    await cog.character_upload.callback(cog, ctx)
    assert path.read_bytes() == b"SFTP"
    monkeypatch.setattr(voicechat, "_read_attachment", AsyncMock(return_value=b"new"))
    await cog.character_upload.callback(cog, ctx)
    assert path.read_bytes() == b"new"
    assert not (cog.directory / "my-character.md").exists()
    assert (other / "character.md").read_bytes() == untouched


@pytest.mark.parametrize("during_transfer", [False, True])
async def test_replaced_cog_directory_cannot_expose_or_change_other_instance(
    character_cog, monkeypatch, tmp_path, during_transfer
):
    cog = character_cog
    ctx = context(cog)
    other = tmp_path / "other-instance"
    other.mkdir()
    settings.initialize(other)
    character = cog.directory / "character.md"
    original = character.read_bytes()
    other_file = other / "character.md"
    other_file.write_bytes(original)
    moved = cog.directory.with_name("original-instance")

    def redirect():
        cog.directory.rename(moved)
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(other), str(cog.directory))
        else:
            cog.directory.symlink_to(other, target_is_directory=True)

    async def fetch(*args):
        if during_transfer:
            redirect()
        return b"new"

    monkeypatch.setattr(voicechat, "_read_attachment", fetch)
    ctx.message.attachments = [attachment("new.md", 3)]
    try:
        if not during_transfer:
            redirect()
        await cog.character_upload.callback(cog, ctx)
        await cog.character_download.callback(cog, ctx)
        ctx.author.send.assert_not_awaited()
        assert other_file.read_bytes() == original
        assert (moved / "character.md").read_bytes() == original
        assert not (other / "character.md.lock").exists()
    finally:
        if moved.exists():
            if os.name == "nt" and cog.directory.exists():
                cog.directory.rmdir()
            elif cog.directory.is_symlink():
                cog.directory.unlink()
            moved.rename(cog.directory)


async def test_character_owner_revoked_during_fetch(character_cog, monkeypatch):
    cog = character_cog
    ctx = context(cog)
    ctx.message.attachments = [attachment("fresh.md", 3)]
    path = cog.directory / "character.md"
    before = path.read_bytes()

    async def revoke(*args):
        cog.bot.owner_ids.discard(ctx.author.id)
        return b"new"

    monkeypatch.setattr(voicechat, "_read_attachment", revoke)
    with pytest.raises(commands.CheckFailure):
        await cog.character_upload.callback(cog, ctx)
    assert path.read_bytes() == before


async def test_old_upload_finishing_download_after_reload_is_refused(character_cog, monkeypatch):
    cog = character_cog
    ctx = context(cog)
    ctx.message.attachments = [attachment("fresh.md", 3)]
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed_fetch(*args):
        started.set()
        await release.wait()
        return b"old"

    monkeypatch.setattr(voicechat, "_read_attachment", delayed_fetch)
    command = asyncio.create_task(cog.character_upload.callback(cog, ctx))
    try:
        await asyncio.wait_for(started.wait(), 3)
        await cog.bot.remove_cog("VoiceChat")
        await extension.setup(cog.bot)
    finally:
        release.set()
    with pytest.raises(commands.CheckFailure):
        await asyncio.wait_for(command, 3)
    assert (cog.directory / "character.md").read_bytes() != b"old"


@pytest.fixture
async def writing_character(character_cog, supports_acl_change, monkeypatch):
    cog = character_cog
    ctx = context(cog)
    ctx.message.attachments = [attachment("fresh.md", 3)]
    started, release = asyncio.Event(), Event()
    loop = asyncio.get_running_loop()
    replace = configure._replace

    def delayed_write(*args, **kwargs):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(10)
        return replace(*args, **kwargs)

    monkeypatch.setattr(configure, "_replace", delayed_write)
    monkeypatch.setattr(voicechat, "_read_attachment", AsyncMock(return_value=b"new"))
    command = asyncio.create_task(cog.character_upload.callback(cog, ctx))
    try:
        await asyncio.wait_for(started.wait(), 3)
        yield command, release
    finally:
        release.set()
        await asyncio.gather(command, return_exceptions=True)


async def test_revoke_completes_during_character_write(character_cog, writing_character):
    cog = character_cog
    command, release = writing_character
    ctx = context(cog)
    await asyncio.wait_for(cog.allow.callback(cog, ctx, 123), 3)
    assert cog._is_allowed(123)
    await asyncio.wait_for(cog.revoke.callback(cog, ctx, 123), 3)
    assert not cog._is_allowed(123)
    assert 123 not in await cog.config.allowed_guilds()
    assert not command.done()
    release.set()
    await command
    assert (cog.directory / "character.md").read_bytes() == b"new"


async def test_unload_waits_for_started_character_write(character_cog, writing_character):
    cog = character_cog
    command, release = writing_character
    try:
        command.cancel()
        removing = asyncio.create_task(cog.bot.remove_cog("VoiceChat"))
        async with asyncio.timeout(3):
            while not cog._closing:
                await asyncio.sleep(0)
        assert not removing.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await command
    await removing
    await extension.setup(cog.bot)
    assert (cog.directory / "character.md").read_bytes() == b"new"


@pytest.mark.parametrize(
    "files",
    [
        [],
        [("a.md", 3), ("b.md", 3)],
        [("voicechat.json", 3)],
        [("openai.key", 3)],
        [("large.md", settings.MAX_FILE_BYTES + 1)],
    ],
)
async def test_metadata_rejected_without_fetch(character_cog, files):
    cog = character_cog
    ctx = context(cog)
    path = cog.directory / "character.md"
    before = path.read_bytes()
    ctx.message.attachments = [attachment(*file) for file in files]
    await cog.character_upload.callback(cog, ctx)
    cog._http.get.assert_not_called()
    ctx.send.assert_awaited_once()
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("size", "chunks", "accepted"),
    [
        (settings.MAX_FILE_BYTES, ["🌱".encode() * 1024] * 4, True),
        (settings.MAX_FILE_BYTES, [b"x" * 8192, b"x" * 8192, b"x"], False),
        (4, [b"abc"], False),
        (1, [b"\xff"], False),
        (2, [b" \n"], False),
        (4097, [b"x" * 4097], False),
    ],
)
@pytest.mark.usefixtures("supports_acl_change")
async def test_character_stream_and_contents_checked(character_cog, size, chunks, accepted):
    cog = character_cog
    ctx = context(cog)
    ctx.message.attachments = [attachment("fresh.md", size)]
    response = MagicMock()
    response.status = 200
    response.headers = {}
    response.content_length = None

    async def stream(chunk_size):
        for chunk in chunks:
            yield chunk

    response.content.iter_chunked.side_effect = stream
    cog._http.get.return_value.__aenter__.return_value = response
    path = cog.directory / "character.md"
    before = path.read_bytes()
    await cog.character_upload.callback(cog, ctx)
    assert path.read_bytes() == (b"".join(chunks) if accepted else before)
    cog._http.get.assert_called_once()
    assert cog._http.get.call_args.kwargs["allow_redirects"] is False
    assert "Authorization" not in cog._http.get.call_args.kwargs.get("headers", {})


@pytest.mark.parametrize("failure", ["origin", "redirect", "encoding", "length", "timeout"])
async def test_failed_attachment_download_keeps_profile_and_signed_url_private(
    character_cog, caplog, failure
):
    cog = character_cog
    ctx = context(cog)
    item = attachment("fresh.md", 3)
    ctx.message.attachments = [item]
    response = MagicMock()
    response.status = 302 if failure == "redirect" else 200
    response.headers = {"Content-Encoding": "gzip"} if failure == "encoding" else {}
    if failure == "origin":
        item.url = item.url.replace("cdn.discordapp.com", "example.org")
    elif failure == "length":
        response.headers["Content-Length"] = "1000000"
    elif failure == "timeout":
        cog._http.get.side_effect = TimeoutError(item.url)
    cog._http.get.return_value.__aenter__.return_value = response
    path = cog.directory / "character.md"
    before = path.read_bytes()
    await cog.character_upload.callback(cog, ctx)
    response.content.iter_chunked.assert_not_called()
    if failure == "origin":
        cog._http.get.assert_not_called()
    assert path.read_bytes() == before
    ctx.send.assert_awaited_once()
    assert "test-signature" not in repr(ctx.send.await_args) + caplog.text
