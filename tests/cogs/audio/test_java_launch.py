from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from redbot.cogs.audio import manager
from redbot.cogs.audio.errors import UnsupportedJavaException


@pytest.fixture
def server_manager(config, monkeypatch, tmp_path, java_version):
    monkeypatch.setattr(manager.shutil, "which", lambda name: str(tmp_path / "Java Home" / name))
    stderr = f'openjdk version "{java_version}"\n'.encode()

    async def run_java(executable, option, **kwargs):
        assert option == "-version"
        return SimpleNamespace(communicate=AsyncMock(return_value=(b"", stderr)))

    monkeypatch.setattr(manager.asyncio, "create_subprocess_exec", run_java)
    monkeypatch.setattr(
        manager.data_manager, "cog_data_path", lambda **kwargs: tmp_path / "Audio Data"
    )
    monkeypatch.setattr(manager, "get_max_allocation_size", lambda executable: (1024**3, True))
    config.register_global(java={"Xms": "64M", "Xmx": "256M"})
    bot = SimpleNamespace(
        user=SimpleNamespace(id=1, name="bot"), get_valid_prefixes=AsyncMock(return_value=["!"])
    )
    return manager.ServerManager(config, SimpleNamespace(bot=bot))


@pytest.mark.parametrize("java_version", ["17.0.1", "21.0.1", "25.0.1"])
async def test_supported_java_launch_arguments(server_manager, tmp_path):
    args, warning = await server_manager._get_jar_args()

    assert warning is None
    assert args == [
        str(tmp_path / "Java Home" / "java"),
        "-Xms64M",
        "-Xmx256M",
        "-jar",
        str(tmp_path / "Audio Data" / "Lavalink.jar"),
    ]


@pytest.mark.parametrize(
    ("java_version", "reported_version"),
    [("1.8.0_392", "8.0"), ("11.0.1", "11.0"), ("26", "26.0")],
)
async def test_unsupported_java_reports_detected_version(server_manager, reported_version):
    with pytest.raises(UnsupportedJavaException) as exc_info:
        await server_manager._get_jar_args()

    message = str(exc_info.value)
    assert f"you have version {reported_version} " in message
    assert "requires Java 17, 21, or 25" in message
    assert "!llset java" in message
