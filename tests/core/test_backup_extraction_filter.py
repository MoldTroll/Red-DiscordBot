import io
import json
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


def restore_backup(tmp_path, *, version=2):
    backup = tmp_path / "backup.tar.gz"
    files = {
        "instance.json": {
            "example": {"DATA_PATH": "data", "STORAGE_TYPE": "JSON", "STORAGE_DETAILS": {}}
        },
        "core/settings.json": {"example": True},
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
    assert "data filter rejected a backup entry" in result.output
    assert (tmp_path / "restored" / "empty").is_dir()
    assert not (tmp_path / "restored" / "core" / "settings.json").exists()
    save_config.assert_not_called()


def test_restore_requires_data_filter(tmp_path, save_config, monkeypatch):
    monkeypatch.delattr(tarfile, "data_filter", raising=False)
    result = restore_backup(tmp_path)
    assert result.exit_code == 1
    assert "Update Python" in result.output
    assert not any((tmp_path / "restored").iterdir())
    save_config.assert_not_called()
