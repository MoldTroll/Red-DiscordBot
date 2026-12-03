import errno
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import stat
import struct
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


@pytest.fixture
def supports_acl_change(instance):
    if sys.platform not in ("linux", "win32"):
        pytest.skip("이 플랫폼에서는 ACL을 보존하는 설정 변경을 지원하지 않습니다.")
    try:
        configure._access_acl(instance / "voicechat.json")
    except OSError as exc:
        if sys.platform == "linux" and exc.errno == errno.EOPNOTSUPP:
            pytest.skip("테스트 파일시스템에서 POSIX ACL 조회를 지원하지 않습니다.")
        raise


def revision(directory):
    return hashlib.sha256((directory / "voicechat.json").read_bytes()).hexdigest()


def apply(directory, patch, expected, *options):
    args = ["--directory", str(directory), "apply", "--patch", str(patch), "--expect", expected]
    return configure.main([*args, *options])


def write_patch(directory, changes, name="changes.json"):
    patch = directory / name
    patch.write_text(json.dumps(changes, ensure_ascii=False), encoding="utf-8")
    return patch


@pytest.mark.usefixtures("supports_acl_change")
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


@pytest.mark.usefixtures("supports_acl_change")
def test_text_only_check_and_apply_without_worker_tokens(instance, capsys):
    for field in ("stt_token_file", "tts_token_file"):
        (instance / settings.CREDENTIAL_FILES[field]).unlink()
    args = ["--directory", str(instance), "check"]
    assert configure.main([*args, "--text-only"]) == 0
    assert capsys.readouterr().out.strip() == "OK"
    assert configure.main(args) == 1
    before = revision(instance)
    original = json.loads((instance / "voicechat.json").read_bytes())
    changes = {
        "model": "example-model",
        "openai_key_file": "secrets/other.key",
        "budget_group": "separate-account",
    }
    (instance / changes["openai_key_file"]).write_text("example-key", encoding="utf-8")
    patch = write_patch(instance, changes)
    assert apply(instance, patch, before, "--text-only") == 0
    assert json.loads((instance / "voicechat.json").read_bytes()) == {**original, **changes}
    assert settings.read_budget_group(instance) == "separate-account"
    assert apply(instance, patch, before, "--text-only") == 1
    assert configure.main([*args, "--text-only"]) == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"model": "invalid model"},
        {"openai_key_file": "missing.key"},
        {"model": "example-model", "stt_url": "https://worker.example"},
        {"tts_token_file": "secrets/other.token"},
        {"openai_key": "example-key"},
    ],
)
def test_text_only_apply_rejects_invalid_or_unrelated_changes(instance, changes):
    before = revision(instance)
    assert apply(instance, write_patch(instance, changes), before, "--text-only") == 1
    assert revision(instance) == before


@pytest.mark.usefixtures("supports_acl_change")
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


@pytest.mark.usefixtures("supports_acl_change")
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
@pytest.mark.usefixtures("supports_acl_change")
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


@pytest.mark.usefixtures("supports_acl_change")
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


@pytest.mark.usefixtures("supports_acl_change")
def test_mode_change_during_flush_preserves_original(instance, monkeypatch):
    path = instance / "voicechat.json"
    original, info = settings.read_bounded_file(path)
    entries = set(instance.iterdir())
    fsync = os.fsync

    def change_mode(fd):
        fsync(fd)
        (temporary,) = set(instance.iterdir()) - entries
        temporary.chmod(stat.S_IREAD)

    monkeypatch.setattr(os, "fsync", change_mode)
    with pytest.raises(settings.SettingsError):
        configure._replace(path, b"unused", original, info)
    assert path.read_bytes() == original and path.stat().st_mode == info.st_mode
    assert set(instance.iterdir()) == entries


@pytest.mark.skipif(os.name != "nt", reason="Windows 보안 설명자 검사")
def test_windows_acl_preserved_and_custom_dacl_fails_closed(instance):
    config = instance / "voicechat.json"
    inherited = configure._access_acl(config)
    assert inherited
    assert apply(instance, write_patch(instance, {"name": "보리"}), revision(instance)) == 0
    assert configure._access_acl(config) == inherited

    patch = write_patch(instance, {"name": "초롱"})
    before = revision(instance)
    entries = set(instance.iterdir())
    # Windows에서 삭제 공유 없이 열린 파일은 다른 프로세스가 교체할 수 없다.
    with config.open("rb"):
        assert apply(instance, patch, before) == 1
    assert revision(instance) == before and configure._access_acl(config) == inherited
    assert set(instance.iterdir()) == entries

    # 테스트 파일의 LOCAL SERVICE SID에만 명시적 읽기 거부 권한을 추가한다.
    subprocess.run(
        ["icacls.exe", str(config), "/deny", "*S-1-5-19:(R)"], check=True, capture_output=True
    )
    explicit = configure._access_acl(config)
    assert explicit != inherited
    assert apply(instance, patch, before) == 1
    assert revision(instance) == before and configure._access_acl(config) == explicit
    assert set(instance.iterdir()) == entries


@pytest.mark.skipif(sys.platform != "linux", reason="Linux POSIX 접근 ACL 검사")
@pytest.mark.parametrize("inherited", [False, True])
def test_linux_access_acl_and_inherited_default(instance, inherited):
    config = instance / "voicechat.json"
    # Linux UAPI의 POSIX ACL xattr 버전 2. 소유자, 지정 사용자, 그룹, 마스크, 기타 순서.
    undefined = 0xFFFFFFFF
    entries = [
        (1, 6, undefined),
        (2, 4, os.getuid() + 1),
        (4, 0, undefined),
        (16, 4, undefined),
        (32, 0, undefined),
    ]
    acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
    try:
        if inherited:
            os.setxattr(instance, "system.posix_acl_default", acl)
        else:
            os.setxattr(config, configure._LINUX_ACL, acl)
    except OSError as exc:
        if exc.errno == errno.EOPNOTSUPP:
            pytest.skip("테스트 파일시스템에서 POSIX ACL을 지원하지 않습니다.")
        raise
    expected = configure._access_acl(config)
    assert inherited or expected == acl
    assert apply(instance, write_patch(instance, {"name": "보리"}), revision(instance)) == 0
    assert configure._access_acl(config) == expected


@pytest.mark.parametrize("result", ["copy", "remove", "denied", "ignored"])
def test_linux_acl_checked_before_replace(instance, monkeypatch, result):
    config = instance / "voicechat.json"
    before = revision(instance)
    expected = None if result == "remove" else b"named-user"
    observed = {"temporary": b"inherited-user"}

    def get_acl(path):
        return expected if path == config else observed["temporary"]

    def set_acl(path, name, value):
        assert path.parent == instance and path != config and not path.read_bytes()
        assert name == configure._LINUX_ACL
        if result == "denied":
            raise PermissionError
        if result != "ignored":
            observed["temporary"] = value

    chmod = os.chmod

    def checked_chmod(path, mode, **kwargs):
        # 상속 ACL의 접근 마스크는 원본 ACL이 준비된 뒤에만 넓힌다.
        if mode != stat.S_IWRITE:
            assert observed["temporary"] == expected
        return chmod(path, mode, **kwargs)

    monkeypatch.setattr(configure, "sys", SimpleNamespace(platform="linux", stderr=sys.stderr))
    monkeypatch.setattr(configure, "_access_acl", get_acl)
    monkeypatch.setattr(os, "chmod", checked_chmod)
    monkeypatch.setattr(os, "setxattr", set_acl, raising=False)
    monkeypatch.setattr(
        os, "removexattr", lambda path, name: set_acl(path, name, None), raising=False
    )
    code = apply(instance, write_patch(instance, {"name": "보리"}), before)
    if result in ("denied", "ignored"):
        assert code == 1 and revision(instance) == before
    else:
        assert code == 0 and observed["temporary"] == expected


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_unsupported_acl_check_refuses_changes_only(instance, monkeypatch, platform, capsys):
    before = revision(instance)

    def unsupported(path, attr):
        raise OSError(errno.EOPNOTSUPP, "mock-private-value")

    monkeypatch.setattr(configure, "sys", SimpleNamespace(platform=platform, stderr=sys.stderr))
    monkeypatch.setattr(os, "getxattr", unsupported, raising=False)
    args = ["--directory", str(instance)]
    assert configure.main([*args, "check"]) == 0 and capsys.readouterr().out.strip() == "OK"
    assert configure.main([*args, "revision"]) == 0 and capsys.readouterr().out.strip() == before
    assert apply(instance, write_patch(instance, {}), before) == 0
    assert apply(instance, write_patch(instance, {"name": "보리"}), before) == 1
    assert revision(instance) == before
