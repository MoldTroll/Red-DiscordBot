"""캐릭터 파일과 분리된 기능별 응답 지침을 읽는다."""

import os
from pathlib import Path

MAX_RULE_CHARS = 2000
KINDS = ("chat", "voice", "summary")
_DEFAULT_DIR = Path(__file__).with_name("data")


def _overrides(directory: Path, name: str):
    from .settings import SettingsError

    yield directory / name
    if (shared := os.getenv("RED_VOICECHAT_RULES_DIR")) is not None:
        root = Path(shared)
        if not root.is_absolute() or not root.is_dir():
            raise SettingsError("RED_VOICECHAT_RULES_DIR에 기존 폴더의 절대 경로를 지정하세요.")
        yield root / name


def read_rules(directory: Path | None, kind: str) -> str:
    """봇별 지침, 호스트 공통 지침, 패키지 기본 지침 순서로 하나를 선택한다."""
    from .settings import (
        SettingsError,
        _check_policy_files,
        _check_single_file,
        credential_paths,
        read_bounded_file,
    )

    if kind not in KINDS:
        raise ValueError("지원하지 않는 응답 지침입니다.")
    name = f"{kind}.md"
    default = _DEFAULT_DIR / name
    try:
        protected = ()
        policy = os.getenv("RED_VOICECHAT_POLICY_FILE")
        if directory is not None:
            protected = (
                directory / "character.md",
                directory / "voicechat.json",
                *credential_paths(directory).values(),
            )
            if policy:
                protected += (Path(policy),)
        paths = _overrides(directory, name) if directory is not None else ()
        for path in paths:
            try:
                initial = path.lstat()
            except FileNotFoundError:
                continue
            # 기존 음성 지침은 수신 시작 시 별도로 읽은 사본을 사용한다.
            if kind == "voice" and policy and path.resolve(strict=True) == Path(policy).resolve():
                _check_single_file(initial)
                continue
            break
        else:
            path = default
            initial = path.lstat()
        _check_policy_files(path, initial, protected)
        # 설치 도구가 배포 파일을 캐시와 하드 링크로 공유하는 경우만 허용한다.
        data, metadata = read_bounded_file(path, single_file=path != default)
        _check_policy_files(path, metadata, protected)
        if any(
            not os.path.samestat(metadata, info) or metadata.st_mtime_ns != info.st_mtime_ns
            for info in (initial, path.lstat())
        ):
            raise SettingsError(f"{name} 지침이 변경되었습니다. 다시 시도하세요.")
        rules = data.decode("utf-8-sig").strip()
    except SettingsError:
        raise
    except (OSError, ValueError, RuntimeError):
        raise SettingsError(f"{name}에는 다른 설정·인증 파일과 분리된 UTF-8 파일이 필요합니다.") from None
    if not 1 <= len(rules) <= MAX_RULE_CHARS:
        raise SettingsError(f"{name} 지침은 1~{MAX_RULE_CHARS}자여야 합니다.")
    return rules
