import asyncio
import sys
from unittest.mock import AsyncMock

import pytest

from redbot.core import _downloader, bot


@pytest.mark.parametrize(
    ("lib_contents", "expect_audio"),
    [("empty", True), ("scaffold", True), ("package", False), ("shared_library", False)],
)
async def test_cogs_on_python_upgrade(red, monkeypatch, tmp_path, lib_contents, expect_audio):
    lib = tmp_path / "lib"
    shared = lib / "cog_shared"
    monkeypatch.setattr(_downloader, "LIB_PATH", lib, raising=False)
    monkeypatch.setattr(_downloader, "SHAREDLIB_PATH", shared, raising=False)
    monkeypatch.setattr(_downloader, "_SHAREDLIB_INIT", shared / "__init__.py", raising=False)
    if lib_contents == "empty":
        lib.mkdir()
    else:
        _downloader._create_lib_folder()
    if lib_contents == "package":
        (lib / "old_dependency").mkdir()
    elif lib_contents == "shared_library":
        (shared / "old_shared_library.py").touch()

    await red._config.last_system_info.python_version.set([3, 10])
    await red._config.packages.set(["audio"])
    monkeypatch.setattr(bot.modlog, "_init", AsyncMock())
    monkeypatch.setattr(bot.bank, "_init", AsyncMock())
    monkeypatch.setattr(red, "add_cog", AsyncMock())
    monkeypatch.setattr(red, "load_extension", AsyncMock())
    notice = AsyncMock()
    monkeypatch.setattr(bot, "send_to_owners_with_prefix_replaced", notice)

    await red._pre_connect()

    if expect_audio:
        red.load_extension.assert_awaited_once()
        assert red.load_extension.await_args.args[0].name == "redbot.cogs.audio"
        notice.assert_not_called()
    else:
        red.load_extension.assert_not_awaited()
        notice.assert_called_once()
        assert not any(lib.iterdir())
    assert await red._config.packages() == ["audio"]


async def test_load_and_unload_audio_extension(red):
    await red._async_setup_hook()
    spec = await red._cog_mgr.find_cog("audio")
    await red.load_extension(spec)
    try:
        audio = red.get_cog("Audio")
        assert audio is not None
        assert red.get_command("play").cog is audio
    finally:
        await red.unload_extension("audio")
    assert red.get_command("play") is None
    assert audio.session.closed


async def test_concurrent_voicechat_extension_load_keeps_one_migration_and_live_cog(
    red, tmp_path, monkeypatch
):
    from redbot.cogs.voicechat.budget import utc_month
    from redbot.cogs.voicechat.voicechat import VoiceChat
    from redbot.core import data_manager, errors

    monkeypatch.setattr(data_manager, "config_file", tmp_path / "config.json")
    monkeypatch.setattr(data_manager, "_instance_name", "primary")
    await red._async_setup_hook()
    spec = await red._cog_mgr.find_cog("voicechat")
    # 실제 언로드가 지우는 패키지를 테스트 종료 후 복원해 먼저 수집된 다른 테스트와 격리한다.
    for name, module in tuple(sys.modules.items()):
        if name == spec.name or name.startswith(spec.name + "."):
            monkeypatch.setitem(sys.modules, name, module)
    config = VoiceChat(red).config
    await config.budget.set({"month": utc_month(), "used": 9, "limit": 10})
    entered, resume = asyncio.Event(), asyncio.Event()
    load = VoiceChat.cog_load

    async def loading(cog):
        entered.set()
        await resume.wait()
        await load(cog)

    monkeypatch.setattr(VoiceChat, "cog_load", loading)
    first = asyncio.create_task(red.load_extension(spec))
    second = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        second = asyncio.create_task(red.load_extension(spec))
        await asyncio.sleep(0)
        resume.set()
        await first
        with pytest.raises(errors.PackageAlreadyLoaded):
            await second
        cog = red.get_cog("VoiceChat")
        assert red.get_command("voicechat").cog is cog
        assert "voicechat" in red.extensions
        report = cog._budget.report()
        assert (report["totals"]["requests"], report["limit"], report["live"]) == (
            9,
            10,
            ["primary"],
        )
        assert (await config.budget_identity())["ledger"] == cog._budget.generation
    finally:
        resume.set()
        await asyncio.gather(first, *([second] if second else []), return_exceptions=True)
        if "voicechat" in red.extensions:
            await red.unload_extension("voicechat")
            assert spec.name not in sys.modules
        await config.clear_all_globals()
