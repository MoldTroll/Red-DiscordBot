import io
import json
import os
import tarfile
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from redbot import setup


@pytest.fixture
def save_config(monkeypatch):
    monkeypatch.setattr(setup, "instance_list", [])
    monkeypatch.setattr(setup.data_manager, "load_basic_configuration", Mock())
    save = Mock()
    monkeypatch.setattr(setup, "save_config", save)
    return save


def restore_backup(tmp_path, *, version=2, data_filename="core/settings.json"):
    backup = tmp_path / "backup.tar.gz"
    files = {
        "instance.json": {
            "example": {"DATA_PATH": "data", "STORAGE_TYPE": "JSON", "STORAGE_DETAILS": {}}
        },
        data_filename: {"example": True},
    }
    if version == 2:
        files["backup_details.json"] = {"backup_version": 2}
    with tarfile.open(backup, "w:gz") as tar:
        empty = tarfile.TarInfo("empty")
        empty.type = tarfile.DIRTYPE
        tar.addfile(empty)
        for name, data in files.items():
            payload = json.dumps(data).encode()
            member = tarfile.TarInfo(name)
            member.size = len(payload)
            tar.addfile(member, io.BytesIO(payload))

    return CliRunner().invoke(
        setup.restore,
        ["--data-path", str(tmp_path / "restored"), str(backup)],
        input="n\n",
        catch_exceptions=False,
    )


requires_data_filter = pytest.mark.skipif(
    not hasattr(tarfile, "data_filter"), reason="Python's tarfile data filter is unavailable"
)


@requires_data_filter
@pytest.mark.parametrize("version", [1, 2])
def test_restore_regular_backup(tmp_path, save_config, version):
    result = restore_backup(tmp_path, version=version)
    assert result.exit_code == 0, result.output
    restored = tmp_path / "restored"
    assert json.loads((restored / "core" / "settings.json").read_text()) == {"example": True}
    assert (restored / "empty").is_dir()
    assert not (restored / "instance.json").exists()
    assert not (restored / "backup_details.json").exists()
    save_config.assert_called_once()
    name, config = save_config.call_args.args
    assert name == "example"
    assert config["DATA_PATH"] == str(restored)


@requires_data_filter
def test_rejected_entry_aborts_restore(tmp_path, save_config, monkeypatch):
    data_filter = tarfile.data_filter

    def reject_settings(member, path):
        if member.name == "core/settings.json":
            raise tarfile.FilterError("simulated rejection")
        return data_filter(member, path)

    monkeypatch.setattr(tarfile, "data_filter", reject_settings)
    monkeypatch.setattr(tarfile.TarFile, "errorlevel", 0)
    result = restore_backup(tmp_path)
    assert result.exit_code == 1
    assert "backup extraction policy rejected an entry" in result.output
    assert (tmp_path / "restored" / "empty").is_dir()
    assert not (tmp_path / "restored" / "core" / "settings.json").exists()
    save_config.assert_not_called()


@requires_data_filter
@pytest.mark.parametrize("entry_type", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE])
def test_backup_filter_rejects_non_data_entries(tmp_path, entry_type):
    member = tarfile.TarInfo("sample")
    member.type = entry_type
    with pytest.raises(tarfile.FilterError, match="regular file or directory"):
        setup._backup_data_filter(member, str(tmp_path))


@requires_data_filter
def test_backup_filter_requires_relative_paths(tmp_path):
    for name in (str(tmp_path / "data.json"), "core/../core/data.json"):
        with pytest.raises(tarfile.FilterError, match="relative path"):
            setup._backup_data_filter(tarfile.TarInfo(name), str(tmp_path))


@requires_data_filter
@pytest.mark.skipif(os.name != "nt", reason="Windows path rules")
@pytest.mark.parametrize(
    "name", ["C:sample", "core/data.", "core/file:stream", "core/a:sample", "core/NUL"]
)
def test_backup_filter_rejects_windows_aliases(tmp_path, name):
    with pytest.raises(tarfile.FilterError):
        setup._backup_data_filter(tarfile.TarInfo(name), str(tmp_path))


@requires_data_filter
@pytest.mark.skipif(os.name != "nt", reason="Windows path rules")
@pytest.mark.parametrize("name", ["notes?.txt", "notes\t.txt"])
def test_windows_reserved_character_aborts_restore(tmp_path, save_config, name):
    result = restore_backup(tmp_path, data_filename=name)
    assert result.exit_code == 1
    assert "backup extraction policy rejected an entry" in result.output
    assert "partially restored files" in result.output
    assert list((tmp_path / "restored").iterdir()) == [tmp_path / "restored" / "empty"]
    save_config.assert_not_called()


def test_restore_requires_data_filter(tmp_path, save_config, monkeypatch):
    monkeypatch.delattr(tarfile, "data_filter", raising=False)
    result = restore_backup(tmp_path)
    assert result.exit_code == 1
    assert "Update Python" in result.output
    assert not any((tmp_path / "restored").iterdir())
    save_config.assert_not_called()
