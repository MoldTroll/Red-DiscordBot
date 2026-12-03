"""음성 대화 인스턴스 설정을 검사하고 지정한 버전에 부분 변경을 적용한다."""

import argparse
import errno
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile

from filelock import FileLock

from redbot.core import data_manager

from .budget import BudgetError, BudgetLedger, budget_directory
from .budget_admin import budget_report
from .services import ServiceError
from .settings import (
    MAX_FILE_BYTES,
    SettingsError,
    build_clients,
    build_engine,
    read_budget_group,
    read_bounded_file,
    read_settings,
)


class _RevisionChanged(Exception):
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


def _confirm(path: Path, original: bytes, metadata: os.stat_result):
    current, info = read_bounded_file(path)
    if current != original or _metadata(info) != _metadata(metadata):
        raise _RevisionChanged


_LINUX_ACL = "system.posix_acl_access"


def _access_acl(path: Path) -> bytes | None:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        get_security = ctypes.WinDLL("advapi32", use_last_error=True).GetFileSecurityW
        get_security.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.LPDWORD,
        )
        get_security.restype = wintypes.BOOL
        # 소유자, 그룹, DACL(상속 및 보호 플래그 포함)을 담은 보안 설명자를 비교한다.
        fields = 0x1 | 0x2 | 0x4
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


def _replace(path: Path, data: bytes, original: bytes, metadata: os.stat_result):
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
            if (
                _metadata(os.fstat(fd)) != _metadata(metadata)
                or _access_acl(temporary_path) != acl
            ):
                raise SettingsError("원본 파일의 접근 권한 또는 소유권을 보존할 수 없습니다.")
            temporary.write(data)
            temporary.flush()
            os.fsync(fd)
        _confirm(path, original, metadata)
        if _access_acl(path) != acl:
            raise _RevisionChanged
        if (
            _metadata(temporary_path.stat()) != _metadata(metadata)
            or _access_acl(temporary_path) != acl
        ):
            raise SettingsError("임시 파일의 접근 권한 또는 소유권이 변경되었습니다.")
        os.replace(temporary_path, path)
    finally:
        if temporary_path.exists():
            if os.name == "nt":
                temporary_path.chmod(stat.S_IWRITE)
            temporary_path.unlink()


def _validate(directory: Path, text_only: bool, *, values=None):
    settings = read_settings(directory, values=values)
    if text_only:
        build_engine(settings)
    else:
        build_clients(settings)


def _apply(directory: Path, patch: Path, expected: str, *, text_only: bool) -> str:
    if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected.lower()):
        raise SettingsError("SHA-256 값이 필요합니다.")
    path = (directory / "voicechat.json").resolve(strict=True)
    with FileLock(str(path) + ".lock", timeout=10):
        original, metadata = read_bounded_file(path)
        revision = hashlib.sha256(original).hexdigest()
        if revision != expected.lower():
            raise _RevisionChanged
        current = _object(original)
        changes = _object(read_bounded_file(patch)[0])
        if text_only and changes.keys() - {"model", "openai_key_file", "budget_group"}:
            raise SettingsError("텍스트 전용 변경에는 model, openai_key_file, budget_group을 지정하세요.")
        updated = {**current, **changes}
        _validate(directory, text_only, values=updated)
        if updated == current:
            _confirm(path, original, metadata)
            return revision
        data = (json.dumps(updated, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise SettingsError("변경 결과가 파일 크기 상한을 초과했습니다.")
        _replace(path, data, original, metadata)
        return hashlib.sha256(data).hexdigest()


def _budget_parser(actions):
    budget = actions.add_parser("budget", help="공유 GPT 월 예산 조회 및 변경")
    operations = budget.add_subparsers(dest="operation", required=True)
    operations.add_parser("usage", help="VoiceChat을 로드한 인스턴스 수와 이번 UTC 월의 전체·인스턴스별·모델별 사용량")
    limit = operations.add_parser("limit", help="그룹 전체 월 요청 상한 변경")
    limit.add_argument("requests", type=int)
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
    _budget_parser(actions)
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
            result = "OK"
        elif args.action == "budget":
            result = _budget(args)
        else:
            result = _apply(args.directory, args.patch, args.expect, text_only=args.text_only)
    except _RevisionChanged:
        print("설정이 변경되었습니다. 현재 버전을 확인하고 다시 시도하세요.", file=sys.stderr)
        return 1
    except BudgetError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError, ServiceError, RuntimeError, sqlite3.Error):
        print("설정 작업에 실패했습니다. 입력 파일, 설정 형식과 접근 권한을 확인하세요.", file=sys.stderr)
        return 1
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
