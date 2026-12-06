"""실제 모델과 자격 증명 없이 캐릭터 생성과 음성 보정을 검증한다."""

import io
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import voice_character as character


def wav(frames):
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        stream.writeframes(frames)
    return output.getvalue()


class CharacterTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "characters"
        self.enterContext(patch.object(character, "ROOT", self.root))
        self.profile = dict(
            id="a" * 32, description="목소리가 약간 낮은 소년", text="들었어?", pitch=0, speed=1
        )
        self.design = dict(action="design", **self.profile)
        self.adjust = dict(action="adjust", source="a" * 32, id="b" * 32, pitch=0, speed=1)
        self.path = self.root / self.profile["id"]
        self.audio = wav(b"\x01\x00" * 24000)

    def publish(self):
        with patch.object(character, "_design", return_value=self.audio):
            character.create(self.design)

    def test_design_calls_pinned_korean_model_and_never_overwrites(self):
        worker = Mock()
        model = worker.load_qwen_model.return_value
        model.generate_voice_design.return_value = (["samples"], 24000)
        worker.pcm16_wav.return_value = self.audio
        with patch.object(character, "_worker", return_value=worker):
            character.create(self.design)
            with self.assertRaises(FileExistsError):
                character.create(self.design)
        worker.load_qwen_model.assert_called_once_with(
            "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign", "5ecdb67327fd37bb2e042aab12ff7391903235d3"
        )
        model.generate_voice_design.assert_called_once_with(
            text=self.profile["text"],
            language="Korean",
            instruct=self.profile["description"],
            max_new_tokens=768,
        )
        self.assertEqual(
            character.load_profile(self.profile["id"]),
            dict(self.profile, reference=self.path / "reference.wav", reference_bytes=self.audio),
        )
        self.assertEqual((self.path / "preview.wav").read_bytes(), self.audio)

    def test_repeated_adjustments_use_original_without_model_load(self):
        self.publish()
        altered = wav(b"\x03\x00" * 24000)
        with (
            patch.object(character, "_sox"),
            patch.object(character, "_worker") as worker,
            patch.object(character, "adjust_audio", return_value=altered) as adjust,
        ):
            character.create(dict(self.adjust, pitch=-1, speed=0.9))
            character.create(dict(self.adjust, source="b" * 32, id="c" * 32, pitch=-2))
            worker.assert_not_called()
            adjust.assert_called_with(self.audio, dict(self.profile, id="c" * 32, pitch=-2))
        self.assertEqual((self.path / "preview.wav").read_bytes(), self.audio)
        for name in ("b", "c"):
            self.assertEqual((self.root / (name * 32) / "reference.wav").read_bytes(), self.audio)
            self.assertEqual((self.root / (name * 32) / "preview.wav").read_bytes(), altered)

    def test_reject_bad_requests_before_model_load(self):
        invalid = [
            dict(id="../a"),
            dict(id="A" * 32),
            dict(reference="local.wav"),
            dict(description="\n"),
            dict(description="가" * 801),
            dict(text="가" * 201),
            dict(text=None),
            dict(pitch=True),
            dict(pitch=float("nan")),
            dict(speed=float("inf")),
            dict(pitch=3.1),
            dict(speed=0.79),
            dict(action="import"),
        ]
        with patch.object(character, "_worker") as worker:
            for change in invalid:
                with self.subTest(change=change), self.assertRaises(ValueError):
                    character.create(dict(self.design, **change))
            with self.assertRaises(ValueError):
                character.create(dict(self.adjust, source="../audio"))
            worker.assert_not_called()
        self.assertFalse(self.root.exists())

    def test_bad_reference_or_metadata_is_never_reused(self):
        self.publish()
        reference = self.path / "reference.wav"
        for bad in (self.audio[:-1], wav(b"\0\0"), b"RIFF", self.audio + b"extra"):
            reference.write_bytes(bad)
            with self.assertRaises(ValueError):
                character.create(self.adjust)
        reference.write_bytes(self.audio)
        for bad in (
            b'{"id":"first","id":"last"}',
            json.dumps(dict(self.profile, id="b" * 32)).encode(),
            json.dumps(dict(self.profile, reference="audio.wav")).encode(),
            b" " * (character.MAX_JSON + 1),
        ):
            (self.path / "profile.json").write_bytes(bad)
            with self.assertRaises(ValueError):
                character.create(self.adjust)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_linked_profile_directory_rejected(self):
        self.publish()
        moved = self.path.rename(self.root.parent / "external")
        if os.name == "nt":
            # Windows는 심볼릭 링크를 만들 권한이 없어도 정션을 만들 수 있다.
            import _winapi

            _winapi.CreateJunction(str(moved), str(self.path))
        else:
            self.path.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(ValueError):
            character.load_profile(self.profile["id"])

    def test_failed_publish_cleans_staging(self):
        with patch.object(Path, "rename", side_effect=PermissionError), self.assertRaises(OSError):
            self.publish()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_cli_errors_and_environment_cleanup(self):
        for failure, code in (
            (ValueError, 2),
            (character.AudioAdjustmentError, 3),
            (character.ModelCacheError, 4),
            (character.GenerationError, 5),
            (PermissionError, 6),
        ):
            with (
                patch.dict(os.environ, REDVOICE_CHARACTER_REQUEST=json.dumps(self.design)),
                patch.object(character, "create", side_effect=failure),
            ):
                self.assertEqual(character.main(), code)
                self.assertNotIn("REDVOICE_CHARACTER_REQUEST", os.environ)

    def test_isolated_cli_via_stdin(self):
        self.publish()
        script = self.root.parent / "voice_character.py"
        shutil.copyfile(character.__file__, script)
        env = os.environ.copy()
        env.pop("REDVOICE_CHARACTER_REQUEST", None)
        subprocess.run(
            [sys.executable, "-I", str(script)],
            input=json.dumps(self.adjust).encode(),
            env=env,
            timeout=10,
            check=True,
        )
        self.assertEqual(character.load_profile(self.adjust["id"])["reference_bytes"], self.audio)

    @unittest.skipUnless(shutil.which("sox"), "SoX가 설치되어 있지 않습니다.")
    def test_pitch_and_speed_are_independent(self):
        # 440 Hz 사인파의 길이와 영점 통과 횟수로 속도와 주파수를 각각 확인한다.
        samples = [round(10000 * math.sin(math.tau * 440 * n / 24000)) for n in range(48000)]
        original = wav(struct.pack("<48000h", *samples))
        for pitch, speed in ((-3, 0.8), (1.5, 1), (0, 1.2)):
            with self.subTest(pitch=pitch, speed=speed):
                data = character.adjust_audio(original, dict(pitch=pitch, speed=speed))
                frames = [n for (n,) in struct.iter_unpack("<h", data[44:])]
                seconds = len(frames) / 24000
                # 시작과 끝의 무음 구간은 제외하고 중간의 1초만 측정한다.
                start = (len(frames) - 24000) // 2
                middle = frames[start : start + 24001]
                crossings = sum(a < 0 <= b for a, b in zip(middle, middle[1:]))
                self.assertAlmostEqual(seconds, 2 / speed, delta=0.01)
                self.assertAlmostEqual(crossings, 440 * 2 ** (pitch / 12), delta=2)
