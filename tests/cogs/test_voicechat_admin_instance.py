import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from redbot.cogs.voicechat.admin_instance import inspect_instance, write_instance
from redbot.cogs.voicechat.admin_intents import Intent
from redbot.cogs.voicechat.budget import BudgetError, BudgetLedger
from redbot.cogs.voicechat.character_directory import character_management_supported
from redbot.cogs.voicechat.settings import SettingsError, initialize
from redbot.core import commands


@pytest.fixture
def cog(tmp_path):
    initialize(tmp_path)
    ledger = BudgetLedger(tmp_path / "shared", "bots")
    ledger.start("red", {"month": "", "used": 0, "limit": 300})
    try:
        yield SimpleNamespace(
            _budget=ledger,
            _character_directory=tmp_path,
            _character_write_lock=asyncio.Lock(),
            _require_owner=AsyncMock(),
            _check_open=Mock(),
        )
    finally:
        ledger.close()


@pytest.mark.skipif(not character_management_supported(), reason="캐릭터 관리 미지원")
async def test_append_preserves_file_and_replace_requires_current_revision(cog, tmp_path):
    path = tmp_path / "character.md"
    original = "명랑한 봇\r\n".encode("utf-8-sig")
    path.write_bytes(original)
    add = Intent("character_add", "존댓말을 써.")
    _, after, snapshot = await inspect_instance(cog, add)
    assert add.value in after and path.read_bytes() == original
    await write_instance(cog, None, add, snapshot)
    assert path.read_bytes() == original + add.value.encode()

    replace = Intent("character_replace", "조용한 봇")
    before, after, snapshot = await inspect_instance(cog, replace)
    assert add.value in before and after == replace.value
    path.write_bytes(b"changed")
    with pytest.raises(SettingsError, match="먼저"):
        await write_instance(cog, None, replace, snapshot)
    assert path.read_bytes() == b"changed"
    _, _, snapshot = await inspect_instance(cog, replace)
    await write_instance(cog, None, replace, snapshot)
    current, after, _ = await inspect_instance(cog, Intent("character"))
    assert current == replace.value and after is None


@pytest.mark.skipif(not character_management_supported(), reason="캐릭터 관리 미지원")
async def test_invalid_character_and_credential_alias_are_rejected(cog, tmp_path):
    path = tmp_path / "character.md"
    path.write_bytes(b"x" * 4096)
    with pytest.raises(SettingsError, match="4096"):
        await inspect_instance(cog, Intent("character_add", "짧게 말하세요."))
    (tmp_path / "voicechat.json").write_text('{"openai_key_file": "character.md"}')
    with pytest.raises(SettingsError, match="인증 파일"):
        await inspect_instance(cog, Intent("character"))


@pytest.mark.skipif(not character_management_supported(), reason="캐릭터 관리 미지원")
async def test_rechecks_owner_after_character_lock(cog, tmp_path):
    path = tmp_path / "character.md"
    original = path.read_bytes()
    intent = Intent("character_replace", "조용한 봇")
    _, _, snapshot = await inspect_instance(cog, intent)
    async with cog._character_write_lock:
        task = asyncio.create_task(write_instance(cog, None, intent, snapshot))
        await asyncio.sleep(0)
        cog._require_owner.side_effect = commands.CheckFailure()
    with pytest.raises(commands.CheckFailure):
        await task
    assert path.read_bytes() == original


@pytest.mark.parametrize("key,value", [("limit", "20001"), ("usd", "-2"), ("usd", "1e1")])
async def test_invalid_limit_fails_before_confirmation(cog, key, value):
    with pytest.raises(BudgetError):
        await inspect_instance(cog, Intent(key, value))


@pytest.mark.parametrize("key,value", [("limit", "125"), ("usd", "1.25")])
async def test_another_instance_can_invalidate_budget_preview(cog, key, value):
    intent = Intent(key, value)
    before, after, snapshot = await inspect_instance(cog, intent)
    assert "bots" in before and value in after
    other = BudgetLedger(cog._budget.directory, "bots")
    if key == "limit":
        other.set_limit(7)
    else:
        other.set_dollar_limit("7")
    with pytest.raises(BudgetError, match="먼저"):
        await write_instance(cog, None, intent, snapshot)
    before, _, snapshot = await inspect_instance(cog, intent)
    assert "7" in before
    await write_instance(cog, None, intent, snapshot)
    current, after, _ = await inspect_instance(cog, Intent(key))
    assert value in current and after is None


async def test_disabling_dollar_limit_preserves_request_limit(cog):
    cog._budget.set_dollar_limit("0")
    intent = Intent("usd", "off")
    before, after, snapshot = await inspect_instance(cog, intent)
    assert "$0" in before and "없음" in after
    await write_instance(cog, None, intent, snapshot)
    report = cog._budget.report()
    assert report["limit"] == 300 and report["dollar_limit"] is None
