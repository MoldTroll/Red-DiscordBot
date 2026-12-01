"""음성 대화 인스턴스 설정을 검사하고 지정한 버전에 부분 변경을 적용한다."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

from filelock import FileLock

from .services import ServiceError
from .settings import (
    MAX_FILE_BYTES,
    SettingsError,
    build_clients,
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


def _replace(path: Path, data: bytes, original: bytes, metadata: os.stat_result):
    temporary = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temporary_path = Path(temporary.name)
    try:
        with temporary:
            temporary.write(data)
            temporary.flush()
            fd = temporary.fileno()
            if hasattr(os, "fchown"):
                uid, gid, _ = _metadata(metadata)
                if _metadata(os.fstat(fd))[:2] != (uid, gid):
                    os.fchown(fd, uid, gid)
            os.chmod(temporary_path, stat.S_IMODE(metadata.st_mode))
            if _metadata(os.fstat(fd)) != _metadata(metadata):
                raise SettingsError("원본 파일의 권한 또는 소유권을 보존할 수 없습니다.")
            os.fsync(fd)
        _confirm(path, original, metadata)
        os.replace(temporary_path, path)
    finally:
        if temporary_path.exists():
            if os.name == "nt":
                temporary_path.chmod(stat.S_IWRITE)
            temporary_path.unlink()


def _apply(directory: Path, patch: Path, expected: str) -> str:
    if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected.lower()):
        raise SettingsError("SHA-256 값이 필요합니다.")
    path = (directory / "voicechat.json").resolve(strict=True)
    with FileLock(str(path) + ".lock", timeout=10):
        original, metadata = read_bounded_file(path)
        revision = hashlib.sha256(original).hexdigest()
        if revision != expected.lower():
            raise _RevisionChanged
        current = _object(original)
        updated = {**current, **_object(read_bounded_file(patch)[0])}
        build_clients(read_settings(directory, values=updated))
        if updated == current:
            _confirm(path, original, metadata)
            return revision
        data = (json.dumps(updated, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise SettingsError("변경 결과가 파일 크기 상한을 초과했습니다.")
        _replace(path, data, original, metadata)
        return hashlib.sha256(data).hexdigest()


def main(argv=None) -> int:
    parser = _Parser(description="음성 대화 인스턴스의 오프라인 설정 도구", allow_abbrev=False)
    parser.add_argument("--directory", type=Path, required=True, help="음성 대화 Cog 데이터 디렉터리")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("check", help="설정과 인증 파일 검사")
    actions.add_parser("revision", help="현재 voicechat.json의 SHA-256 출력")
    apply = actions.add_parser("apply", help="지정한 버전에 부분 변경 적용", allow_abbrev=False)
    apply.add_argument("--patch", type=Path, required=True, help="변경할 항목을 담은 JSON 파일")
    apply.add_argument("--expect", required=True, help="변경 전 파일의 SHA-256")
    args = parser.parse_args(argv)
    try:
        if args.action == "revision":
            result = hashlib.sha256(
                read_bounded_file(args.directory / "voicechat.json")[0]
            ).hexdigest()
        elif args.action == "check":
            build_clients(read_settings(args.directory))
            result = "OK"
        else:
            result = _apply(args.directory, args.patch, args.expect)
    except _RevisionChanged:
        print("설정이 변경되었습니다. 현재 버전을 확인하고 다시 시도하세요.", file=sys.stderr)
        return 1
    except (OSError, ValueError, ServiceError, RuntimeError):
        print("설정 작업에 실패했습니다. 입력 파일, 설정 형식과 접근 권한을 확인하세요.", file=sys.stderr)
        return 1
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
