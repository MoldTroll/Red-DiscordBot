"""음성 대화 인스턴스 설정을 검사하고 지정한 버전에 부분 변경을 적용한다."""

import argparse
from contextlib import closing
from dataclasses import asdict
import errno
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import time

from filelock import FileLock

from redbot.core import data_manager

from .budget import BudgetError, BudgetLedger, budget_directory
from .budget_admin import budget_report
from .character_directory import (
    CharacterDirectory,
    UnsupportedCharacterPlatform,
    character_directory,
    character_lock,
    character_management_supported,
    check_lock_credentials,
)
from .response_rules import KINDS, read_rules
from .services import ServiceError
from .settings import (
    CREDENTIAL_FILES,
    MAX_FILE_BYTES,
    TIMING_DEFAULTS,
    TIMING_LIMITS,
    SettingsError,
    build_clients,
    build_engine,
    credential_paths,
    default_character,
    parse_character,
    read_budget_group,
    read_bounded_file,
    read_settings,
)


class RevisionChanged(Exception):
    """다른 작성자가 먼저 설정을 변경했다."""


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # 인자에 잘못 입력한 경로나 인증 정보를 오류 출력에 되풀이하지 않는다.
        self.exit(2, "인자를 확인하세요. 사용법은 --help로 볼 수 있습니다.\n")


def _object(data: bytes) -> dict:
    values = json.loads(data.decode("utf-8-sig"))
    if not isinstance(values, dict):
        raise SettingsError("JSON 객체가 필요합니다.")
    return values


def _metadata(info: os.stat_result):
    return info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)


def _confirm(path: Path, original: bytes, metadata: os.stat_result, *, single_file: bool = False):
    current, info = read_bounded_file(path, single_file=single_file)
    if current != original or _metadata(info) != _metadata(metadata):
        raise RevisionChanged
    if single_file and not os.path.samestat(info, metadata):
        raise RevisionChanged


_LINUX_ACL = "system.posix_acl_access"


def _access_acl(path: Path) -> bytes | None:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        # 파일별 EFS 키를 임시 파일로 옮길 수 없으므로 평문 바이트를 쓰기 전에 중단한다.
        if path.stat().st_file_attributes & stat.FILE_ATTRIBUTE_ENCRYPTED:
            raise SettingsError("EFS로 암호화된 파일은 이 도구로 교체할 수 없습니다.")
        get_security = ctypes.WinDLL("advapi32", use_last_error=True).GetFileSecurityW
        get_security.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.LPDWORD,
        )
        get_security.restype = wintypes.BOOL
        # 소유자, 그룹, DACL과 SACL의 필수 무결성 레이블까지 같은지 비교한다.
        fields = 0x1 | 0x2 | 0x4 | 0x10
        needed = wintypes.DWORD()
        get_security(str(path), fields, None, 0, ctypes.byref(needed))
        if ctypes.get_last_error() != 122 or not needed.value:
            raise ctypes.WinError(ctypes.get_last_error())
        buffer = ctypes.create_string_buffer(needed.value)
        if not get_security(str(path), fields, buffer, len(buffer), ctypes.byref(needed)):
            raise ctypes.WinError(ctypes.get_last_error())
        return buffer.raw[: needed.value]
    if sys.platform != "linux":
        raise SettingsError("이 플랫폼에서 원본 파일의 접근 권한을 검증할 수 없습니다.")
    try:
        return os.getxattr(path, _LINUX_ACL)
    except OSError as exc:
        if exc.errno != errno.ENODATA:
            raise
        return None


def _prepare_acl(temporary: Path, acl: bytes | None):
    if _access_acl(temporary) == acl:
        return
    if sys.platform == "linux":
        if acl is None:
            # 원본에 없는 이름별 접근 권한을 상위 디렉터리에서 물려받았을 수 있다.
            os.removexattr(temporary, _LINUX_ACL)
        else:
            os.setxattr(temporary, _LINUX_ACL, acl)
        if _access_acl(temporary) == acl:
            return
    raise SettingsError("원본 파일의 접근 제어 목록을 보존할 수 없습니다.")


def _replace(
    path: Path,
    data: bytes,
    original: bytes,
    metadata: os.stat_result,
    *,
    single_file: bool = False,
    check_directory=None,
):
    acl = _access_acl(path)
    temporary = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temporary_path = Path(temporary.name)
    try:
        with temporary:
            fd = temporary.fileno()
            if hasattr(os, "fchown"):
                uid, gid, _ = _metadata(metadata)
                if _metadata(os.fstat(fd))[:2] != (uid, gid):
                    if hasattr(os, "fchmod"):
                        os.fchmod(fd, 0)
                    os.fchown(fd, uid, gid)
            # 모드가 상속된 ACL의 마스크를 넓히기 전에 원본 ACL을 적용한다.
            _prepare_acl(temporary_path, acl)
            os.chmod(temporary_path, stat.S_IMODE(metadata.st_mode))
            temporary_info = os.fstat(fd)
            if (
                _metadata(temporary_info) != _metadata(metadata)
                or _access_acl(temporary_path) != acl
            ):
                raise SettingsError("원본 파일의 접근 권한 또는 소유권을 보존할 수 없습니다.")
            temporary.write(data)
            temporary.flush()
            os.fsync(fd)
        attempts = 11 if single_file and os.name == "nt" else 1
        for attempt in range(1, attempts + 1):
            _confirm(path, original, metadata, single_file=single_file)
            if _access_acl(path) != acl:
                raise RevisionChanged
            if single_file:
                current = temporary_path.lstat()
                if current.st_nlink != 1 or not os.path.samestat(current, temporary_info):
                    raise SettingsError("임시 파일이 변경되었습니다.")
            if (
                _metadata(temporary_path.stat()) != _metadata(metadata)
                or _access_acl(temporary_path) != acl
            ):
                raise SettingsError("임시 파일의 접근 권한 또는 소유권이 변경되었습니다.")
            if single_file:
                _check_character_credentials(path, metadata)
            if check_directory is not None:
                check_directory()
            try:
                os.replace(temporary_path, path)
                return
            except OSError as exc:
                if attempt == attempts or getattr(exc, "winerror", None) not in (5, 32):
                    raise
                # 열려 있는 Windows 읽기 핸들이 닫히기를 잠시 기다린 뒤 모든 조건을 다시 검사한다.
                time.sleep(0.05)
    finally:
        if temporary_path.exists():
            if os.name == "nt":
                temporary_path.chmod(stat.S_IWRITE)
            temporary_path.unlink()


def _validate(directory: Path, text_only: bool, *, values=None, repairing_key=False):
    settings = read_settings(
        directory, values=values, text_only=text_only, repairing_key=repairing_key
    )
    if text_only:
        build_engine(settings)
    else:
        build_clients(settings)


def _check_revision(original: bytes, expected: str) -> str:
    if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected.lower()):
        raise SettingsError("SHA-256 값이 필요합니다.")
    revision = hashlib.sha256(original).hexdigest()
    if revision != expected.lower():
        raise RevisionChanged
    return revision


def _check_character_credentials(path: Path, metadata: os.stat_result, *, paths=None):
    config_path = path.parent / "voicechat.json"
    try:
        config_info = config_path.stat()
    except FileNotFoundError:
        pass
    else:
        if os.path.samestat(metadata, config_info):
            raise SettingsError("캐릭터 파일과 JSON 설정은 서로 다른 파일을 지정하세요.")
    if paths is None:
        paths = credential_paths(path.parent).values()
    for credential in paths:
        try:
            credential_info = credential.stat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        if os.path.samestat(metadata, credential_info):
            raise SettingsError("캐릭터 파일과 인증 파일은 서로 다른 파일을 지정하세요.")


def _read_managed_character(path: Path) -> tuple[bytes, os.stat_result]:
    _check_character_credentials(path, path.lstat())
    data, metadata = read_bounded_file(path, single_file=True)
    # 읽는 동안 설정이나 인증 파일을 가리키는 링크가 바뀌면 원문과 해시를 전달하지 않는다.
    _check_character_credentials(path, metadata)
    return data, metadata


def read_character(directory: Path | CharacterDirectory) -> tuple[bytes, str]:
    """오너에게 보낼 파일의 원문과 해당 바이트의 SHA-256을 함께 반환한다."""
    with character_directory(directory) as (pinned, _):
        data, _ = _read_managed_character(pinned / "character.md")
    parse_character(data)
    return data, hashlib.sha256(data).hexdigest()


def character_revision(directory: Path | CharacterDirectory) -> str:
    """내용이 잘못된 파일도 새 성격으로 교체할 수 있도록 원문의 버전을 구한다."""
    with character_directory(directory) as (pinned, _):
        data, _ = _read_managed_character(pinned / "character.md")
    return hashlib.sha256(data).hexdigest()


def apply_character(directory: Path | CharacterDirectory, data: bytes, expected: str) -> str:
    """기존 버전이 일치할 때만 해당 인스턴스의 character.md를 교체한다."""
    parse_character(data)
    with character_directory(directory) as (pinned, check_directory), character_lock(pinned):
        path = pinned / "character.md"
        original, metadata = _read_managed_character(path)
        revision = _check_revision(original, expected)
        if original == data:
            _confirm(path, original, metadata, single_file=True)
            _check_character_credentials(path, metadata)
            return revision
        _replace(
            path,
            data,
            original,
            metadata,
            single_file=True,
            check_directory=check_directory,
        )
        return hashlib.sha256(data).hexdigest()


def migrate_default_character(directory: CharacterDirectory):
    """기존 기본 문구만 교체한다. 오너가 작성한 성격 파일은 그대로 둔다."""
    if not character_management_supported():
        return
    data, revision = read_character(directory)
    if parse_character(data) == "당신은 레드입니다. 다정하고 짧게 한국어로 답하세요.":
        apply_character(directory, (default_character() + "\n").encode("utf-8"), revision)


def _apply(directory: Path, patch: Path | dict, expected: str, *, text_only: bool) -> str:
    path = (directory / "voicechat.json").resolve(strict=True)
    with FileLock(str(path) + ".lock", timeout=10):
        original, metadata = read_bounded_file(path)
        revision = _check_revision(original, expected)
        current = _object(original)
        changes = patch if isinstance(patch, dict) else _object(read_bounded_file(patch)[0])
        if text_only and changes.keys() - {"model", "openai_key_file", "budget_group"}:
            raise SettingsError("텍스트 전용 변경에는 model, openai_key_file, budget_group을 지정하세요.")
        updated = {**current, **changes}
        credential_changes = {
            field
            for field, default in CREDENTIAL_FILES.items()
            if field in changes and changes[field] != current.get(field, default)
        }
        if credential_changes and character_management_supported():
            character = directory / "character.md"
            configured = credential_paths(directory, updated)
            changed_paths = [configured[field] for field in credential_changes]
            _check_character_credentials(character, character.stat(), paths=changed_paths)
            check_lock_credentials(directory, changed_paths)
        _validate(
            directory,
            text_only,
            values=updated,
            repairing_key=text_only and credential_changes == {"openai_key_file"},
        )
        # 잘못 저장한 true/false를 1/0으로 고칠 때는 값이 같아 보여도 교체한다.
        if updated == current and not any(
            isinstance(current.get(key), bool) for key in changes.keys() & TIMING_LIMITS.keys()
        ):
            _confirm(path, original, metadata)
            return revision
        data = (json.dumps(updated, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise SettingsError("변경 결과가 파일 크기 상한을 초과했습니다.")
        _replace(path, data, original, metadata)
        return hashlib.sha256(data).hexdigest()


def _timing_parser(actions):
    timing = actions.add_parser(
        "timing", help="음성 대화 시간과 설정 버전 조회 또는 지정한 시간만 변경", allow_abbrev=False
    )
    timing.add_argument("--expect", help="시간을 변경할 때 필요한 voicechat.json의 SHA-256")
    for field, label in (
        ("cooldown_seconds", "화자별 새 호출 간격"),
        ("followup_seconds", "답변 재생 후 같은 화자의 후속 대화 시간"),
        ("split_wait_seconds", "호출명만 들은 뒤 같은 화자의 뒷말을 기다리는 시간"),
    ):
        timing.add_argument(
            "--" + field.replace("_", "-"),
            type=float,
            help=f"{label} (0~{TIMING_LIMITS[field]}초, 기본 {TIMING_DEFAULTS[field]:g}초, 0으로 해제)",
        )


def _timing(args) -> str:
    changes = {key: value for key in TIMING_LIMITS if (value := getattr(args, key)) is not None}
    if changes:
        if args.expect is None:
            raise SettingsError("변경 전 설정 버전이 필요합니다.")
        return _apply(args.directory, changes, args.expect, text_only=False)
    if args.expect is not None:
        raise SettingsError("변경할 시간을 지정하세요.")
    original, _ = read_bounded_file(args.directory / "voicechat.json")
    timing = read_settings(args.directory, values=_object(original)).timing
    return json.dumps({"revision": hashlib.sha256(original).hexdigest(), **asdict(timing)})


def _budget_parser(actions):
    budget = actions.add_parser("budget", help="공유 GPT 월 예산 조회 및 변경")
    operations = budget.add_subparsers(dest="operation", required=True)
    operations.add_parser("usage", help="VoiceChat을 로드한 인스턴스 수와 이번 UTC 월의 전체·인스턴스별·모델별 사용량")
    limit = operations.add_parser("limit", help="그룹 전체 월 요청 상한 변경")
    limit.add_argument("requests", help="0~20000회 또는 off(무제한). 0은 새 요청을 차단합니다.")
    usd = operations.add_parser("usd", help="그룹 전체 월 달러 상한 변경")
    usd.add_argument("amount", help="미국 달러 금액 또는 off")
    price = operations.add_parser("price", help="백만 토큰당 모델 단가 변경(미국 달러)")
    price.add_argument("model")
    price.add_argument("input_rate")
    price.add_argument("cached_rate")
    price.add_argument("output_rate")


def _budget(args) -> str:
    group = read_budget_group(args.directory)
    directory = budget_directory(data_manager.metadata_file().parent)
    ledger = BudgetLedger(directory, group, require_started=True)
    values = ()
    if args.operation == "limit":
        values = (args.requests,)
    elif args.operation == "usd":
        values = (args.amount,)
    elif args.operation == "price":
        values = (args.model, args.input_rate, args.cached_rate, args.output_rate)
    return json.dumps(budget_report(ledger, args.operation, *values))


def main(argv=None) -> int:
    parser = _Parser(description="음성 대화 인스턴스의 오프라인 설정 도구", allow_abbrev=False)
    parser.add_argument("--directory", type=Path, required=True, help="음성 대화 Cog 데이터 디렉터리")
    actions = parser.add_subparsers(dest="action", required=True)
    check = actions.add_parser("check", help="설정과 인증 파일 검사", allow_abbrev=False)
    actions.add_parser("revision", help="현재 voicechat.json의 SHA-256 출력")
    character = actions.add_parser("character", help="캐릭터 성격 파일 확인 및 변경")
    operations = character.add_subparsers(dest="operation", required=True)
    operations.add_parser("revision", help="현재 character.md의 SHA-256 출력")
    upload = operations.add_parser("apply", help="지정한 버전의 character.md 교체", allow_abbrev=False)
    upload.add_argument("--file", type=Path, required=True, help="새 성격을 담은 Markdown 파일")
    upload.add_argument("--expect", required=True, help="편집 전 character.md의 SHA-256")
    _budget_parser(actions)
    _timing_parser(actions)
    apply = actions.add_parser("apply", help="지정한 버전에 부분 변경 적용", allow_abbrev=False)
    apply.add_argument("--patch", type=Path, required=True, help="변경할 항목을 담은 JSON 파일")
    apply.add_argument("--expect", required=True, help="변경 전 파일의 SHA-256")
    check.add_argument("--text-only", action="store_true", help="음성 워커 없이 캐릭터 엔진 설정만 검사")
    apply.add_argument(
        "--text-only", action="store_true", help="음성 워커 없이 model, openai_key_file, budget_group 변경"
    )
    args = parser.parse_args(argv)
    try:
        if args.action == "revision":
            result = hashlib.sha256(
                read_bounded_file(args.directory / "voicechat.json")[0]
            ).hexdigest()
        elif args.action == "check":
            _validate(args.directory, args.text_only)
            for kind in KINDS:
                if kind != "voice" or not args.text_only:
                    read_rules(args.directory, kind)
            result = "OK"
        elif args.action == "timing":
            result = _timing(args)
        elif args.action == "budget":
            result = _budget(args)
        elif args.action == "character":
            with closing(CharacterDirectory(args.directory)) as directory:
                if args.operation == "revision":
                    result = character_revision(directory)
                else:
                    if args.file.suffix.lower() != ".md":
                        raise SettingsError("Markdown 파일이 필요합니다.")
                    with directory.operation() as (pinned, _):
                        character = pinned / "character.md"
                        _check_character_credentials(character, args.file.lstat())
                        data, source = read_bounded_file(args.file, single_file=True)
                        _check_character_credentials(character, source)
                    result = apply_character(directory, data, args.expect)
        else:
            result = _apply(args.directory, args.patch, args.expect, text_only=args.text_only)
    except RevisionChanged:
        print("설정이 변경되었습니다. 현재 버전을 확인하고 다시 시도하세요.", file=sys.stderr)
        return 1
    except (BudgetError, UnsupportedCharacterPlatform) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError, ServiceError, RuntimeError, sqlite3.Error):
        print("설정 작업에 실패했습니다. 입력 파일, 설정 형식과 접근 권한을 확인하세요.", file=sys.stderr)
        return 1
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
