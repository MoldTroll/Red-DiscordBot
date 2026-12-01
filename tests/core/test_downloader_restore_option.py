import io
import json
import runpy
import tarfile

import pytest
from click.testing import CliRunner

from redbot.core import _downloader, data_manager


@pytest.fixture
def backup(tmp_path, has_repo_metadata):
    data_path = tmp_path / "restored"
    instance = {"DATA_PATH": str(data_path), "STORAGE_TYPE": "JSON", "STORAGE_DETAILS": {}}
    downloader_files = {
        "cogs/Downloader/settings.json": {},
        "cogs/RepoManager/settings.json": {},
    }
    if has_repo_metadata:
        downloader_files["cogs/RepoManager/repos.json"] = [
            {"name": "example", "url": "https://example.invalid/cogs", "branch": "main"}
        ]
    files = {
        "instance.json": {"test": instance},
        "backup_details.json": {"backup_version": 2},
        "core/settings.json": {"restored": True},
        **downloader_files,
    }
    backup = tmp_path / "backup.tar"
    with tarfile.open(backup, "w") as tar:
        for name, contents in files.items():
            encoded = json.dumps(contents).encode()
            member = tarfile.TarInfo(name)
            member.size = len(encoded)
            tar.addfile(member, io.BytesIO(encoded))
    return backup, data_path, downloader_files


@pytest.mark.parametrize("has_repo_metadata", [True, False], ids=["with-repos", "without-repos"])
@pytest.mark.parametrize(
    ("options", "answers", "want_restore"),
    [
        pytest.param(["--no-prompt", "--no-restore-downloader"], "", False, id="auto-skip"),
        pytest.param(["--no-restore-downloader"], "n\n", False, id="interactive-skip"),
        pytest.param(["--no-prompt"], "", True, id="auto-default"),
        pytest.param([], "n\n\n", True, id="interactive-default"),
        pytest.param([], "n\nn\n", False, id="interactive-decline"),
    ],
)
def test_downloader_restore_option(
    tmp_path, mocker, monkeypatch, backup, has_repo_metadata, options, answers, want_restore
):
    backup_path, data_path, downloader_files = backup
    # Setup reads the instance registry when the CLI module is loaded.
    monkeypatch.setattr(data_manager, "config_dir", tmp_path)
    monkeypatch.setattr(data_manager, "config_file", tmp_path / "config.json")
    mocker.patch.object(data_manager, "load_basic_configuration")
    mocker.patch("redbot._early_init")
    mocker.patch("redbot.core._cog_manager.CogManager")
    init_downloader = mocker.patch.object(_downloader, "_init_without_bot")
    restore_repos = mocker.patch.object(_downloader, "_restore_from_backup")
    restore = runpy.run_module("redbot.setup")["restore"]

    result = CliRunner().invoke(restore, [*options, str(backup_path)], input=answers)

    assert result.exit_code == 0, result.output
    assert json.loads((data_path / "core/settings.json").read_text()) == {"restored": True}
    assert result.output.count("Do you want to restore 3rd-party repos") == (
        has_repo_metadata and not options
    )
    should_restore = want_restore and has_repo_metadata
    for name in downloader_files:
        assert (data_path / name).exists() == should_restore
    if should_restore:
        init_downloader.assert_awaited_once()
        restore_repos.assert_awaited_once_with()
    else:
        init_downloader.assert_not_called()
        restore_repos.assert_not_called()
