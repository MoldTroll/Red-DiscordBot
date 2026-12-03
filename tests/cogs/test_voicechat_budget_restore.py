"""Red 백업의 인스턴스 이름과 공유 원장의 복원 조합을 검증한다."""

import asyncio
import json
import multiprocessing
import shutil
import tarfile
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing, redirect_stdout
from io import StringIO
from uuid import UUID

import pytest

from redbot.cogs.voicechat.budget import BudgetLedger, budget_directory, utc_month
from redbot.cogs.voicechat.voicechat import VoiceChat
from redbot.core import data_manager


def _boot(registry, name, action):
    # 각 Red 프로세스가 복원된 JSON을 직접 읽게 한다. Config 캐시는 인스턴스 간에 공유하지 않는다.
    data_manager.config_file = registry
    data_manager.config_dir = registry.parent
    data_manager.load_basic_configuration(name)
    with redirect_stdout(StringIO()):
        return asyncio.run(_run_cog(registry, action))


async def _run_cog(registry, action):
    cog = VoiceChat(None)
    if action in ("backup", "fresh", "limits"):
        legacy = {"month": utc_month(), "used": 2 if action == "fresh" else 9, "limit": 10}
        await cog.config.budget.set(legacy)
    await cog.cog_load()
    try:
        if action in ("backup", "limits"):
            cog._budget.set_dollar_limit("100")
        if action == "limits":
            cog._budget.set_limit(0)
        identity = await cog.config.budget_identity()
        report = cog._budget.report()
    finally:
        await cog.cog_unload()
    if action == "backup":
        from redbot.core.utils._internal_utils import create_backup
        from redbot.setup import restore_instance

        archive = await create_backup(registry.parent / "backups")
        with tarfile.open(archive) as backup:
            names = backup.getnames()
            assert "cogs/VoiceChat/settings.json" in names
            assert not any(member.endswith("usage.sqlite3") for member in names)
        await restore_instance(
            archive,
            interactive=False,
            skip_downloader_restore=True,
            instance_name="renamed",
            data_path=registry.parent / "renamed",
            backend=None,
        )
    return identity, report


@pytest.fixture
def boot(tmp_path):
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
                for name in ("original", "fresh")
            }
        ),
        encoding="utf-8",
    )

    def run(name, action="report"):
        with ProcessPoolExecutor(
            max_workers=1, mp_context=multiprocessing.get_context("spawn")
        ) as worker:
            return worker.submit(_boot, registry, name, action).result(timeout=45)

    return run


@pytest.mark.skipif(not hasattr(tarfile, "data_filter"), reason="Red 백업 복원 필터가 필요합니다.")
def test_red_backup_restored_with_new_name_imports_legacy_only_once(tmp_path, boot):
    marker, report = boot("original", "backup")
    assert {key: UUID(value).hex for key, value in marker.items()} == marker
    assert set(marker) == {"id", "ledger"}
    assert report["limit"] == 10 and report["totals"]["requests"] == 9
    restored_marker, restored = boot("renamed")
    assert restored_marker == marker
    assert restored["live"] == ["renamed"]
    assert restored["limit"] == 10 and restored["dollar_limit"] == "100"
    assert restored["totals"] == report["totals"]
    assert restored["instances"]["original"]["requests"] == 9

    fresh_marker, joined = boot("fresh", "fresh")
    assert fresh_marker["ledger"] == marker["ledger"] and fresh_marker["id"] != marker["id"]
    assert joined["totals"]["requests"] == 11
    assert joined["instances"]["fresh"]["requests"] == 2

    settings_path = tmp_path / "renamed/cogs/VoiceChat/voicechat.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings_path.write_text(
        json.dumps({**settings, "budget_group": "separate"}), encoding="utf-8"
    )
    separate_marker, separate = boot("renamed")
    assert separate_marker == marker
    assert separate["group"] == "separate" and separate["totals"]["requests"] == 0
    assert separate["dollar_limit"] is None
    with closing(BudgetLedger(budget_directory(tmp_path))) as shared:
        assert shared.report()["totals"]["requests"] == 11


def test_missing_or_replaced_ledger_blocks_cog_until_matching_backup_returns(tmp_path, boot):
    # 앞선 테스트가 확장을 다시 로드해도 프로세스 풀이 부모에서 복원할 현재 예외 형식을 쓴다.
    from redbot.cogs.voicechat.budget import BudgetError

    marker, before = boot("original", "limits")
    assert before["limit"] == 0 and before["dollar_limit"] == "100"
    directory = budget_directory(tmp_path)
    database = directory / "usage.sqlite3"
    backup = tmp_path / "ledger.backup"
    database.replace(backup)

    with pytest.raises(BudgetError, match="원래 DB를 복원하세요"):
        boot("original")
    assert not database.exists()

    with closing(BudgetLedger(directory)) as replacement:
        assert replacement.generation != marker["ledger"]
        replacement.set_limit(77)
    with pytest.raises(BudgetError, match="원래 DB를 복원하세요"):
        boot("original")
    with closing(BudgetLedger(directory)) as replacement:
        assert replacement.report()["limit"] == 77
        assert replacement.report()["live"] == []

    shutil.copy2(backup, database)
    restored_marker, restored = boot("original")
    assert restored_marker == marker
    assert restored["limit"] == 0 and restored["dollar_limit"] == "100"
    assert restored["totals"] == before["totals"]
