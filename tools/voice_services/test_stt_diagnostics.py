"""임시 폴더와 가상 발화로 Windows 전사 기록의 권한과 수명을 검사한다."""

import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

if sys.platform != "win32" or find_spec("win32file") is None:
    raise unittest.SkipTest("Windows와 pywin32가 필요합니다.")

import win32security
from aiohttp.test_utils import TestClient, TestServer

import stt_diagnostics as diagnostics
from service_stt import Config, create_app
from test_service_stt import PCM, TOKEN, WAV_HEADERS, wav


class TestSTTDiagnostics(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(diagnostics, "_local_app_data", return_value=root))
        self.directory = root / "RedVoice" / "STT-Diagnostics"
        self.recording = diagnostics.Recording()
        self.command = self.recording.command
        self.addCleanup(self.command, b"debug-stop")

    async def client(self, recognize):
        app = create_app(Config(token=TOKEN), recognize, recording=self.recording)
        client = TestClient(TestServer(app))
        self.addAsyncCleanup(client.close)
        await client.start_server()
        return client

    async def post(self, client, pcm=PCM, *, opt_in=True):
        headers = {**WAV_HEADERS, "Content-Type": "application/vnd.redvoice.wav-v2"}
        if opt_in:
            headers["X-RedVoice-Record"] = "1"
        async with client.post("/v2/transcribe", headers=headers, data=wav(pcm)) as response:
            self.assertEqual(response.status, 200)
            return (await response.json())["text"]

    def start(self):
        status = self.command(b"debug-start")
        self.assertFalse(status["error"])
        return self.directory / status["file"]

    def assert_private(self, path):
        info = win32security.GetFileSecurity(
            str(path),
            win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION,
        )
        owner, _ = diagnostics._security()
        self.assertEqual(info.GetSecurityDescriptorOwner(), owner)
        self.assertTrue(info.GetSecurityDescriptorControl()[0] & win32security.SE_DACL_PROTECTED)
        acl = info.GetSecurityDescriptorDacl()
        self.assertEqual(acl.GetAceCount(), 1)
        self.assertEqual(acl.GetAce(0)[0][0], win32security.ACCESS_ALLOWED_ACE_TYPE)
        self.assertEqual(acl.GetAce(0)[2], owner)

    async def test_only_successful_responses_are_recorded_verbatim(self):
        value = "  가상,  입력?!\t\n끝…  "
        client = await self.client(Mock(return_value=value))
        self.assertEqual(await self.post(client), value)
        self.assertFalse(self.directory.exists())
        path = self.start()
        before = datetime.now(timezone.utc) - timedelta(milliseconds=1)
        async with client.post("/transcribe", data=wav()) as response:
            self.assertEqual(response.status, 401)
        async with client.post("/transcribe", headers=WAV_HEADERS, data=b"bad") as response:
            self.assertEqual(response.status, 400)
        self.assertEqual(await self.post(client, opt_in=False), value)
        responses = [await self.post(client, bytes(2)), await self.post(client)]
        after = datetime.now(timezone.utc)
        self.assertEqual(self.command(b"debug-stop")["seconds"], 0)
        self.assertEqual(await self.post(client), value)

        self.assert_private(self.directory)
        self.assert_private(path)
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(responses, ["", value])
        self.assertEqual([row["text"] for row in rows], responses)
        self.assertEqual([row["duration_ms"] for row in rows], [0.0625, 200])
        for row in rows:
            self.assertEqual(set(row), {"timestamp", "duration_ms", "text"})
            instant = datetime.fromisoformat(row["timestamp"])
            self.assertEqual(instant.utcoffset(), timedelta(0))
            self.assertLessEqual(before, instant)
            self.assertLessEqual(instant, after)

    def test_deadline_cannot_be_extended_and_fresh_worker_starts_off(self):
        with patch.object(diagnostics, "time") as clock:
            clock.monotonic.return_value = 100
            self.assertIsNone(self.recording.ticket())
            path = self.start()
            ticket = self.recording.ticket()
            self.assertEqual(self.command(b"debug-status")["seconds"], 600)
            self.assertIsNone(diagnostics.Recording().ticket())
            clock.monotonic.return_value = 699.5
            self.assertEqual(self.command(b"debug-start")["seconds"], 1)
            self.assertEqual(self.recording.ticket(), ticket)
            clock.monotonic.return_value = 700
            self.recording.record(ticket, 100, "만료")
            self.assertIsNone(self.recording.ticket())
            self.assertEqual(self.command(b"debug-status")["seconds"], 0)
            self.assertEqual(path.stat().st_size, 0)

    async def test_inflight_requests_do_not_cross_recording_windows(self):
        files = []

        def recognize(pcm):
            # 첫 요청은 시작 전, 두 번째 요청은 이전 기록 중에 도착한다.
            self.command(b"debug-stop")
            files.append(self.start())
            return "테스트"

        client = await self.client(recognize)
        for _ in range(2):
            self.assertEqual(await self.post(client), "테스트")
        self.command(b"debug-stop")
        self.assertEqual(len(set(files)), 2)
        self.assertTrue(all(path.stat().st_size == 0 for path in files))

    def test_directory_with_inherited_permissions_is_rejected(self):
        self.directory.mkdir(parents=True)
        status = self.command(b"debug-start")
        self.assertTrue(status["error"])
        self.assertEqual(status["seconds"], 0)
        self.assertIsNone(self.recording.ticket())
        self.assertEqual(list(self.directory.iterdir()), [])

    async def test_write_failure_disables_recording_without_losing_response(self):
        client = await self.client(Mock(return_value="테스트"))
        path = self.start()
        with patch.object(diagnostics.win32file, "WriteFile", side_effect=OSError):
            self.assertEqual(await self.post(client), "테스트")
        status = self.command(b"debug-status")
        self.assertTrue(status["error"])
        self.assertEqual(status["seconds"], 0)
        self.assertIsNone(self.recording.ticket())
        self.assertEqual(path.stat().st_size, 0)
        self.assertNotEqual(self.start(), path)
