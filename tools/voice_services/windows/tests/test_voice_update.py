"""실제 트레이와 모델을 실행하지 않고 배포본 검증과 파일 복구를 점검한다."""

import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "winui"))
import voice_update as updater


def release(version, role="TTS", arch="x64"):
    return json.dumps(dict(version=version, role=role, arch=arch))


class UpdateTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = folder / "TTS"
        (self.root / "desktop").mkdir(parents=True)
        self.args = SimpleNamespace(
            root=self.root, zip=folder / "package.zip", version="0.10.0", role="TTS", arch="x64"
        )
        self.entries = {"desktop/" + f: b"new" for f in updater._runtime("TTS")}
        self.entries.update(
            {
                updater.RELEASE: release("0.10.0"),
                "service_tts.py": b"new",
                "requirements-tts.txt": b"aiohttp==3.14.5\n",
                "Install-VoiceTray.ps1": b"ignored",
                "piper_plus.py": b"ignored",
                "voice_character.py": b"character",
            }
        )
        self.protected = [
            "scheduled.mode",
            "qwen-fast.enabled",
            ".venv/python.exe",
            "secrets/token",
            "cache/weights",
            "piper-plus/piper-plus.onnx",
            "characters/voice/reference.wav",
            "native.dll",
        ]
        for name in self.protected + ["service_tts.py", "desktop/RedVoiceTTS.exe"]:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"old")
        (self.root / "voice-profile.txt").write_text("CLOVA")
        (self.root / "voice-settings.json").write_text(
            '{"VOICE_SERVICE_TOKEN_FILE":"secrets/token"}'
        )
        (self.root / "requirements-tts.txt").write_bytes(b"# comment\r\naiohttp==3.14.5\r\n")
        (self.root / updater.RELEASE).write_text(release("0.9.0"))
        self.backup = folder / "backup"
        self.backup.mkdir()
        self.tray = Mock(ui=None, scheduled=False)

    def bundle(self):
        with zipfile.ZipFile(self.args.zip, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in self.entries.items():
                archive.writestr(name, data)
        self.args.sha256 = hashlib.sha256(self.args.zip.read_bytes()).hexdigest()
        self.stage = Path(tempfile.mkdtemp(dir=self.root.parent))

    def stage_bundle(self):
        self.bundle()
        return updater._stage(self.args, self.stage)

    def apply(self, files):
        return updater._apply(self.root, self.stage, self.backup, files, self.tray)

    def test_only_profile_workers_and_desktop_change(self):
        files = self.stage_bundle()
        self.assertEqual(set(files), {"desktop", "service_tts.py", "requirements-tts.txt"})
        self.assertEqual(self.apply(files), "ok")
        self.tray.command.assert_called_once_with("--check")
        self.tray.start.assert_called_once()
        for name in self.protected:
            self.assertEqual((self.root / name).read_bytes(), b"old")
        self.assertEqual(
            (self.root / "voice-settings.json").read_text(),
            '{"VOICE_SERVICE_TOKEN_FILE":"secrets/token"}',
        )
        self.assertEqual((self.root / "service_tts.py").read_bytes(), b"new")
        self.assertFalse((self.root / "Install-VoiceTray.ps1").exists())
        self.assertFalse((self.root / "voice_character.py").exists())

    def test_local_requires_and_adds_character_worker(self):
        (self.root / "voice-profile.txt").write_text("Local")
        for file in ("requirements-tts-local.txt", "requirements-tts-piper.txt", "piper_plus.py"):
            (self.root / file).write_bytes(b"same")
            self.entries[file] = b"same"
        character = self.entries.pop("voice_character.py")
        with self.assertRaisesRegex(updater.Refused, "ARCHIVE"):
            self.stage_bundle()
        self.entries["voice_character.py"] = character
        files = self.stage_bundle()
        self.assertIn("voice_character.py", files)
        self.assertEqual(self.apply(files), "ok")
        self.assertEqual((self.root / "voice_character.py").read_bytes(), character)
        self.assertEqual((self.root / "characters/voice/reference.wav").read_bytes(), b"old")

    def test_unsafe_members_and_collisions(self):
        link = zipfile.ZipInfo("desktop/link.dll")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        for name in (
            "../file",
            "C:/test",
            "desktop/../test",
            "desktop\\..\\test",
            "//test/path",
            "desktop/CON.dll",
            "desktop/LPT1.dll",
            "desktop/./x.dll",
            "desktop/x.dll:data",
            "desktop/x./y.dll",
            "desktop/CoreCLR.dll",
            "desktop/coreclr.dll/sub.dll",
            "desktop/.venv/x.dll",
            "desktop/key.txt",
            "voice-settings.json",
            "characters/voice/reference.wav",
            "service_stt.py",
            link,
        ):
            with self.subTest(name=name):
                self.entries[name] = b"bad"
                with self.assertRaises(updater.Refused):
                    self.stage_bundle()
                del self.entries[name]

    def test_manifest_digest_and_size(self):
        for manifest in (
            release("0.10.0", "STT"),
            release("0.10.0", arch="arm64"),
            release("1.0.0"),
        ):
            self.entries[updater.RELEASE] = manifest
            with self.assertRaises(updater.Refused):
                self.stage_bundle()
        self.entries[updater.RELEASE] = release("0.9.0")
        self.args.version = "0.9.0"
        with self.assertRaises(updater.Refused):
            self.stage_bundle()
        self.bundle()
        self.args.sha256 = "0" * 64
        with self.assertRaises(updater.Refused):
            updater._stage(self.args, self.stage)
        for limit in ("MAX_ZIP", "MAX_EXPANDED"):
            with patch.object(updater, limit, 64), self.assertRaises(updater.Refused):
                self.stage_bundle()

    def test_changed_requirements_or_incomplete_runtime(self):
        self.entries["requirements-tts.txt"] = b"aiohttp==4"
        with self.assertRaisesRegex(updater.Refused, "DEPENDENCIES"):
            self.stage_bundle()
        del self.entries["desktop/coreclr.dll"]
        with self.assertRaisesRegex(updater.Refused, "ARCHIVE"):
            self.stage_bundle()

    def test_native_worker_preserved(self):
        (self.root / "voice-profile.txt").write_text("SparkCUDA")
        workers, skip, vulkan = updater._workers(self.root, "STT")
        self.assertFalse(vulkan)
        self.assertIn("whisper_cpp_backend.py", workers)
        self.assertIn("stt_diagnostics.py", workers)
        self.assertIn("RedVoiceWhisper-arm64.dll", skip)
        self.assertIn("ggml-silero-v6.2.0.bin", skip)

    def prepare_stt(self, profile, extended=True):
        self.root = self.args.root = self.root.parent / profile
        self.args.role = "STT"
        (self.root / "desktop").mkdir(parents=True)
        (self.root / "voice-profile.txt").write_text(profile)
        (self.root / updater.RELEASE).write_text(release("0.9.0", "STT"))
        self.entries = {"desktop/" + name: b"new" for name in updater._runtime("STT")}
        self.entries[updater.RELEASE] = release(self.args.version, "STT")
        self.entries["desktop/voice_update.py"] = Path(updater.__file__).read_bytes()
        files = {"service_stt.py", "stt_diagnostics.py"}
        if profile in ("CPU", "CUDA"):
            files.add("requirements-stt.txt")
        if extended:
            files |= updater.WHISPER
            for name in ("RedVoiceWhisper.dll", "ggml-silero-v6.2.0.bin"):
                (self.root / name).write_bytes(b"keep")
        for name in files:
            (self.root / name).write_bytes(b"old")
            self.entries[name] = b"old" if name.startswith("requirements-") else b"new"

    def test_extended_stt_requires_compatible_update_before_stopping(self):
        for profile in ("CPU", "CUDA", "WhisperCppVulkan"):
            with self.subTest(profile=profile):
                self.prepare_stt(profile)
                self.assertIn("whisper_cpp_backend.py", self.stage_bundle())
                for marker in (b"old", b"STT_VULKAN_ABI = 2", b"# STT_VULKAN_ABI = 1"):
                    self.entries["desktop/voice_update.py"] = marker
                    with self.assertRaisesRegex(updater.Refused, "VULKAN"):
                        self.apply(self.stage_bundle())
                self.tray.stop.assert_not_called()
                self.assertEqual((self.root / "service_stt.py").read_bytes(), b"old")

    def test_dual_update_keeps_models_and_native_assets(self):
        self.prepare_stt("CPU")
        config = self.root / "voice-settings.json"
        config.write_text('{"STT_ALTERNATE_MODEL":"desktop/RedVoiceSTT.dll"}')
        with self.assertRaisesRegex(updater.Refused, "INSTALL"):
            self.stage_bundle()
        config.write_text('{"STT_ALTERNATE_MODEL":"ggml-small.bin"}')
        (self.root / "ggml-small.bin").write_bytes(b"keep")
        del self.entries["whisper_cpp_backend.py"]
        with self.assertRaisesRegex(updater.Refused, "ARCHIVE"):
            self.stage_bundle()
        self.entries["whisper_cpp_backend.py"] = b"new"
        self.entries["RedVoiceWhisper-x64.dll"] = b"skip"
        self.entries["ggml-silero-v6.2.0.bin"] = b"skip"
        self.assertEqual(self.apply(self.stage_bundle()), "ok")
        self.assertEqual((self.root / "whisper_cpp_backend.py").read_bytes(), b"new")
        self.assertEqual((self.root / "service_stt.py").read_bytes(), b"new")
        for name in ("ggml-small.bin", "RedVoiceWhisper.dll", "ggml-silero-v6.2.0.bin"):
            self.assertEqual((self.root / name).read_bytes(), b"keep")
        self.assertFalse((self.root / "RedVoiceWhisper-x64.dll").exists())

    def test_basic_cpu_update_needs_no_vulkan_marker_or_worker(self):
        self.prepare_stt("CPU", extended=False)
        self.entries["desktop/voice_update.py"] = b"old"
        self.assertNotIn("whisper_cpp_backend.py", self.stage_bundle())

    def test_personal_files_and_secret_paths_block_replacement(self):
        custom = self.root / "desktop/photo.png"
        custom.write_bytes(b"mine")
        with self.assertRaisesRegex(updater.Refused, "INSTALL"):
            self.stage_bundle()
        self.assertEqual(custom.read_bytes(), b"mine")
        custom.unlink()
        with patch.dict(os.environ, CLOVA_CLIENT_ID_FILE="secrets/../requirements-tts.txt"):
            with self.assertRaisesRegex(updater.Refused, "INSTALL"):
                self.stage_bundle()
        config = self.root / "voice-settings.json"
        config.write_text('{"VOICE_SERVICE_TOKEN_FILE":"desktop/coreclr.dll"}')
        with self.assertRaisesRegex(updater.Refused, "INSTALL"):
            self.stage_bundle()

    def test_scheduled_start_retries_and_checks_worker_in_task_environment(self):
        self.tray.scheduled = True
        self.tray.options = {}
        self.tray.command.side_effect = [1, 0, 0]
        self.tray.start.side_effect = lambda: updater.Tray.start(self.tray)
        with patch.object(updater.subprocess, "Popen") as popen, patch.object(
            updater.time, "sleep"
        ):
            popen.return_value.poll.return_value = None
            self.assertEqual(self.apply(self.stage_bundle()), "ok")
        commands = [call.args[0] for call in self.tray.command.call_args_list]
        self.assertEqual(commands, ["--start", "--start", "--update-ready"])

    def test_failed_start_rolls_back(self):
        self.tray.start.side_effect = [RuntimeError, None]
        self.assertEqual(self.apply(self.stage_bundle()), "rollback")
        self.assertEqual(self.tray.start.call_count, 2)
        self.assertEqual((self.root / "desktop/RedVoiceTTS.exe").read_bytes(), b"old")
        self.assertEqual((self.root / "service_tts.py").read_bytes(), b"old")
        self.assertFalse(any(self.backup.iterdir()))

    def fail_new_tray(self, fail_restored_stop=False):
        self.tray.scheduled = True
        ui = Mock()
        ui.poll.return_value = None
        exe = self.root / "desktop/RedVoiceTTS.exe"
        worker = self.root / "service_tts.py"

        def start():
            if exe.read_bytes() == b"new":
                self.tray.ui = ui
                raise RuntimeError("not ready")
            self.assertEqual(worker.read_bytes(), b"old")

        def command(flag):
            if exe.read_bytes() == b"new":
                if flag == "--exit":
                    raise OSError("cannot launch")
                raise subprocess.CalledProcessError(1, flag)
            self.assertEqual(flag, "--update-stop")
            if self.tray.start.called:
                # 이전 제어기가 워커 종료를 확인하기 전에는 워커 파일에 손대지 않는다.
                self.assertEqual(worker.read_bytes(), b"new")
                if fail_restored_stop:
                    raise subprocess.CalledProcessError(1, flag)

        self.tray.start.side_effect = start
        self.tray.stop.side_effect = lambda: updater.Tray.stop(self.tray)
        self.tray.command.side_effect = command
        return ui

    def test_broken_new_commands_stop_owned_ui_and_restore_with_old_exe(self):
        ui = self.fail_new_tray()
        self.assertEqual(self.apply(self.stage_bundle()), "rollback")
        ui.kill.assert_called_once_with()
        ui.wait.assert_called_once_with(timeout=10)
        commands = [call.args[0] for call in self.tray.command.call_args_list]
        self.assertEqual(commands, ["--update-stop", "--exit", "--update-stop", "--update-stop"])
        self.assertEqual(self.tray.start.call_count, 2)
        self.assertFalse(any(self.backup.iterdir()))

    def test_unconfirmed_stop_preserves_worker_and_backup(self):
        self.fail_new_tray(fail_restored_stop=True)
        with self.assertRaises(subprocess.CalledProcessError):
            self.apply(self.stage_bundle())
        self.assertEqual(self.tray.start.call_count, 1)
        self.assertEqual((self.root / "desktop/RedVoiceTTS.exe").read_bytes(), b"old")
        self.assertEqual((self.root / "service_tts.py").read_bytes(), b"new")
        self.assertEqual((self.backup / "service_tts.py").read_bytes(), b"old")

    def test_locked_worker_rolls_back_partial_move(self):
        files = self.stage_bundle()
        move = updater._move

        def locked(source, target):
            if source == self.stage / "service_tts.py":
                raise PermissionError
            move(source, target)

        with patch.object(updater, "_move", locked):
            self.assertEqual(self.apply(files), "rollback")
        self.assertEqual((self.root / "service_tts.py").read_bytes(), b"old")
        self.assertEqual((self.root / "desktop/RedVoiceTTS.exe").read_bytes(), b"old")

    @unittest.skipUnless(os.name == "nt", "Windows 전용")
    def test_real_handshake_lock_and_cancel(self):
        script = self.root / "desktop/voice_update.py"
        script.write_bytes(Path(updater.__file__).read_bytes())
        self.bundle()
        command = [
            sys.executable,
            "-I",
            "-B",
            str(script),
            "--zip",
            str(self.args.zip),
            "--sha256",
            self.args.sha256,
            "--role",
            "TTS",
            "--arch",
            "x64",
            "--version",
            "0.10.0",
            "--pid",
            str(os.getpid()),
        ]
        settings_lock = self.root / "voice-settings.json.lock"
        with settings_lock.open("xb"):
            blocked = subprocess.run(command, capture_output=True, input=b"", timeout=15)
            self.assertEqual(blocked.stdout.strip(), b"FAILED:BUSY")
            self.assertFalse((self.root / ".install-redvoice.lock").exists())
        settings_lock.unlink()
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as first:
            try:
                self.assertEqual(first.stdout.readline().strip(), b"READY")
                with self.assertRaises(FileExistsError):
                    with settings_lock.open("xb"):
                        pass
                second = subprocess.run(command, capture_output=True, input=b"", timeout=15)
                self.assertEqual(second.stdout.strip(), b"FAILED:BUSY")
            finally:
                first.communicate(input=b"CANCEL\n", timeout=15)
        self.assertFalse((self.root / ".install-redvoice.lock").exists())
        self.assertFalse(settings_lock.exists())
        self.assertFalse((self.root / ".voice-update-result").exists())
        self.assertEqual((self.root / "service_tts.py").read_bytes(), b"old")
