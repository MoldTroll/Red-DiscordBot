"""캐릭터 관리 작업의 파일 조회와 교체를 선택한 인스턴스 디렉터리에 고정한다."""

import os
import stat
import sys
import threading
import time
from collections.abc import Iterable
from contextlib import ExitStack, closing, contextmanager, suppress
from pathlib import Path

from filelock import FileLock, lock_descriptor

from .settings import SettingsError, _check_single_file, credential_paths


class UnsupportedCharacterPlatform(SettingsError):
    """현재 호스트에서 캐릭터 관리용 디렉터리 고정을 지원하지 않는다."""


def character_management_supported() -> bool:
    return sys.platform in ("linux", "win32")


def _require_character_management():
    if not character_management_supported():
        raise UnsupportedCharacterPlatform(
            "캐릭터 파일 관리 명령은 Windows와 Linux에서 지원합니다. 이 호스트에서는 character.md를 직접 편집하세요."
        )


def _windows_directory(path: Path, *, guard: bool = False) -> int:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    open_file.restype = wintypes.HANDLE
    # 평소에는 메타데이터 핸들만 유지하고 읽기·쓰기·삭제 공유를 모두 허용한다.
    access, sharing, flags = 0, 7, 0x02000000  # FILE_FLAG_BACKUP_SEMANTICS
    if guard:
        # FILE_TRAVERSE로 열어 이름 변경을 막고 마지막 구성 요소의 재분석 지점을 따라가지 않는다.
        access, sharing = 0x20, 3
        flags |= 0x00200000
    handle = open_file(str(path), access, sharing, None, 3, flags, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY)
    except BaseException:
        kernel.CloseHandle(wintypes.HANDLE(handle))
        raise


def _check_identity(info, current):
    if not info.st_ino or not stat.S_ISDIR(current.st_mode) or not os.path.samestat(info, current):
        raise SettingsError("인스턴스 데이터 디렉터리가 변경되었습니다. 경로를 확인하세요.")


class CharacterDirectory:
    """Cog가 로드될 때 선택한 디렉터리를 언로드까지 식별한다."""

    def __init__(self, directory: Path):
        self.path = directory.absolute()
        self._lock = threading.Lock()
        self._fd = None
        if not character_management_supported():
            return
        # 관리용 핸들을 열 수 없어도 기존 음성·텍스트 로더는 계속 사용할 수 있다.
        with suppress(OSError):
            self._fd = (
                _windows_directory(self.path)
                if sys.platform == "win32"
                else os.open(self.path, getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY)
            )

    def close(self):
        with self._lock:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None

    @contextmanager
    def operation(self):
        _require_character_management()
        with ExitStack() as handles:
            # 언로드 중에도 시작한 읽기가 다른 파일에 재사용된 fd를 보는 일이 없게 한다.
            with self._lock:
                if self._fd is None:
                    raise SettingsError("캐릭터 디렉터리를 확인할 수 없습니다. 경로와 접근 권한을 확인하세요.")
                fd = os.dup(self._fd)
            handles.callback(os.close, fd)
            identity = os.fstat(fd)
            _check_identity(identity, self.path.stat())
            if sys.platform == "win32":
                path = self.path.resolve(strict=True)
                # 자식 파일의 원자 교체에는 쓰기 공유가 필요하다. 디렉터리 자체의 삭제·이동만 막는다.
                guards = [*reversed(path.parents), path]
                for part in guards:
                    if part == part.parent and part != path:
                        continue
                    guard = _windows_directory(part, guard=True)
                    handles.callback(os.close, guard)
                if any(
                    part.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    for part in guards
                ):
                    raise SettingsError("인스턴스 데이터 디렉터리 경로가 변경되었습니다.")
            else:
                path = Path("/proc/self/fd") / str(fd)

            def check_directory():
                _check_identity(identity, self.path.stat())
                _check_identity(identity, path.stat())

            check_directory()
            yield path, check_directory
            check_directory()


@contextmanager
def character_directory(directory: Path | CharacterDirectory):
    """CLI 요청은 작업 동안, Cog 요청은 로드 때부터 고정한 디렉터리를 사용한다."""
    if isinstance(directory, CharacterDirectory):
        with directory.operation() as pinned:
            yield pinned
    else:
        with closing(CharacterDirectory(directory)) as anchor, anchor.operation() as pinned:
            yield pinned


def check_lock_credentials(directory: Path, paths: Iterable[Path]):
    """기존 파일의 식별자와 아직 없는 경로까지 검사해 잠금 파일과의 충돌을 막는다."""
    if sys.platform != "win32":
        return
    lock_path = directory / "character.md.lock"
    try:
        metadata = lock_path.lstat()
    except FileNotFoundError:
        metadata = None
    else:
        _check_single_file(metadata)
    target = lock_path.resolve()
    for path in paths:
        try:
            resolved = path.resolve()
        except RuntimeError:
            raise SettingsError("잠금 파일과 인증 파일의 경로를 확인하세요.") from None
        if resolved == target:
            raise SettingsError("캐릭터 잠금 파일과 인증 파일은 서로 다른 경로를 지정하세요.")
        if metadata is not None:
            try:
                info = path.stat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            if os.path.samestat(metadata, info):
                raise SettingsError("캐릭터 잠금 파일과 인증 파일은 서로 다른 파일을 지정하세요.")


@contextmanager
def character_lock(directory: Path):
    _require_character_management()
    if sys.platform == "win32":
        check_lock_credentials(
            directory,
            (
                directory / "character.md",
                directory / "voicechat.json",
                *credential_paths(directory).values(),
            ),
        )
        with FileLock(
            str(directory / "character.md.lock"),
            timeout=10,
            preserve_lock_file=True,
            fallback_to_soft=False,
        ):
            yield
        return
    # FileLock의 경로 정규화로 /proc/self/fd 참조가 풀리지 않게 디렉터리 자체를 잠근다.
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        deadline = time.monotonic() + 10
        while not lock_descriptor(fd, blocking=False):
            if time.monotonic() >= deadline:
                raise TimeoutError("캐릭터 파일 잠금 대기 시간이 지났습니다.")
            time.sleep(0.05)
        yield
    finally:
        os.close(fd)
