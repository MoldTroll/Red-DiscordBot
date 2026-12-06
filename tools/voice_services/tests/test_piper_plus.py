"""모델 다운로드나 실제 음성 데이터 없이 Piper Plus 연동을 점검한다."""

import hashlib
import importlib.util
import io
import struct
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import piper_plus as piper


class AssetTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.directory / piper.MODEL
        self.enterContext(
            patch.object(piper, "ASSETS", {piper.MODEL: (4, hashlib.sha256(b"good").hexdigest())})
        )
        self.download = self.enterContext(patch.object(piper, "urlopen"))
        self.enterContext(patch("builtins.print"))

    def test_load_fails_closed_without_network(self):
        backend = piper.PiperBackend("지우", self.directory)
        with self.assertRaises(ValueError):
            backend.load()
        self.path.write_bytes(b"good")
        self.assertEqual(piper.check_assets(self.directory)[piper.MODEL], b"good")
        self.path.write_bytes(b"evil")
        with self.assertRaises(ValueError):
            backend.load()
        self.download.assert_not_called()

    def test_bad_download_does_not_replace_existing_file(self):
        self.path.write_bytes(b"old")
        for invalid in (b"evil", b"good!", b""):
            self.download.return_value = io.BytesIO(invalid)
            with self.assertRaises(ValueError):
                piper.prepare(self.directory)
            self.assertEqual(self.path.read_bytes(), b"old")

    def test_prepare_all_previews_and_reuse_verified_model(self):
        self.download.return_value = io.BytesIO(b"good")
        with patch.object(piper, "PiperBackend") as factory:
            backend = factory.return_value
            backend.synthesize.side_effect = lambda text, tone: (
                f"{backend.speaker} {tone} {text}".encode()
            )
            piper.prepare(self.directory)
            piper.prepare(self.directory)
        self.download.assert_called_once_with(piper.SOURCE + piper.MODEL, timeout=60)
        previews = self.directory / "previews"
        self.assertEqual(len(list(previews.glob("*.wav"))), 24)
        for speaker in piper.PIPER_SPEAKERS:
            for tone in piper.EMOTIONS:
                sample = (previews / f"{speaker}-{tone}.wav").read_bytes().decode()
                self.assertEqual(sample, f"{speaker} {tone} {piper.SAMPLE_TEXT}")


class SynthesisTests(unittest.TestCase):
    def test_input_bounds_and_control_tokens(self):
        with self.assertRaises(ValueError):
            piper.PiperBackend("../지우")
        for text in ("", "?!😄", "^$_\ue103", "\u115f", "가" * 201, "W" * 200):
            with self.assertRaises(piper.UnpronounceableText):
                piper._chunks(text)
        self.assertEqual(piper._chunks("가$\ue103^😀 Ｂ2!!"), ["가 비이!"])
        self.assertEqual(piper._chunks("각" * 200), ["각" * 40] * 5)

    def test_tones_select_distinct_resonance_vectors(self):
        table = {
            "res": {"길이": 34, "노브": {"자리": 0, "배수": 0.5}, "감정꼬리": {"자리": 19, "배수": 1}},
            "감정": {"기쁨": 1, "비탄": 2, "분노": 3},
            "노브표": {str(i): [i] * 3 for i in range(1, 4)},
            "꼬리표": {str(i): [-i] * 15 for i in range(1, 4)},
        }
        for i, tone in enumerate(("neutral", "happy", "sad", "angry")):
            self.assertEqual(piper._resonance(table, tone), [i / 2] * 3 + [0] * 16 + [-i] * 15)

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "numpy가 설치되지 않았습니다.")
    def test_jamo_ids_and_pcm(self):
        import numpy as np

        backend = piper.PiperBackend("지우")
        backend.config = {
            "speaker_id_map": {"지우": 23},
            "inference": {"noise_scale": 0.667, "length_scale": 0.85, "noise_w": 0.8},
            "phoneme_id_map": {char: [i] for i, char in enumerate("_^$각")},
        }
        backend.table = {"res": {"길이": 34}}
        backend.session = Mock()
        backend.session.run.return_value = [np.array([[[-2.0, 0.0, 2.0]]])]
        data = backend.synthesize("각", "neutral")
        _, inputs = backend.session.run.call_args.args
        self.assertEqual(inputs["sid"].tolist(), [23])
        self.assertEqual(inputs["input"].tolist(), [[1, 0, 3, 0, 4, 0, 5, 0, 2]])
        self.assertEqual(inputs["input_lengths"].tolist(), [9])
        self.assertEqual(inputs["res"].shape, (1, 34))
        with wave.open(io.BytesIO(data)) as wav:
            self.assertEqual(wav.getparams()[:4], (1, 2, 22050, 3))
            self.assertEqual(wav.readframes(3), struct.pack("<hhh", -32767, 0, 32767))
        for invalid in ([], [float("nan")]):
            backend.session.run.return_value = [np.array(invalid)]
            with self.assertRaises(RuntimeError):
                backend.synthesize("각", "neutral")
