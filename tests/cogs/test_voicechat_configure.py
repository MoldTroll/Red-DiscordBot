import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import stat
import subprocess
import sys
from threading import Event
from types import SimpleNamespace

import pytest

from redbot.cogs.voicechat import configure, settings


@pytest.fixture
def instance(tmp_path):
    settings.initialize(tmp_path)
    for name in settings.CREDENTIAL_FILES.values():
        key = tmp_path / name
        key.parent.mkdir(exist_ok=True)
        key.write_text("mock-private-value", encoding="utf-8")
    return tmp_path


def revision(directory):
    return hashlib.sha256((directory / "voicechat.json").read_bytes()).hexdigest()


def apply(directory, patch, expected):
    return configure.main(
        ["--directory", str(directory), "apply", "--patch", str(patch), "--expect", expected]
    )


def write_patch(directory, changes, name="changes.json"):
    patch = directory / name
    patch.write_text(json.dumps(changes, ensure_ascii=False), encoding="utf-8")
    return patch


def test_cli_revision_check_and_partial_apply(instance, capsys):
    config = instance / "voicechat.json"
    initial = json.loads(config.read_bytes())
    config.write_bytes(b"\xef\xbb\xbf" + json.dumps(initial).encode("utf-8") + b"\r\n")
    os.chmod(config, 0o600)
    meta = config.stat()
    before = revision(instance)
    args = ["--directory", str(instance)]
    assert configure.main([*args, "revision"]) == 0
    assert capsys.readouterr().out.strip() == before
    assert configure.main([*args, "check"]) == 0
    assert capsys.readouterr().out.strip() == "OK"
    patch = write_patch(instance, {"name": "보리"})
    assert apply(instance, patch, before) == 0
    after = revision(instance)
    assert after != before and capsys.readouterr().out.strip() == after
    assert json.loads(config.read_bytes()) == {**initial, "name": "보리"}
    after_meta = config.stat()
    assert (after_meta.st_uid, after_meta.st_gid) == (meta.st_uid, meta.st_gid)
    assert stat.S_IMODE(after_meta.st_mode) == stat.S_IMODE(meta.st_mode)
    assert apply(instance, patch, after) == 0
    assert capsys.readouterr().out.strip() == after


def test_cli_module_entry_point_redacts_values_paths_and_invalid_arguments(instance):
    args = [sys.executable, "-m", "redbot.cogs.voicechat.configure", "--directory", str(instance)]
    result = subprocess.run([*args, "revision"], capture_output=True, check=True)
    assert result.stdout.decode().strip() == revision(instance)
    assert not result.stderr
    supplied = "must-not-echo-secret"
    error = subprocess.run([*args, "apply", supplied], capture_output=True)
    assert error.returncode == 2
    assert supplied.encode() not in error.stderr and os.fsencode(instance) not in error.stderr


@pytest.mark.parametrize(
    "contents",
    [
        b"{malformed",
        b"[]",
        b'{"openai_key":"mock-private-value"}',
        b'{"stt_token_file":"sensitive-local-path"}',
        b'{"tts_url":"ftp://sensitive-host"}',
        b'{"aliases":"invalid"}',
        b"\xff",
        b" " * (settings.MAX_FILE_BYTES + 1),
    ],
    ids=[
        "malformed",
        "array",
        "raw-key",
        "missing-credential",
        "invalid-url",
        "invalid-aliases",
        "encoding",
        "oversize",
    ],
)
def test_apply_rejects_invalid_patch_and_preserves_original(instance, contents, capsys):
    original = (instance / "voicechat.json").read_bytes()
    patch = instance / "changes.json"
    patch.write_bytes(contents)
    assert apply(instance, patch, revision(instance)) == 1
    assert (instance / "voicechat.json").read_bytes() == original
    out, err = capsys.readouterr()
    assert not out and err
    for private in ("mock-private-value", "sensitive-local-path", "sensitive-host", str(instance)):
        assert private not in err


def test_apply_checks_resulting_utf8_size(instance):
    original = revision(instance)
    patch = write_patch(instance, {"stt_url": "https://server/" + "가" * 5400})
    assert patch.stat().st_size < settings.MAX_FILE_BYTES
    assert apply(instance, patch, original) == 1
    assert revision(instance) == original


def test_check_and_apply_validate_credential_files(instance, capsys):
    secret = instance / settings.CREDENTIAL_FILES["openai_key_file"]
    secret.write_text("mock-private-invalid value", encoding="utf-8")
    assert configure.main(["--directory", str(instance), "check"]) == 1
    original = revision(instance)
    assert apply(instance, write_patch(instance, {"aliases": ["보리"]}), original) == 1
    assert revision(instance) == original
    out, err = capsys.readouterr()
    assert not out and err
    assert str(instance) not in err and "mock-private-invalid" not in err


def test_replace_failure_preserves_file_and_removes_temporary(instance, monkeypatch, capsys):
    patch = write_patch(instance, {"name": "보리"})
    before = revision(instance)
    existing = set(instance.iterdir())

    def fail(source, destination):
        assert Path(source).parent == Path(destination).parent == instance
        raise OSError("mock-private-value")

    monkeypatch.setattr(configure.os, "replace", fail)
    assert apply(instance, patch, before) == 1
    assert revision(instance) == before
    assert not {
        path for path in instance.iterdir() if path not in existing and path.suffix != ".lock"
    }
    assert "mock-private-value" not in capsys.readouterr().err


def test_concurrent_writers_cannot_overwrite_each_other(instance, monkeypatch, capsys):
    first_patch = write_patch(instance, {"name": "보리"}, "first.json")
    second_patch = write_patch(instance, {"model": "other-model"}, "second.json")
    expected = revision(instance)
    validating, resume, second_lock = Event(), Event(), Event()
    build_clients, file_lock = configure.build_clients, configure.FileLock

    def validate(settings):
        validating.set()
        assert resume.wait(5)
        return build_clients(settings)

    def lock(*args, **kwargs):
        if validating.is_set():
            second_lock.set()
        return file_lock(*args, **kwargs)

    monkeypatch.setattr(configure, "build_clients", validate)
    monkeypatch.setattr(configure, "FileLock", lock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(apply, instance, first_patch, expected)
        try:
            assert validating.wait(5)
            second = pool.submit(apply, instance, second_patch, expected)
            assert second_lock.wait(5)
        finally:
            resume.set()
        assert first.result(timeout=5) == 0
        assert second.result(timeout=5) == 1

    result = settings.read_settings(instance)
    assert result.names == ("보리",) and result.model == settings.DEFAULT_SETTINGS["model"]
    assert "설정이 변경되었습니다" in capsys.readouterr().err
    assert apply(instance, second_patch, revision(instance)) == 0
    assert settings.read_settings(instance).names == ("보리",)


@pytest.mark.parametrize("noop", [False, True])
def test_apply_detects_external_edit_during_validation(instance, monkeypatch, noop):
    original = revision(instance)
    path = instance / "voicechat.json"
    external = path.read_bytes() + b"\n"
    patch = write_patch(instance, {} if noop else {"name": "보리"})
    validate = configure.build_clients

    def edit_while_validating(settings):
        validate(settings)
        path.write_bytes(external)

    monkeypatch.setattr(configure, "build_clients", edit_while_validating)
    assert apply(instance, patch, original) == 1
    assert path.read_bytes() == external


def test_failure_to_preserve_owner_leaves_original(instance, monkeypatch):
    path = instance / "voicechat.json"
    original, info = settings.read_bounded_file(path)
    requested = SimpleNamespace(st_uid=info.st_uid + 1, st_gid=info.st_gid, st_mode=info.st_mode)

    def denied(fd, uid, gid):
        raise PermissionError

    monkeypatch.setattr(configure.os, "fchown", denied, raising=False)
    before = set(instance.iterdir())
    with pytest.raises(PermissionError):
        configure._replace(path, b"unused", original, requested)
    assert path.read_bytes() == original
    assert set(instance.iterdir()) == before
