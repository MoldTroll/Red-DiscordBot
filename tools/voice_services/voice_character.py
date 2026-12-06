"""한국어 캐릭터의 기준 음성과 미리듣기를 로컬에 보관한다."""

import importlib.util
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent / "characters"
DESIGN_REPOSITORY = "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign"
DESIGN_REVISION = "5ecdb67327fd37bb2e042aab12ff7391903235d3"
MAX_JSON = 16 * 1024
RATE = 24000
REFERENCE_SECONDS = 60
MAX_SECONDS = 120
FIELDS = {"id", "description", "text", "pitch", "speed"}


class AudioAdjustmentError(ValueError):
    pass


class ModelCacheError(RuntimeError):
    pass


class GenerationError(RuntimeError):
    pass


def _worker():
    # 격리 모드에서도 작업 폴더를 모듈 검색 경로에 넣지 않는다.
    path = Path(__file__).resolve().with_name("service_tts.py")
    spec = importlib.util.spec_from_file_location("service_tts", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _json(data):
    def unique(pairs):
        out = dict(pairs)
        if len(out) != len(pairs):
            raise ValueError("같은 항목을 여러 번 지정할 수 없습니다.")
        return out

    if len(data) > MAX_JSON:
        raise ValueError("캐릭터 설정이 너무 큽니다.")
    obj = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(obj, dict):
        raise ValueError("캐릭터 설정을 JSON 객체로 지정하세요.")
    return obj


def _directory(profile_id):
    if not isinstance(profile_id, str) or not re.fullmatch(r"[0-9a-f]{32}", profile_id):
        raise ValueError("캐릭터 ID를 확인하세요.")
    return ROOT / profile_id


def _check_path(path, kind):
    info = path.lstat()
    if not kind(info.st_mode) or (
        os.name == "nt" and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("캐릭터 저장소에서 링크나 특수 파일을 사용할 수 없습니다.")


def _read(path, limit):
    _check_path(path, stat.S_ISREG)
    with path.open("rb") as file:
        data = file.read(limit + 1)
    if len(data) > limit:
        raise ValueError("캐릭터 파일이 너무 큽니다.")
    return data


def _adjustments(profile):
    pitch, speed = profile["pitch"], profile["speed"]
    if (
        type(pitch) not in (float, int)
        or type(speed) not in (float, int)
        or not -3 <= pitch <= 3
        or not 0.8 <= speed <= 1.2
    ):
        raise ValueError("음높이는 -3~3반음, 속도는 0.8~1.2배로 지정하세요.")
    return pitch, speed


def _validate(profile, profile_id):
    if profile.keys() != FIELDS or profile["id"] != profile_id:
        raise ValueError("캐릭터 설정 항목이나 ID를 확인하세요.")
    for key, limit in (("description", 800), ("text", 200)):
        value = profile[key]
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > limit
            or re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", value)
        ):
            raise ValueError("캐릭터 설명과 기준 대사를 확인하세요.")
    _adjustments(profile)


def _header(size):
    # 워커가 생성하는 모노 24 kHz PCM16의 고정 헤더만 허용한다.
    return (
        b"RIFF"
        + struct.pack("<I", 36 + size)
        + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, RATE, RATE * 2, 2, 16)
        + b"data"
        + struct.pack("<I", size)
    )


def _check_audio(wav, seconds=MAX_SECONDS):
    size = len(wav) - 44
    if (
        not 0 < size <= seconds * RATE * 2
        or size % 2
        or wav[:44] != _header(size)
        or not any(memoryview(wav)[44:])
    ):
        raise ValueError("캐릭터 음성이 비었거나 WAV 형식이 잘못되었습니다.")


def _sox():
    path = shutil.which("sox.exe" if os.name == "nt" else "sox")
    if not path or not Path(path).is_absolute():
        raise AudioAdjustmentError("음높이와 속도를 조절하려면 PATH에 SoX가 필요합니다.")
    return path


def load_profile(profile_id):
    directory = _directory(profile_id)
    try:
        _check_path(ROOT, stat.S_ISDIR)
        _check_path(directory, stat.S_ISDIR)
        profile = _json(_read(directory / "profile.json", MAX_JSON))
        _validate(profile, profile_id)
        reference = directory / "reference.wav"
        data = _read(reference, 44 + REFERENCE_SECONDS * RATE * 2)
        _check_audio(data, REFERENCE_SECONDS)
    except (OSError, ValueError, RecursionError):
        raise ValueError("캐릭터 설정과 기준 음성을 확인하세요.") from None
    if (profile["pitch"], profile["speed"]) != (0, 1):
        _sox()
    return dict(profile, reference=reference, reference_bytes=data)


def adjust_audio(wav, profile):
    """원본을 기준으로 음높이와 발화 속도를 독립적으로 조절한다."""
    pitch, speed = _adjustments(profile)
    _check_audio(wav)
    if (pitch, speed) == (0, 1):
        return wav
    # 재생률 변화에 따른 속도 차이를 먼저 보상하고 한 번만 리샘플링한다.
    factor = 2 ** (pitch / 12)
    raw = ["-t", "s16", "-L", "-r", str(RATE), "-c", "1", "-"]
    args = [_sox(), "-D", *raw, *raw, "tempo", "-s", str(speed / factor), "speed", str(factor)]
    try:
        result = subprocess.run(
            args,
            input=wav[44:],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env={k: v for k, v in os.environ.items() if k.upper() != "SOX_OPTS"},
        )
        output = _header(len(result.stdout)) + result.stdout
        _check_audio(output)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise AudioAdjustmentError("SoX 음성 조정에 실패했습니다.") from None
    return output


def _design(profile):
    try:
        worker = _worker()
        try:
            model = worker.load_qwen_model(DESIGN_REPOSITORY, DESIGN_REVISION)
        except (OSError, worker.QwenCacheError):
            raise ModelCacheError from None
        waves, rate = model.generate_voice_design(
            text=profile["text"],
            language="Korean",
            instruct=profile["description"],
            max_new_tokens=768,
        )
        wav = worker.pcm16_wav(worker.QwenBackend._pcm(waves[0], rate), rate)
        _check_audio(wav, REFERENCE_SECONDS)
        return wav
    except ModelCacheError:
        raise
    except Exception:
        raise GenerationError from None


def create(request):
    profile = dict(request)
    action = profile.pop("action", None)
    directory = _directory(profile.get("id"))
    reference = None
    if action == "adjust":
        if profile.keys() != {"id", "source", "pitch", "speed"}:
            raise ValueError("캐릭터 조정 요청을 확인하세요.")
        source = load_profile(profile.pop("source"))
        profile.update(description=source["description"], text=source["text"])
        reference = source["reference_bytes"]
    elif action != "design":
        raise ValueError("지원하지 않는 캐릭터 요청입니다.")
    _validate(profile, directory.name)
    if (profile["pitch"], profile["speed"]) != (0, 1):
        _sox()
    ROOT.mkdir(mode=0o700, exist_ok=True)
    _check_path(ROOT, stat.S_ISDIR)
    if os.path.lexists(directory):
        raise FileExistsError
    if reference is None:
        reference = _design(profile)
    preview = adjust_audio(reference, profile)
    # 목록에 생성 중인 항목이 보이지 않게 같은 파일시스템 안에서 한 번에 공개한다.
    with tempfile.TemporaryDirectory(prefix=".", dir=ROOT) as staging:
        pending = Path(staging) / directory.name
        pending.mkdir(mode=0o700)
        (pending / "reference.wav").write_bytes(reference)
        (pending / "preview.wav").write_bytes(preview)
        (pending / "profile.json").write_text(json.dumps(profile, ensure_ascii=False), "utf-8")
        pending.rename(directory)


def main():
    try:
        # 자식 프로세스나 모델에 요청 환경 변수가 상속되지 않게 먼저 제거한다.
        value = os.environ.pop("REDVOICE_CHARACTER_REQUEST", None)
        data = value.encode("utf-8") if value is not None else sys.stdin.buffer.read(MAX_JSON + 1)
        create(_json(data))
    except AudioAdjustmentError:
        return 3
    except ModelCacheError:
        return 4
    except GenerationError:
        return 5
    except OSError:
        return 6
    except (ValueError, RecursionError):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
