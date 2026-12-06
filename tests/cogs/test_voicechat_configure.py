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
from unittest.mock import AsyncMock, Mock

import pytest

from redbot.cogs.voicechat import character_directory, configure, services, settings


requires_character_management = pytest.mark.skipif(
    not character_directory.character_management_supported(), reason="Windows·Linux 캐릭터 관리 검사"
)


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


def apply(directory, patch, expected, *options):
    args = ["--directory", str(directory), "apply", "--patch", str(patch), "--expect", expected]
    return configure.main([*args, *options])


def write_patch(directory, changes, name="changes.json"):
    patch = directory / name
    patch.write_text(json.dumps(changes, ensure_ascii=False), encoding="utf-8")
    return patch


def test_two_characters_share_one_voice_policy_without_following_links(instance, monkeypatch):
    policy = instance / "shared.md"
    policy.write_text("  뒷말을 기다리세요.\n", encoding="utf-8-sig")
    other = instance / "other"
    other.mkdir()
    settings.initialize(other)
    profile = "당신은 보리입니다. [지침](../shared.md)"
    (other / "character.md").write_text(profile, encoding="utf-8")
    monkeypatch.delenv("RED_VOICECHAT_POLICY_FILE", raising=False)
    assert settings.read_settings(other).voice_policy == ""

    monkeypatch.setenv("RED_VOICECHAT_POLICY_FILE", str(policy))
    first, second = map(settings.read_settings, (instance, other))
    assert first.character != second.character == profile
    assert first.voice_policy == second.voice_policy == "뒷말을 기다리세요."
    assert settings.read_settings(other, text_only=True).voice_policy == ""
    policy.write_text("가" * 2000, encoding="utf-8")
    for directory, snapshot in ((instance, first), (other, second)):
        updated = settings.read_settings(directory)
        assert updated.character == snapshot.character
        assert updated.voice_policy == "가" * 2000
        assert snapshot.voice_policy == "뒷말을 기다리세요."


@pytest.mark.parametrize(
    "data",
    [b"", b" \n", b"\xff", b"x" * 2001, b"x" + b" " * (16 * 1024)],
    ids=["empty", "blank", "encoding", "characters", "bytes"],
)
def test_invalid_voice_policy_only_blocks_voice(instance, monkeypatch, data):
    policy = instance / "shared.md"
    policy.write_bytes(data)
    monkeypatch.setenv("RED_VOICECHAT_POLICY_FILE", str(policy))
    with pytest.raises(settings.SettingsError):
        settings.read_settings(instance)
    assert settings.read_settings(instance, text_only=True).voice_policy == ""


@pytest.mark.parametrize("case", ["empty", "relative", "extension", "missing", "directory"])
def test_voice_policy_path_validation_in_cli(instance, monkeypatch, capsys, case):
    monkeypatch.chdir(instance)
    (instance / "directory.md").mkdir()
    (instance / "relative.md").write_text("지침", encoding="utf-8")
    (instance / "other.txt").write_text("지침", encoding="utf-8")
    paths = {
        "empty": "",
        "relative": "relative.md",
        "extension": str(instance / "other.txt"),
        "missing": str(instance / "missing.md"),
        "directory": str(instance / "directory.md"),
    }
    monkeypatch.setenv("RED_VOICECHAT_POLICY_FILE", paths[case])
    args = ["--directory", str(instance), "check"]
    assert configure.main(args) == 1
    assert str(instance) not in capsys.readouterr().err
    assert configure.main([*args, "--text-only"]) == 0


@pytest.mark.parametrize("field", ["character", *settings.CREDENTIAL_FILES])
def test_voice_policy_cannot_be_character_or_credential(instance, monkeypatch, field):
    values = json.loads((instance / "voicechat.json").read_bytes())
    if field == "character":
        path = instance / "character.md"
    else:
        path = instance / "private.md"
        path.write_text("mock-private-value", encoding="utf-8")
        values[field] = path.name
    monkeypatch.setenv("RED_VOICECHAT_POLICY_FILE", str(path))
    with pytest.raises(settings.SettingsError) as exc:
        settings.read_settings(instance, values=values)
    assert str(path) not in str(exc.value) and "mock-private-value" not in str(exc.value)


@pytest.mark.parametrize("credential", [False, True])
def test_voice_policy_rejects_replacement_during_validation(instance, monkeypatch, credential):
    policy = instance / "shared.md"
    policy.write_text("교체 전 내용", encoding="utf-8")
    replacement = instance / "new.md"
    replacement.write_text("교체 후 내용", encoding="utf-8")
    monkeypatch.setenv("RED_VOICECHAT_POLICY_FILE", str(policy))
    values = json.loads((instance / "voicechat.json").read_bytes())
    if credential:
        values["openai_key_file"] = policy.name
    read = settings.read_bounded_file

    def replace_after_read(path, **kwargs):
        result = read(path, **kwargs)
        if path == policy:
            replacement.replace(policy)
        return result

    monkeypatch.setattr(settings, "read_bounded_file", replace_after_read)
    with pytest.raises(settings.SettingsError):
        settings.read_settings(instance, values=values)
    # 인증 경로와 같으면 읽기 전에 거부하고, 일반 지침은 교체를 감지한다.
    assert replacement.exists() == credential


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_linked_voice_policy_is_rejected(instance, monkeypatch, link):
    policy = instance / "shared.md"
    target = instance / "target.md"
    target.write_text("다른 지침", encoding="utf-8")
    if link == "symlink":
        try:
            policy.symlink_to(target)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Windows 심볼릭 링크 생성 권한이 필요합니다.")
            raise
    else:
        policy.hardlink_to(target)
    monkeypatch.setenv("RED_VOICECHAT_POLICY_FILE", str(policy))
    with pytest.raises(settings.SettingsError):
        settings.read_settings(instance)


async def test_voice_policy_snapshot_only_in_voice_instructions(instance, monkeypatch):
    from .test_voicechat_services import model_response

    policy = instance / "shared.md"
    rule = "전사가 어색하면 같은 화자의 앞선 말을 참고하세요."
    policy.write_text(rule, encoding="utf-8")
    monkeypatch.setenv("RED_VOICECHAT_POLICY_FILE", str(policy))
    loaded = settings.read_settings(instance)
    budget = Mock(group=loaded.budget_group)
    engine = settings.build_clients(loaded, budget=budget).engine
    policy.unlink()
    request = AsyncMock(
        side_effect=[
            json.dumps(model_response({"reply": None, "end": False})).encode(),
            json.dumps(model_response({"text": "안녕", "tone": "happy"})).encode(),
        ]
    )
    monkeypatch.setattr(services, "_request", request)
    turns = [services.Turn("A", "12:00", "그러면은")]
    await engine.respond_voice(loaded.character, turns, names=loaded.names, followup=True)
    await engine.respond(loaded.character, turns)
    voice, text = [call.kwargs["json"] for call in request.await_args_list]
    assert voice["instructions"].count(rule) == 1
    assert rule not in voice["input"]
    assert rule not in json.dumps(text, ensure_ascii=False)
    assert loaded.character in voice["instructions"] and loaded.character in text["instructions"]
    assert budget.reserve.call_args_list[0].args[1] >= len(json.dumps(voice, ensure_ascii=True))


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


def test_timing_query_includes_legacy_defaults_without_reading_tokens(instance, capsys):
    config = instance / "voicechat.json"
    values = json.loads(config.read_bytes())
    for key in settings.TIMING_LIMITS:
        values.pop(key)
    config.write_text(json.dumps(values), encoding="utf-8")
    for name in settings.CREDENTIAL_FILES.values():
        (instance / name).unlink()
    before = revision(instance)
    assert configure.main(["--directory", str(instance), "timing"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "revision": before,
        "cooldown_seconds": 3,
        "followup_seconds": 45,
        "split_wait_seconds": 1,
    }
    assert settings.read_settings(instance).timing == settings.DialogueTiming()
    assert revision(instance) == before


@pytest.mark.usefixtures("supports_acl_change")
def test_timing_command_and_json_patch_preserve_each_others_changes(instance, capsys):
    config = instance / "voicechat.json"
    initial = json.loads(config.read_bytes())
    before = revision(instance)
    args = ["--directory", str(instance), "timing", "--cooldown-seconds", "0"]
    assert configure.main(args) == 1
    assert configure.main([*args, "--expect", before]) == 0
    assert capsys.readouterr().out.strip() == revision(instance)
    changes = {"followup_seconds": 120, "split_wait_seconds": 0.25}
    patch = write_patch(instance, changes)
    assert apply(instance, patch, before) == 1
    assert apply(instance, patch, revision(instance), "--text-only") == 1
    assert apply(instance, patch, revision(instance)) == 0
    assert configure.main([*args, "--expect", before]) == 1
    assert json.loads(config.read_bytes()) == {**initial, "cooldown_seconds": 0, **changes}
    assert settings.read_settings(instance).timing == settings.DialogueTiming(0, 120, 0.25)
    assert settings.DialogueTiming(60, 0, 0).followup_seconds == 0


@pytest.mark.parametrize(
    "field, value",
    [
        ("cooldown_seconds", 61),
        ("cooldown_seconds", -0.1),
        ("cooldown_seconds", False),
        ("followup_seconds", 121),
        ("followup_seconds", None),
        ("followup_seconds", "45"),
        ("split_wait_seconds", 1.01),
        ("split_wait_seconds", True),
        ("split_wait_seconds", float("nan")),
        ("split_wait_seconds", float("inf")),
        ("cooldown_seconds", 10**400),
    ],
)
def test_invalid_timing_never_replaces_settings(instance, field, value):
    before = revision(instance)
    with pytest.raises(settings.SettingsError):
        settings.DialogueTiming(**{field: value})
    assert apply(instance, write_patch(instance, {field: value}), before) == 1
    assert revision(instance) == before


@pytest.mark.usefixtures("supports_acl_change")
def test_timing_command_rejects_nan_and_repairs_invalid_boolean(instance):
    config = instance / "voicechat.json"
    values = json.loads(config.read_bytes())
    values["cooldown_seconds"] = False
    config.write_text(json.dumps(values), encoding="utf-8")
    before = revision(instance)
    args = ["--directory", str(instance), "timing", "--expect", before, "--cooldown-seconds"]
    assert configure.main([*args, "nan"]) == 1
    assert revision(instance) == before
    assert settings.read_settings(instance, text_only=True).timing == settings.DialogueTiming()
    assert configure.main([*args, "0"]) == 0
    assert settings.read_settings(instance).timing.cooldown_seconds == 0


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
        rb'{"aliases":["\u200B"]}',
        rb'{"name":"\u202Eabc"}',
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
        "invisible-alias",
        "direction-control",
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
    from redbot.cogs.voicechat.text import _load_character

    config = instance / "voicechat.json"
    values = json.loads(config.read_bytes())
    values["aliases"] = ["++"]
    config.write_text(json.dumps(values), encoding="utf-8")
    assert settings.read_settings(instance).names[-1] == "++"
    values["aliases"].append("...")
    config.write_text(json.dumps(values), encoding="utf-8")
    with pytest.raises(settings.SettingsError):
        settings.read_settings(instance)
    assert _load_character(instance, None, None)[0]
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


@pytest.mark.skipif(os.name != "nt", reason="Windows EFS 보호 속성 검사")
def test_windows_character_rejects_efs_before_creating_temporary(instance, monkeypatch):
    path = instance / "character.md"
    original, before = configure.read_character(instance)
    original_stat = Path.stat

    def encrypted_target(self, *args, **kwargs):
        info = original_stat(self, *args, **kwargs)
        if self == path and kwargs.get("follow_symlinks", True):
            return SimpleNamespace(
                st_file_attributes=info.st_file_attributes | stat.FILE_ATTRIBUTE_ENCRYPTED
            )
        return info

    def reject_temporary(*args, **kwargs):
        pytest.fail("EFS 파일의 임시 평문 파일을 생성했습니다.")

    monkeypatch.setattr(Path, "stat", encrypted_target)
    monkeypatch.setattr(configure.tempfile, "NamedTemporaryFile", reject_temporary)
    with pytest.raises(settings.SettingsError, match="EFS"):
        configure.apply_character(instance, b"updated", before)
    assert path.read_bytes() == original


@pytest.mark.skipif(os.name != "nt", reason="Windows 필수 무결성 레이블 검사")
def test_windows_character_keeps_explicit_integrity_label_without_writing_temporary(
    instance, monkeypatch
):
    path = instance / "character.md"
    original, before = configure.read_character(instance)
    inherited = configure._access_acl(path)
    subprocess.run(
        ["icacls.exe", str(path), "/setintegritylevel", "L"], check=True, capture_output=True
    )
    labeled = configure._access_acl(path)
    assert labeled != inherited
    create = configure.tempfile.NamedTemporaryFile

    def observe_temporary(*args, **kwargs):
        stream = create(*args, **kwargs)
        stream.write = lambda data: pytest.fail("무결성 레이블 검사 전에 임시 파일에 썼습니다.")
        return stream

    monkeypatch.setattr(configure.tempfile, "NamedTemporaryFile", observe_temporary)
    with pytest.raises(settings.SettingsError):
        configure.apply_character(instance, b"updated", before)
    assert path.read_bytes() == original and configure._access_acl(path) == labeled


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


@pytest.mark.parametrize("platform", ["darwin", "freebsd14"])
def test_unsupported_character_management_preserves_host_edits(
    instance, monkeypatch, capsys, platform
):
    monkeypatch.setattr(character_directory, "sys", SimpleNamespace(platform=platform))
    path = instance / "character.md"
    path.write_text("호스트에서 편집한 성격", encoding="utf-8")
    args = ["--directory", str(instance)]

    def unexpected_open(*args, **kwargs):
        pytest.fail("지원하지 않는 호스트에서 관리용 핸들을 열었습니다.")

    with monkeypatch.context() as handles:
        handles.setattr(character_directory.os, "open", unexpected_open)
        handles.setattr(character_directory, "_windows_directory", unexpected_open)
        with pytest.raises(settings.SettingsError, match="Windows와 Linux"):
            configure.read_character(instance)
        for action in (["revision"], ["apply", "--file", str(path), "--expect", "0" * 64]):
            assert configure.main([*args, "character", *action]) == 1
            out, err = capsys.readouterr()
            assert not out and "Windows와 Linux" in err

    assert settings.read_settings(instance).character == "호스트에서 편집한 성격"
    assert configure.main([*args, "check"]) == 0
    assert not (instance / "character.md.lock").exists()


@pytest.mark.usefixtures("supports_acl_change")
def test_character_cli_round_trip_without_workers_or_settings(instance, tmp_path_factory, capsys):
    path = instance / "character.md"
    other = tmp_path_factory.mktemp("other-instance")
    settings.initialize(other)
    other_character = (other / "character.md").read_bytes()
    (instance / "voicechat.json").unlink()
    for name in settings.CREDENTIAL_FILES.values():
        (instance / name).unlink()
    original, before = configure.read_character(instance)
    assert original == path.read_bytes() and before == hashlib.sha256(original).hexdigest()
    args = ["--directory", str(instance), "character"]
    assert configure.main([*args, "revision"]) == 0
    assert capsys.readouterr().out.strip() == before
    acl = configure._access_acl(path)
    metadata = path.stat()
    new = instance / "edited.MD"
    data = ("\ufeff # 봄\r\n" + "가" * 4091 + "\r\n ").encode()
    new.write_bytes(data)
    after = hashlib.sha256(data).hexdigest()
    change = [*args, "apply", "--file", str(new), "--expect"]
    assert configure.main([*change, before.upper()]) == 0
    assert capsys.readouterr().out.strip() == after
    assert configure.read_character(instance) == (data, after)
    assert configure._access_acl(path) == acl
    assert configure._metadata(path.stat()) == configure._metadata(metadata)
    assert configure.main([*change, after]) == 0
    assert configure.main([*change, before]) == 1
    assert "변경되었습니다" in capsys.readouterr().err
    assert (other / "character.md").read_bytes() == other_character
    assert not (instance / "voicechat.json").exists()


@pytest.mark.parametrize(
    "data",
    [b"", b" \r\n\t", b"\xef\xbb\xbf", b"\xffprivate-value", b"x" * 4097, b" " * 16384 + b"x"],
    ids=["empty", "whitespace", "bom-only", "encoding", "characters", "bytes"],
)
@requires_character_management
def test_invalid_character_never_replaces_file_or_exposes_contents(instance, capsys, data):
    original, before = configure.read_character(instance)
    new = instance / "private-path.md"
    new.write_bytes(data)
    args = [
        "--directory",
        str(instance),
        "character",
        "apply",
        "--file",
        str(new),
        "--expect",
        before,
    ]
    assert configure.main(args) == 1
    assert configure.read_character(instance) == (original, before)
    out, err = capsys.readouterr()
    assert not out and err
    assert all(value not in err for value in (str(instance), new.name, "private-value"))


@pytest.mark.usefixtures("supports_acl_change")
def test_character_repair_and_extension_checks(instance, capsys):
    path = instance / "character.md"
    path.write_bytes(b"\xff")
    with pytest.raises(settings.SettingsError):
        configure.read_character(instance)
    with pytest.raises(settings.SettingsError):
        settings.read_settings(instance)
    before = configure.character_revision(instance)
    assert before == hashlib.sha256(b"\xff").hexdigest()
    other = instance / "private.json"
    other.write_text("private-value", encoding="utf-8")
    args = [
        "--directory",
        str(instance),
        "character",
        "apply",
        "--file",
        str(other),
        "--expect",
        before,
    ]
    assert configure.main(args) == 1
    assert path.read_bytes() == b"\xff"
    assert "private" not in capsys.readouterr().err
    for data in (b"x" * 4096, "\U0001f338".encode() * 4096):
        before = configure.apply_character(instance, data, before)
        assert configure.read_character(instance) == (data, before)
        assert settings.read_settings(instance).character == data.decode()


@pytest.mark.usefixtures("supports_acl_change")
def test_character_edits_from_the_same_revision_preserve_one_writer(instance):
    before = configure.character_revision(instance)

    def write(data):
        try:
            return configure.apply_character(instance, data, before)
        except configure.RevisionChanged:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(write, (b"one", b"two")))
    data, after = configure.read_character(instance)
    assert results.count(None) == 1
    assert after in results and data in (b"one", b"two")


@pytest.mark.usefixtures("supports_acl_change")
def test_character_directory_move_during_save_preserves_other_instance(tmp_path, monkeypatch):
    directory, moved, other = (tmp_path / name for name in ("instance", "moved", "other"))
    for target in (directory, other):
        target.mkdir()
        settings.initialize(target)
    original, revision = configure.read_character(directory)
    fsync = os.fsync

    def redirect_after_flush(fd):
        fsync(fd)
        if os.name == "nt":
            # Windows에서는 작업 동안 열린 디렉터리를 옮길 수 없다.
            with pytest.raises(PermissionError):
                directory.rename(moved)
        else:
            directory.rename(moved)
            directory.symlink_to(other, target_is_directory=True)

    monkeypatch.setattr(os, "fsync", redirect_after_flush)
    if os.name == "nt":
        configure.apply_character(directory, b"new", revision)
        assert (directory / "character.md").read_bytes() == b"new"
    else:
        with pytest.raises(settings.SettingsError, match="디렉터리"):
            configure.apply_character(directory, b"new", revision)
        assert (moved / "character.md").read_bytes() == original
    assert (other / "character.md").read_bytes() == original


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
@requires_character_management
def test_character_links_cannot_be_downloaded_or_replaced(instance, tmp_path_factory, link):
    path = instance / "character.md"
    private = tmp_path_factory.mktemp("other-data") / "credentials"
    private.write_bytes(b"private-value")
    path.unlink()
    if link == "symlink":
        try:
            path.symlink_to(private)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Windows 심볼릭 링크 생성 권한이 필요합니다.")
            raise
    else:
        path.hardlink_to(private)
    for read in (configure.read_character, configure.character_revision):
        with pytest.raises(settings.SettingsError):
            read(instance)
    with pytest.raises(settings.SettingsError):
        configure.apply_character(
            instance, b"new", hashlib.sha256(private.read_bytes()).hexdigest()
        )
    assert path.samefile(private) and private.read_bytes() == b"private-value"


@pytest.mark.skipif(os.name != "nt", reason="Windows 재분석 지점 검사")
def test_character_rejects_windows_junction(instance, tmp_path_factory):
    import _winapi

    path = instance / "character.md"
    private = tmp_path_factory.mktemp("private-directory")
    path.unlink()
    _winapi.CreateJunction(str(private), str(path))
    assert path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
    with pytest.raises(settings.SettingsError):
        configure.read_character(instance)
    with pytest.raises(settings.SettingsError):
        configure.apply_character(instance, b"new", "0" * 64)
    assert path.samefile(private)


@pytest.mark.parametrize("is_download", [False, True])
@requires_character_management
def test_character_checks_opened_file_identity(instance, monkeypatch, is_download):
    path = instance / "character.md"
    private = instance / "private"
    private.write_bytes(b"private-value")
    windows = os.name == "nt"
    open_fd = settings._open_windows_single_file if windows else os.open

    def swapped_file(filename, *args, **kwargs):
        return open_fd(private if Path(filename).name == path.name else filename, *args, **kwargs)

    if windows:
        monkeypatch.setattr(settings, "_open_windows_single_file", swapped_file)
    else:
        monkeypatch.setattr(os, "open", swapped_file)
    with pytest.raises(settings.SettingsError, match="변경되었습니다"):
        if is_download:
            configure.read_character(instance)
        else:
            configure.apply_character(
                instance, b"new", hashlib.sha256(private.read_bytes()).hexdigest()
            )
    assert private.read_bytes() == b"private-value"


@pytest.mark.skipif(os.name != "nt", reason="Windows 읽기 핸들의 삭제 공유 검사")
def test_character_download_detects_external_rename_while_handle_is_open(instance, monkeypatch):
    path = instance / "character.md"
    replacement = instance / "new.md"
    replacement.write_bytes(b"updated")
    original_stat = path.stat()
    fstat = os.fstat

    def replace_after_handle_check(fd):
        metadata = fstat(fd)
        if os.path.samestat(metadata, original_stat):
            path.rename(instance / "previous.md")
            os.replace(replacement, path)
        return metadata

    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", replace_after_handle_check)
        with pytest.raises(settings.SettingsError, match="변경되었습니다"):
            configure.read_character(instance)
    assert configure.read_character(instance) == (
        b"updated",
        hashlib.sha256(b"updated").hexdigest(),
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows 읽기 중 관리 명령의 원자 교체 검사")
@pytest.mark.parametrize("read", [configure.read_character, configure.character_revision])
def test_windows_character_writer_waits_for_open_reader(instance, monkeypatch, read):
    path = instance / "character.md"
    original, before = configure.read_character(instance)
    original_stat = path.stat()
    opened, resume_reader, writer_attempted = Event(), Event(), Event()
    fstat, replace = os.fstat, os.replace

    def pause_open_reader(fd):
        metadata = fstat(fd)
        if not opened.is_set() and os.path.samestat(metadata, original_stat):
            opened.set()
            assert resume_reader.wait(5)
        return metadata

    def watch_writer(source, destination):
        try:
            return replace(source, destination)
        except PermissionError as exc:
            assert exc.winerror in (5, 32) and destination == path
            writer_attempted.set()
            raise

    monkeypatch.setattr(os, "fstat", pause_open_reader)
    monkeypatch.setattr(os, "replace", watch_writer)
    with ThreadPoolExecutor(max_workers=2) as pool:
        reader = pool.submit(read, instance)
        try:
            assert opened.wait(5)
            writer = pool.submit(configure.apply_character, instance, b"updated", before)
            assert writer_attempted.wait(5)
            assert not writer.done()
        finally:
            resume_reader.set()
        expected = (original, before) if read is configure.read_character else before
        assert reader.result(timeout=5) == expected
        assert writer.result(timeout=5) == hashlib.sha256(b"updated").hexdigest()
    assert path.read_bytes() == b"updated"


@pytest.mark.skipif(os.name != "nt", reason="Windows 파일 교체 재시도의 충돌 검사")
@pytest.mark.parametrize("edit", ["contents", "label", "credential"])
def test_windows_character_rechecks_changes_before_retry(instance, monkeypatch, edit):
    path = instance / "character.md"
    original, before = configure.read_character(instance)
    replace = os.replace
    with path.open("rb") as hold:

        def concurrent_edit(source, destination):
            try:
                replace(source, destination)
            except PermissionError:
                hold.close()
                if edit == "contents":
                    path.write_bytes(b"external")
                elif edit == "label":
                    subprocess.run(
                        ["icacls.exe", str(path), "/setintegritylevel", "L"],
                        check=True,
                        capture_output=True,
                    )
                else:
                    write_patch(instance, {"openai_key_file": path.name}, "voicechat.json")
                raise

        monkeypatch.setattr(os, "replace", concurrent_edit)
        error = settings.SettingsError if edit == "credential" else configure.RevisionChanged
        with pytest.raises(error):
            configure.apply_character(instance, b"updated", before)
    assert path.read_bytes() == (b"external" if edit == "contents" else original)


@pytest.mark.skipif(os.name != "nt", reason="Windows 디렉터리의 파일 생성 권한 검사")
def test_windows_read_only_directory_allows_character_download_and_revision(instance):
    original, before = configure.read_character(instance)
    sid = "*S-1-1-0"
    subprocess.run(
        ["icacls.exe", str(instance), "/deny", f"{sid}:(WD,AD)"], check=True, capture_output=True
    )
    try:
        with pytest.raises(PermissionError):
            (instance / "denied").touch()
        assert configure.read_character(instance) == (original, before)
        assert configure.character_revision(instance) == before
        assert not (instance / "character.md.lock").exists()
    finally:
        subprocess.run(
            ["icacls.exe", str(instance), "/remove:d", sid], check=True, capture_output=True
        )


@pytest.mark.skipif(os.name != "nt", reason="Windows 캐릭터 잠금 파일의 충돌 검사")
@pytest.mark.parametrize("exists", [False, True])
def test_character_refuses_lock_path_used_for_credentials(instance, exists):
    lock_path = instance / "character.md.lock"
    if exists:
        lock_path.write_bytes(b"example-private-value")
        acl = configure._access_acl(lock_path)
    write_patch(instance, {"tts_token_file": "secrets/../character.md.lock"}, "voicechat.json")
    original, before = configure.read_character(instance)
    with pytest.raises(settings.SettingsError, match="인증 파일"):
        configure.apply_character(instance, b"updated", before)
    assert (instance / "character.md").read_bytes() == original
    assert lock_path.exists() == exists
    if exists:
        assert (
            lock_path.read_bytes() == b"example-private-value"
            and configure._access_acl(lock_path) == acl
        )


@pytest.mark.skipif(os.name != "nt", reason="Windows 캐릭터 잠금 파일 보존 검사")
def test_character_write_keeps_preexisting_lock_file(instance):
    lock_path = instance / "character.md.lock"
    lock_path.write_bytes(b"unrelated document")
    original = lock_path.stat()
    acl = configure._access_acl(lock_path)
    before = configure.character_revision(instance)
    configure.apply_character(instance, b"updated", before)
    assert lock_path.read_bytes() == b"unrelated document"
    assert os.path.samestat(original, lock_path.stat()) and configure._access_acl(lock_path) == acl


def assert_character_access_refused(directory, message):
    path = directory / "character.md"
    original = path.read_bytes()
    before = hashlib.sha256(original).hexdigest()
    for read in (configure.read_character, configure.character_revision):
        with pytest.raises(settings.SettingsError, match=message):
            read(directory)
    with pytest.raises(settings.SettingsError, match=message):
        configure.apply_character(directory, b"new", before)
    assert path.read_bytes() == original


@pytest.mark.parametrize("field", settings.CREDENTIAL_FILES)
@pytest.mark.parametrize("absolute", [False, True])
@requires_character_management
def test_character_management_refuses_configured_credential(instance, field, absolute, capsys):
    path = instance / "character.md"
    path.write_bytes(b"example-private-value")
    alias = str(instance / "secrets" / ".." / path.name) if absolute else path.name
    write_patch(instance, {field: alias}, "voicechat.json")
    assert_character_access_refused(instance, "인증 파일")
    assert configure.main(["--directory", str(instance), "character", "revision"]) == 1
    captured = capsys.readouterr()
    assert not captured.out and captured.err
    assert "example-private-value" not in captured.err and str(instance) not in captured.err


@requires_character_management
def test_character_management_refuses_credential_directory_alias(instance, tmp_path_factory):
    alias = tmp_path_factory.mktemp("credential-directory") / "alias"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(instance), str(alias))
    else:
        alias.symlink_to(instance, target_is_directory=True)
    write_patch(instance, {"openai_key_file": str(alias / "character.md")}, "voicechat.json")
    assert_character_access_refused(instance, "인증 파일")


@pytest.mark.parametrize("link", ["hardlink", "symlink"])
@requires_character_management
def test_character_management_refuses_alias_from_config_file(instance, link):
    configuration = instance / "voicechat.json"
    character = instance / "character.md"
    character.write_text("{}", encoding="utf-8")
    configuration.unlink()
    if link == "hardlink":
        configuration.hardlink_to(character)
    else:
        try:
            configuration.symlink_to(character)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Windows 심볼릭 링크 생성 권한이 필요합니다.")
            raise
    assert_character_access_refused(instance, "JSON 설정")


@pytest.mark.parametrize("read", [configure.read_character, configure.character_revision])
@requires_character_management
def test_character_management_rechecks_credential_paths_after_read(instance, monkeypatch, read):
    read_file = configure.read_bounded_file

    def update_after_read(path, **options):
        result = read_file(path, **options)
        if path.name == "character.md":
            write_patch(instance, {"stt_token_file": path.name}, "voicechat.json")
        return result

    monkeypatch.setattr(configure, "read_bounded_file", update_after_read)
    with pytest.raises(settings.SettingsError, match="인증 파일"):
        read(instance)


@pytest.mark.usefixtures("supports_acl_change")
def test_character_apply_rechecks_credential_paths_before_replacement(instance, monkeypatch):
    character = instance / "character.md"
    original, before = configure.read_character(instance)
    fsync = os.fsync

    def update_after_flush(fd):
        fsync(fd)
        write_patch(instance, {"tts_token_file": character.name}, "voicechat.json")

    monkeypatch.setattr(os, "fsync", update_after_flush)
    with pytest.raises(settings.SettingsError, match="인증 파일"):
        configure.apply_character(instance, b"new", before)
    assert character.read_bytes() == original


@pytest.mark.usefixtures("supports_acl_change")
def test_unavailable_credential_path_does_not_block_character_management(instance, monkeypatch):
    (instance / "unavailable").write_bytes(b"file")
    if os.name == "nt":
        (instance / "character.md.lock").touch()
    candidate = "unavailable/sub/absent.key"
    write_patch(instance, {"openai_key_file": candidate}, "voicechat.json")
    original, before = configure.read_character(instance)
    assert configure.character_revision(instance) == before
    after = configure.apply_character(instance, b"updated", before)
    assert configure.read_character(instance) == (b"updated", after)

    # 식별자를 확인할 권한이 없으면 인증 파일과 다른 파일인지 단정할 수 없다.
    path_stat = Path.stat

    def denied(path, *args, **kwargs):
        if path.name == "absent.key":
            raise PermissionError()
        return path_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", denied)
    for read in (configure.read_character, configure.character_revision):
        with pytest.raises(PermissionError):
            read(instance)
    with pytest.raises(PermissionError):
        configure.apply_character(instance, original, after)
    assert (instance / "character.md").read_bytes() == b"updated"


@pytest.mark.parametrize("field", settings.CREDENTIAL_FILES)
@requires_character_management
def test_json_apply_refuses_new_character_credential(instance, field, capsys):
    before = revision(instance)
    patch = write_patch(instance, {field: "character.md"})
    assert apply(instance, patch, before) == 1
    assert revision(instance) == before
    captured = capsys.readouterr()
    assert not captured.out and captured.err and str(instance) not in captured.err


@pytest.mark.skipif(os.name != "nt", reason="Windows 캐릭터 쓰기의 잠금 파일 검사")
def test_json_apply_refuses_character_lock_as_credential(instance):
    before = revision(instance)
    lock_path = instance / "character.md.lock"
    lock_path.write_text("mock-value", encoding="utf-8")
    patch = write_patch(instance, {"openai_key_file": lock_path.name})
    assert apply(instance, patch, before, "--text-only") == 1
    assert revision(instance) == before and lock_path.read_bytes() == b"mock-value"


@pytest.mark.usefixtures("supports_acl_change")
def test_json_apply_can_fix_one_of_several_existing_credential_aliases(instance):
    configuration = instance / "voicechat.json"
    raw = json.loads(configuration.read_bytes())
    raw.update(stt_token_file="character.md", openai_key_file="character.md")
    configuration.write_text(json.dumps(raw), encoding="utf-8")
    key_path = settings.CREDENTIAL_FILES["openai_key_file"]
    patch = write_patch(instance, {"openai_key_file": key_path})
    assert apply(instance, patch, revision(instance), "--text-only") == 0
    updated = json.loads(configuration.read_bytes())
    assert updated["stt_token_file"] == "character.md"
    assert updated["openai_key_file"] == key_path


@pytest.mark.parametrize("protected", ["voicechat.json", *settings.CREDENTIAL_FILES])
@requires_character_management
def test_character_cli_rejects_protected_markdown_source(instance, protected, monkeypatch, capsys):
    original, revision = configure.read_character(instance)
    source = instance / "private.md"
    if protected == "voicechat.json":
        source.hardlink_to(instance / "voicechat.json")
    else:
        source.write_bytes(b"example-private-value")
        write_patch(instance, {protected: source.name}, "voicechat.json")
    read_file = configure.read_bounded_file

    def read_other_files(path, **options):
        assert path != source
        return read_file(path, **options)

    monkeypatch.setattr(configure, "read_bounded_file", read_other_files)
    args = ["--directory", str(instance), "character", "apply", "--file", str(source), "--expect"]
    assert configure.main([*args, revision]) == 1
    assert (instance / "character.md").read_bytes() == original
    captured = capsys.readouterr()
    assert not captured.out and captured.err
    assert "example-private-value" not in captured.err and str(source) not in captured.err


@requires_character_management
def test_character_cli_rechecks_source_after_read(instance, monkeypatch):
    original, revision = configure.read_character(instance)
    source = instance / "edit.md"
    source.write_bytes(b"example-value")
    read_file = configure.read_bounded_file

    def assign_credential_after_read(path, **options):
        data = read_file(path, **options)
        if path == source:
            write_patch(instance, {"openai_key_file": source.name}, "voicechat.json")
        return data

    monkeypatch.setattr(configure, "read_bounded_file", assign_credential_after_read)
    args = ["--directory", str(instance), "character", "apply", "--file", str(source), "--expect"]
    assert configure.main([*args, revision]) == 1
    assert (instance / "character.md").read_bytes() == original


@pytest.mark.usefixtures("supports_acl_change")
def test_phonetic_settings_use_same_checks_and_preserve_existing_values(instance):
    config = instance / "voicechat.json"
    original = json.loads(config.read_bytes())
    original.pop("phonetic_names")
    config.write_text(json.dumps(original), encoding="utf-8")
    assert settings.read_settings(instance).phonetic_names == ()
    before = revision(instance)
    change = {"phonetic_names": ["별램비"]}
    assert apply(instance, write_patch(instance, change), before) == 0
    assert json.loads(config.read_bytes()) == {**original, **change}
    assert settings.read_settings(instance).phonetic_names == ("별램비",)
    assert apply(instance, write_patch(instance, {"phonetic_names": []}), before) == 1


@pytest.mark.parametrize("invalid", [True, "별램비", ["별램"], ["abc"], ["가" * 33], ["별램비"] * 18])
def test_invalid_phonetic_setting_does_not_block_text(instance, invalid):
    before = revision(instance)
    change = {"phonetic_names": invalid}
    assert apply(instance, write_patch(instance, change), before) == 1
    assert before == revision(instance)
    raw = {**json.loads((instance / "voicechat.json").read_bytes()), **change}
    with pytest.raises(settings.SettingsError):
        settings.read_settings(instance, values=raw)
    assert settings.read_settings(instance, values=raw, text_only=True).phonetic_names == ()
