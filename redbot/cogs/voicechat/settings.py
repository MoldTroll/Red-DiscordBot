import json
import os
import stat
from dataclasses import asdict, dataclass
from pathlib import Path

import aiohttp

from .budget import BudgetError, valid_model, validate_group
from .names import MAX_NAMES, valid_name, valid_phonetic_name
from .services import MAX_CHARACTER_CHARS, MAX_VOICE_POLICY_CHARS, CharacterEngine, WorkerClient


MAX_FILE_BYTES = 16 * 1024
CREDENTIAL_FILES = {
    "stt_token_file": "secrets/stt.token",
    "tts_token_file": "secrets/tts.token",
    "openai_key_file": "secrets/openai.key",
}
TIMING_LIMITS = {"cooldown_seconds": 60, "followup_seconds": 120, "split_wait_seconds": 1}


class SettingsError(ValueError):
    """수신을 시작하기 전에 인스턴스 설정을 수정해야 합니다."""


@dataclass(frozen=True)
class DialogueTiming:
    """음성 세션에 적용할 시간(초). 0은 해당 기능을 끈다."""

    cooldown_seconds: float = 3.0
    followup_seconds: float = 45.0
    split_wait_seconds: float = 1.0

    def __post_init__(self):
        for name, maximum in TIMING_LIMITS.items():
            value = getattr(self, name)
            if type(value) not in (int, float) or not 0 <= value <= maximum:
                raise SettingsError(f"{name}에는 0~{maximum}초 사이의 수를 지정하세요.")


TIMING_DEFAULTS = asdict(DialogueTiming())
DEFAULT_SETTINGS = {
    "name": "레드",
    "aliases": [],
    "phonetic_names": [],
    "stt_url": "http://127.0.0.1:8765",
    "tts_url": "http://127.0.0.1:8766",
    "model": "gpt-4.1-mini",
    "budget_group": "default",
    **CREDENTIAL_FILES,
    **TIMING_DEFAULTS,
}


@dataclass(frozen=True)
class Settings:
    names: tuple[str, ...]
    character: str
    stt_url: str
    tts_url: str
    model: str
    stt_token_file: Path
    tts_token_file: Path
    openai_key_file: Path
    budget_group: str = "default"
    timing: DialogueTiming = DialogueTiming()
    phonetic_names: tuple[str, ...] = ()
    voice_policy: str = ""
    directory: Path | None = None


@dataclass(frozen=True)
class Services:
    stt: WorkerClient
    tts: WorkerClient
    engine: CharacterEngine


def default_character() -> str:
    return (Path(__file__).with_name("data") / "character.md").read_text("utf-8").strip()


def initialize(directory: Path):
    for filename, content in (
        ("voicechat.json", json.dumps(DEFAULT_SETTINGS, ensure_ascii=False, indent=2)),
        ("character.md", default_character()),
    ):
        try:
            with (directory / filename).open("x", encoding="utf-8") as stream:
                stream.write(content + "\n")
        except FileExistsError:
            pass


def _check_single_file(info: os.stat_result):
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise SettingsError("다른 파일과 연결되지 않은 일반 파일이 필요합니다.")


def _open_windows_single_file(path: Path, flags: int) -> int:
    """검사와 열기 사이에 바뀐 재분석 지점도 따라가지 않는 읽기 핸들을 얻는다."""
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
    # 읽는 동안 다른 작성자가 파일을 교체할 수 있도록 삭제 공유도 허용한다.
    share_read_write_delete = 0x1 | 0x2 | 0x4
    # GENERIC_READ, OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT.
    handle = open_file(str(path), 0x80000000, share_read_write_delete, None, 3, 0x00200000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return msvcrt.open_osfhandle(handle, flags)
    except BaseException:
        kernel.CloseHandle(wintypes.HANDLE(handle))
        raise


def read_bounded_file(path: Path, *, single_file: bool = False) -> tuple[bytes, os.stat_result]:
    """일반 파일을 크기 한도 안에서 읽고, 읽은 파일의 메타데이터를 함께 반환한다."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    if single_file:
        initial = path.lstat()
        _check_single_file(initial)
        flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = (
        _open_windows_single_file(path, flags)
        if single_file and os.name == "nt"
        else os.open(path, flags)
    )
    with os.fdopen(fd, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise SettingsError("일반 파일이 필요합니다.")
        if single_file:
            _check_single_file(metadata)
            if not os.path.samestat(initial, metadata):
                raise SettingsError("검사한 파일이 변경되었습니다.")
        data = stream.read(MAX_FILE_BYTES + 1)
        if single_file:
            # 열린 파일과 현재 경로를 대조해 읽는 도중에 교체된 파일을 반환하지 않는다.
            current = path.lstat()
            _check_single_file(current)
            if (
                not os.path.samestat(metadata, current)
                or metadata.st_mtime_ns != current.st_mtime_ns
            ):
                raise SettingsError("검사한 파일이 변경되었습니다.")
    if len(data) > MAX_FILE_BYTES:
        raise SettingsError("파일 크기가 상한을 초과했습니다.")
    return data, metadata


def _read(path: Path, label: str) -> str:
    try:
        data, _ = read_bounded_file(path)
        return data.decode("utf-8-sig")
    except (OSError, UnicodeError, SettingsError):
        raise SettingsError(f"{label}에는 읽을 수 있는 16 KiB 이하 UTF-8 일반 파일을 지정하세요.") from None


def _read_values(directory: Path) -> dict:
    content = _read(directory / "voicechat.json", "voicechat.json")
    try:
        raw = json.loads(content)
    except (ValueError, RecursionError):
        raise SettingsError("voicechat.json 문법을 확인하세요.") from None
    if not isinstance(raw, dict):
        raise SettingsError("voicechat.json에는 JSON 객체가 필요합니다.")
    return raw


def _budget_group(raw: dict) -> str:
    try:
        return validate_group(raw.get("budget_group", "default"))
    except BudgetError as exc:
        raise SettingsError(str(exc)) from None


def read_budget_group(directory: Path) -> str:
    """Cog 로드와 예산 CLI에서는 워커 인증 파일 없이도 그룹을 확인한다."""
    return _budget_group(_read_values(directory))


def read_chat_model(directory: Path) -> str:
    """인증 파일을 열지 않고 일반 캐릭터 대화에 요청하는 모델 이름을 읽는다."""
    model = _read_values(directory).get("model")
    if not valid_model(model):
        raise SettingsError("voicechat.json의 모델 이름을 확인하세요.")
    return model


def credential_paths(directory: Path, values: dict | None = None) -> dict[str, Path]:
    """인증 파일을 열지 않고 설정에 지정된 경로와 기존 인스턴스의 기본값을 구한다."""
    if values is None:
        try:
            (directory / "voicechat.json").lstat()
        except FileNotFoundError:
            values = {}
        else:
            values = _read_values(directory)
    paths = {}
    for field, default in CREDENTIAL_FILES.items():
        value = values.get(field, default)
        if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
            raise SettingsError(f"{field}에 파일 경로를 지정하세요.")
        paths[field] = directory / value
    return paths


def parse_character(data: bytes) -> str:
    """파일 원문에서 음성·텍스트 대화가 사용할 성격 지침을 검증한다."""
    if len(data) > MAX_FILE_BYTES:
        raise SettingsError("character.md는 16 KiB 이하여야 합니다.")
    try:
        character = data.decode("utf-8-sig").strip()
    except UnicodeError:
        raise SettingsError("character.md는 UTF-8이어야 합니다.") from None
    if not character or len(character) > MAX_CHARACTER_CHARS:
        raise SettingsError(f"character.md는 1~{MAX_CHARACTER_CHARS}자여야 합니다.")
    return character


def _check_policy_files(path: Path, metadata: os.stat_result, protected: tuple[Path, ...]):
    """인증 파일이 교체되더라도 같은 경로를 공통 지침으로 읽지 않는다."""
    resolved = path.resolve(strict=True)
    for other in protected:
        if other.resolve() == resolved:
            raise SettingsError("공통 지침, 캐릭터, 설정, 인증 파일은 서로 분리하세요.")
        try:
            info = other.stat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        if os.path.samestat(metadata, info):
            raise SettingsError("공통 지침, 캐릭터, 설정, 인증 파일은 서로 분리하세요.")


def _read_voice_policy(directory: Path, credentials: dict[str, Path]) -> str:
    """호스트 운영자가 명시한 공통 지침만 읽고 Markdown 안의 링크는 해석하지 않는다."""
    source = os.environ.get("RED_VOICECHAT_POLICY_FILE")
    if source is None:
        return ""
    path = Path(source)
    if not path.is_absolute() or path.suffix.lower() != ".md":
        raise SettingsError("RED_VOICECHAT_POLICY_FILE에 Markdown 파일의 절대 경로를 지정하세요.")
    try:
        files = (directory / "character.md", directory / "voicechat.json", *credentials.values())
        initial = path.lstat()
        _check_single_file(initial)
        _check_policy_files(path, initial, files)
        data, metadata = read_bounded_file(path, single_file=True)
        _check_policy_files(path, metadata, files)
        current = path.lstat()
        _check_single_file(current)
        if any(
            not os.path.samestat(metadata, info) or metadata.st_mtime_ns != info.st_mtime_ns
            for info in (initial, current)
        ):
            raise SettingsError("공통 음성 지침이 변경되었습니다. 다시 시도하세요.")
        policy = data.decode("utf-8-sig").strip()
    except (OSError, UnicodeError, RuntimeError):
        raise SettingsError("공통 음성 지침의 읽기 권한과 UTF-8 인코딩을 확인하세요.") from None
    if not 1 <= len(policy) <= MAX_VOICE_POLICY_CHARS:
        raise SettingsError(f"공통 음성 지침은 1~{MAX_VOICE_POLICY_CHARS}자여야 합니다.")
    return policy


def read_settings(
    directory: Path, *, values=None, text_only=False, repairing_key=False
) -> Settings:
    raw = _read_values(directory) if values is None else values
    if not isinstance(raw, dict):
        raise SettingsError("voicechat.json에는 JSON 객체가 필요합니다.")
    # 기존 JSON은 유지하고 생략된 선택 항목의 기본값만 채운다.
    raw = {
        **CREDENTIAL_FILES,
        **TIMING_DEFAULTS,
        "budget_group": "default",
        "aliases": [],
        "phonetic_names": [],
        **raw,
    }
    if raw.keys() != DEFAULT_SETTINGS.keys():
        raise SettingsError("voicechat.json 항목을 운영 가이드의 예시와 맞춰 주세요.")
    phonetic = [] if text_only else raw["phonetic_names"]
    if (
        not isinstance(phonetic, list)
        or len(phonetic) > MAX_NAMES
        or not all(map(valid_phonetic_name, phonetic))
    ):
        raise SettingsError("phonetic_names에는 한글 3~32음절의 호출 이름을 최대 17개까지 지정하세요.")
    aliases = raw["aliases"]
    if not isinstance(aliases, list) or len(aliases) > 15:
        raise SettingsError("aliases에는 별칭을 최대 15개까지 지정할 수 있습니다.")
    names = [raw["name"], *aliases]
    if any(not isinstance(n, str) or not n.strip() or len(n) > 32 for n in names):
        raise SettingsError("호출 이름과 별칭은 1~32자 문자열이어야 합니다.")
    if not text_only and not all(map(valid_name, names)):
        raise SettingsError("음성 호출 이름은 제어 문자가 없고 글자·숫자·기호를 포함해야 합니다.")
    if any(
        not isinstance(raw[k], str) or not raw[k].strip() for k in ("stt_url", "tts_url", "model")
    ):
        raise SettingsError("STT/TTS URL과 모델 이름을 확인하세요.")
    credentials = credential_paths(directory, raw)
    path = directory / "character.md"
    if repairing_key:
        # 오프라인에서 API 키 경로만 복구할 때는 다른 인증 파일과 겹칠 수 있는 성격 원문을 열지 않는다.
        _check_policy_files(
            path, path.lstat(), (directory / "voicechat.json", credentials["openai_key_file"])
        )
        character = ""
    else:
        protected = (directory / "voicechat.json", *credentials.values())
        try:
            _check_policy_files(path, path.lstat(), protected)
            data, metadata = read_bounded_file(path, single_file=True)
            _check_policy_files(path, metadata, protected)
            character = parse_character(data)
        except (OSError, RuntimeError):
            raise SettingsError("character.md를 읽을 수 없습니다.") from None
    return Settings(
        tuple(n.strip() for n in names),
        character,
        raw["stt_url"],
        raw["tts_url"],
        raw["model"],
        budget_group=_budget_group(raw),
        phonetic_names=tuple(dict.fromkeys(phonetic)),
        timing=DialogueTiming()
        if text_only
        else DialogueTiming(**{key: raw[key] for key in TIMING_LIMITS}),
        voice_policy="" if text_only else _read_voice_policy(directory, credentials),
        directory=directory,
        **credentials,
    )


def _read_worker_token(path: Path, label: str, max_bytes: int) -> str:
    try:
        data, _ = read_bounded_file(path)
        token = data.removesuffix(b"\r\n" if data.endswith(b"\r\n") else b"\n")
        if not 1 <= len(token) <= max_bytes or any(c < 33 or c > 126 for c in token):
            raise ValueError
        return token.decode("ascii")
    except (OSError, ValueError):
        raise SettingsError(f"{label}에는 공백 없는 ASCII 토큰 한 줄(최대 {max_bytes}바이트)이 필요합니다.") from None


def _check_loaded_group(settings: Settings, budget):
    if budget is not None and settings.budget_group != budget.group:
        raise SettingsError("변경한 예산 그룹을 적용하려면 VoiceChat을 다시 로드하세요.")


def build_engine(
    settings: Settings,
    session: aiohttp.ClientSession | None = None,
    *,
    budget=None,
    output_limit=None,
    reply_limit=None,
) -> CharacterEngine:
    """음성 워커의 인증 파일을 열지 않고 인스턴스의 캐릭터 엔진을 준비한다."""
    _check_loaded_group(settings, budget)
    return CharacterEngine(
        session,
        _read(settings.openai_key_file, "openai_key_file").rstrip("\r\n"),
        settings.model,
        budget=budget,
        voice_policy=settings.voice_policy,
        output_limit=output_limit,
        reply_limit=reply_limit,
        directory=settings.directory,
    )


def build_clients(
    settings: Settings,
    session: aiohttp.ClientSession | None = None,
    *,
    budget=None,
    output_limit=None,
    reply_limit=None,
) -> Services:
    """Cog와 오프라인 검사에서 동일한 경로로 인증 파일과 서비스 설정을 검증합니다."""
    _check_loaded_group(settings, budget)
    return Services(
        WorkerClient(
            session,
            settings.stt_url,
            _read_worker_token(settings.stt_token_file, "stt_token_file", 8183),
        ),
        WorkerClient(
            session,
            settings.tts_url,
            _read_worker_token(settings.tts_token_file, "tts_token_file", 4096),
        ),
        build_engine(
            settings, session, budget=budget, output_limit=output_limit, reply_limit=reply_limit
        ),
    )
