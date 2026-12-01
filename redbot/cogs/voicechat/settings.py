import json
from dataclasses import dataclass
from pathlib import Path

from .services import MAX_CHARACTER_CHARS


DEFAULT_SETTINGS = {
    "name": "레드",
    "aliases": [],
    "stt_url": "http://127.0.0.1:8765",
    "tts_url": "http://127.0.0.1:8766",
    "model": "gpt-4.1-mini",
}


class SettingsError(ValueError):
    """An instance file needs attention before a session can start."""


@dataclass(frozen=True)
class Settings:
    names: tuple[str, ...]
    character: str
    stt_url: str
    tts_url: str
    model: str


def initialize(directory: Path):
    for filename, content in (
        ("voicechat.json", json.dumps(DEFAULT_SETTINGS, ensure_ascii=False, indent=2)),
        ("character.md", "당신은 레드입니다. 다정하고 짧게 한국어로 답하세요."),
    ):
        try:
            with (directory / filename).open("x", encoding="utf-8") as stream:
                stream.write(content + "\n")
        except FileExistsError:
            pass


def _read(directory: Path, name: str) -> str:
    with (directory / name).open("rb") as stream:
        data = stream.read(16_385)
    if len(data) > 16_384:
        raise SettingsError(f"{name} 파일은 16 KiB 이하여야 합니다.")
    return data.decode("utf-8-sig").strip()


def read_settings(directory: Path) -> Settings:
    try:
        raw = json.loads(_read(directory, "voicechat.json"))
        character = _read(directory, "character.md")
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
        raise SettingsError("voicechat.json 문법과 두 UTF-8 설정 파일을 확인하세요.") from None
    if not isinstance(raw, dict) or raw.keys() != DEFAULT_SETTINGS.keys():
        raise SettingsError("voicechat.json 항목을 운영 가이드의 예시와 맞춰 주세요.")
    if not character or len(character) > MAX_CHARACTER_CHARS:
        raise SettingsError(f"character.md는 1~{MAX_CHARACTER_CHARS}자여야 합니다.")
    aliases = raw["aliases"]
    if not isinstance(aliases, list) or len(aliases) > 15:
        raise SettingsError("aliases에는 별칭을 최대 15개까지 지정할 수 있습니다.")
    names = [raw["name"], *aliases]
    if any(not isinstance(n, str) or not n.strip() or len(n) > 32 for n in names):
        raise SettingsError("호출 이름과 별칭은 1~32자 문자열이어야 합니다.")
    if any(
        not isinstance(raw[k], str) or not raw[k].strip() for k in ("stt_url", "tts_url", "model")
    ):
        raise SettingsError("STT/TTS URL과 모델 이름을 확인하세요.")
    return Settings(
        tuple(n.strip() for n in names), character, raw["stt_url"], raw["tts_url"], raw["model"]
    )
