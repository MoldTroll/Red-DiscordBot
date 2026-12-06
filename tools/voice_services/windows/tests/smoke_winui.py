"""임시 폴더와 HTTP 대역으로 WinUI 트레이, CLI, MCP와 백그라운드 호스트를 검사한다."""

import argparse
from contextlib import ExitStack, contextmanager
from itertools import count
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
from threading import Timer

from smoke_tray import TIMEOUT, Tray, exercise, expect, stop_if_running, until, watch_processes


class Desktop(Tray):
    def __init__(self, role, build, temporary, stack):
        self.directory = temporary / role
        self.exe = self.directory / "desktop" / f"RedVoice{role}.exe"
        shutil.copytree(
            build / f"RedVoice{role}" / "desktop", self.exe.parent, copy_function=os.link
        )
        subprocess.run(
            [sys.executable, "-m", "venv", "--without-pip", str(self.directory / ".venv")],
            check=True,
            timeout=TIMEOUT,
        )
        shutil.copyfile(
            Path(__file__).with_name("mock_worker.py"),
            self.directory / f"service_{role.lower()}.py",
        )
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("VOICE_", "STT_", "TTS_", "CLOVA_", "HF_", "SMOKE_"))
        }
        self.env["MOCK_CONTENT"] = secrets.token_hex(24)
        self.token = secrets.token_hex(24)
        secret_file = temporary / f"{role}.token"
        secret_file.write_text(self.token, encoding="ascii")
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            self.port = reservation.getsockname()[1]
        patch = {"VOICE_PORT": str(self.port), "VOICE_SERVICE_TOKEN_FILE": str(secret_file)}
        if role == "STT":
            model = self.directory / "model"
            model.mkdir()
            for name in ("model.bin", "config.json", "tokenizer.json"):
                (model / name).touch()
            patch.update(STT_MODEL="model", STT_CPU_THREADS="3")
            self.env.update(SMOKE_SETTING="STT_CPU_THREADS", SMOKE_EXPECTED="3")
        else:
            patch.update(TTS_BACKEND="qwen", TTS_TIMEOUT_SECONDS="40")
            self.env.update(
                SMOKE_SETTING="TTS_TIMEOUT_SECONDS", SMOKE_EXPECTED="40", SMOKE_LOCAL_TTS="1"
            )
        profile = "CPU" if role == "STT" else "Local"
        (self.directory / "voice-profile.txt").write_text(profile, encoding="ascii")
        (self.directory / ".voice-updates-disabled").touch()
        self.output = stack.enter_context((self.directory / "output.txt").open("wb"))
        self.configure(patch)
        self.owner = self.launch("--tray" if role == "STT" else "--background", stack)
        self.generation()
        if role == "TTS":
            # 백그라운드 호스트가 먼저 시작된 경우 트레이 종료 후에도 워커가 살아 있어야 한다.
            self.desktop = self.launch("--tray", stack)
        # 기존 회귀 검사가 토큰 파일을 교체할 때 사용한다. 호스트는 저장한 설정만 읽는다.
        self.env["VOICE_SERVICE_TOKEN_FILE"] = str(secret_file)

    def launch(self, mode, stack):
        process = subprocess.Popen(
            [self.exe, mode],
            cwd=self.directory,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=self.output,
            stderr=self.output,
        )
        stack.callback(stop_if_running, process)
        return process

    def command(self, *args):
        # 중복 실행 검사에서 사용자 화면에 설정 창을 띄우지 않는다.
        return super().command(*(args or ("--tray",)))

    def configure(self, patch):
        def cli(expected, *args):
            result = subprocess.run(
                [self.exe, *args],
                cwd=self.directory,
                env=self.env,
                capture_output=True,
                timeout=TIMEOUT,
            )
            self.check_private(result.stdout + result.stderr)
            expect(result.returncode, expected, args[0])
            return result.stdout.decode("utf-8").strip()

        before = cli(0, "--revision")
        cli(1, "--check")
        path = self.directory / "patch.json"
        path.write_text(json.dumps(patch), encoding="utf-8")
        if self.directory.name == "TTS":
            profile = self.directory / "voice-profile.txt"
            profile.write_text("CLOVA", encoding="ascii")
            cli(1, "--apply", path, "--expect", before)
            expect(cli(0, "--revision"), before, "CLOVA installation rejects Qwen")
            profile.write_text("Local", encoding="ascii")
        self.env["VOICE_HOST"] = "localhost"
        current = cli(0, "--apply", path, "--expect", before)
        del self.env["VOICE_HOST"]
        stored = json.loads((self.directory / "voice-settings.json").read_bytes())
        expect(stored == patch, True, "save only explicit settings")
        expect(current != before, True, "revision changed")
        cli(0, "--check")
        path.write_text('{"VOICE_PORT":"12345"}', encoding="utf-8")
        cli(1, "--apply", path, "--expect", before)
        path.write_text('{"VOICE_PORT":"0"}', encoding="utf-8")
        cli(1, "--apply", path, "--expect", current)
        expect(cli(0, "--revision"), current, "stale or invalid edits preserve settings")
        self.check_private((self.directory / "voice-settings.json").read_bytes())
        if self.directory.name == "STT":
            self.exercise_vulkan(cli, current)

    def exercise_vulkan(self, cli, revision):
        # 파일이 없는 설치본과 확장 설치본을 구분한다. 대역 DLL은 로드하지 않는다.
        config = self.directory / "voice-settings.json"
        path = self.directory / "patch.json"
        native = {"STT_BACKEND": "whisper.cpp", "STT_DEVICE": "vulkan"}
        cpu = {"STT_BACKEND": "faster-whisper", "STT_DEVICE": "cpu"}
        path.write_text(json.dumps(native), encoding="utf-8")
        cli(1, "--apply", path, "--expect", revision)
        for name in ("RedVoiceWhisper.dll", "whisper_cpp_backend.py", "ggml-silero-v6.2.0.bin"):
            (self.directory / name).touch()
        runtime = self.directory / "vulkan"
        runtime.mkdir()
        for name in ("whisper.dll", "ggml-base.dll", "ggml.dll", "ggml-cpu.dll", "ggml-small.bin"):
            (runtime / name).touch()
        cli(1, "--apply", path, "--expect", revision)
        expect(cli(0, "--revision"), revision, "missing Vulkan DLL preserves CPU configuration")
        (runtime / "ggml-vulkan.dll").touch()
        image = self.exe.read_bytes()
        offset = struct.unpack_from("<I", image, 0x3C)[0]
        if struct.unpack_from("<H", image, offset + 4)[0] != 0x8664:
            cli(1, "--apply", path, "--expect", revision)
            return

        first = cli(0, "--apply", path, "--expect", revision)
        cli(0, "--check")
        saved = json.loads(config.read_bytes())
        expect(saved["STT_MODEL"], r"vulkan\ggml-small.bin", "installed model default")
        expect(saved["STT_ALTERNATE_MODEL"], "model", "CPU model retained")
        profile = self.directory / "voice-profile.txt"
        profile.write_text("WhisperCppVulkan", encoding="ascii")
        cli(0, "--check")
        path.write_text(json.dumps(cpu), encoding="utf-8")
        cli(1, "--apply", path, "--expect", first)
        profile.write_text("CPU", encoding="ascii")
        (runtime / "custom.bin").touch()
        path.write_text(json.dumps({"STT_COMPUTE_TYPE": "invalid"}), encoding="utf-8")
        cli(1, "--apply", path, "--expect", first)
        expect(cli(0, "--revision"), first, "invalid inactive precision leaves settings unchanged")
        with self.mcp(write=True) as call:
            settings = call("voice_settings")
            expect(settings["values"]["STT_DEVICE"], "vulkan", "CLI and MCP see the same device")
            expect(
                "STT_COMPUTE_TYPE" in settings["values"], False, "no CTranslate2 type for Vulkan"
            )
            for key in ("STT_MODEL", "STT_ALTERNATE_MODEL", "STT_WHISPER_CPP_DIR"):
                expect(settings["paths"][key] is True, True, "MCP hides model paths")
                expect(key in settings["values"], False, "MCP omits private path values")
            for invalid in (
                {"STT_BACKEND": "faster-whisper"},
                {"STT_DEVICE": "cuda"},
                {"STT_COMPUTE_TYPE": "invalid"},
            ):
                call("voice_apply", error=True, expected_revision=first, patch=invalid)
            lock = self.directory / ".install-redvoice.lock"
            lock.touch(exist_ok=False)
            try:
                call("voice_apply", error=True, expected_revision=first, patch=cpu)
                path.write_text(json.dumps(cpu), encoding="utf-8")
                cli(1, "--apply", path, "--expect", first)
            finally:
                lock.unlink()
            expect(cli(0, "--revision"), first, "update excludes concurrent CLI and MCP writes")
            call("voice_apply", error=True, expected_revision=revision, patch=cpu)
            current = first
            for patch in ({"STT_MODEL": r"vulkan\custom.bin"}, cpu, native, cpu):
                current = call("voice_apply", expected_revision=current, patch=patch)["revision"]
            expect(call("voice_settings")["values"]["STT_COMPUTE_TYPE"], "int8", "return to INT8")
            for device, precision, restored in (
                ("cpu", "float32", "float32"),
                ("cpu", "bfloat16", "bfloat16"),
                ("cpu", "int8_bfloat16", "int8_bfloat16"),
                ("cuda", "float16", "int8"),
                ("cuda", "int8_float16", "int8"),
            ):
                custom = {"STT_DEVICE": device, "STT_COMPUTE_TYPE": precision}
                for patch in (custom, native, cpu):
                    current = call("voice_apply", expected_revision=current, patch=patch)[
                        "revision"
                    ]
                expect(call("voice_settings")["values"]["STT_COMPUTE_TYPE"], restored, "CPU type")
            for patch in (
                {"STT_DEVICE": "cuda", "STT_COMPUTE_TYPE": "float16"},
                {"STT_DEVICE": "cpu"},
            ):
                current = call("voice_apply", expected_revision=current, patch=patch)["revision"]
            expect(call("voice_settings")["values"]["STT_COMPUTE_TYPE"], "int8", "CUDA to CPU")
            call("voice_apply", expected_revision=current, patch=native)
            # 이전 버전에서 Vulkan 활성 중 잘못된 정밀도를 저장한 경우도 복귀할 수 있다.
            legacy = json.loads(config.read_bytes())
            legacy["STT_COMPUTE_TYPE"] = "invalid"
            config.write_text(json.dumps(legacy), encoding="utf-8")
            call("voice_apply", expected_revision=cli(0, "--revision"), patch=cpu)
            expect(
                call("voice_settings")["values"]["STT_COMPUTE_TYPE"], "int8", "repair legacy type"
            )
        cli(0, "--check")
        saved = json.loads(config.read_bytes())
        expect(saved["STT_MODEL"], "model", "CPU model restored")
        expect(saved["STT_ALTERNATE_MODEL"], r"vulkan\custom.bin", "custom GGML model retained")
        expect(saved["STT_CPU_THREADS"], "3", "switch preserves unrelated edits")

    def check_private(self, content):
        for marker in (self.token, self.env["MOCK_CONTENT"]):
            for encoding in ("ascii", "utf-16-le"):
                if marker.encode(encoding) in content:
                    raise RuntimeError(f"{self.exe.name} exposed a test credential or content")

    @contextmanager
    def mcp(self, write=False):
        args = [self.exe, "--mcp"]
        if write:
            args.append("--write")
        with subprocess.Popen(
            args,
            cwd=self.directory,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.output,
        ) as server:
            ids = count(1)

            def send(message):
                server.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
                server.stdin.flush()

            def request(method, **params):
                ticket = next(ids)
                send({"id": ticket, "method": method, "params": params})
                line = server.stdout.readline()
                self.check_private(line)
                reply = json.loads(line)
                expect(reply["jsonrpc"], "2.0", method)
                expect(reply["id"], ticket, method)
                return reply

            def call(name, error=False, **arguments):
                reply = request("tools/call", name=name, arguments=arguments)
                failed = "error" in reply or reply["result"].get("isError", False)
                expect(failed, error, name)
                if not failed:
                    return json.loads(reply["result"]["content"][0]["text"])

            # 응답이 누락돼도 표준 출력 읽기에서 시험이 무한 대기하지 않게 한다.
            timeout = Timer(2 * TIMEOUT, server.kill)
            timeout.start()
            try:
                version = "2025-11-25"
                initialized = request(
                    "initialize",
                    protocolVersion=version,
                    capabilities={},
                    clientInfo={"name": "red-voice-test", "version": "1"},
                )["result"]
                expect(initialized["protocolVersion"], version, "MCP handshake")
                send({"method": "notifications/initialized"})
                tools = request("tools/list")["result"]["tools"]
                expected = {"voice_settings", "voice_validate", "voice_status"}
                if write:
                    expected.update(("voice_apply", "voice_control", "voice_login"))
                    if self.directory.name == "STT":
                        tool = next(tool for tool in tools if tool["name"] == "voice_apply")
                        fields = tool["inputSchema"]["properties"]["patch"]["properties"]
                        expect("vulkan" in fields["STT_DEVICE"]["enum"], True, "MCP Vulkan schema")
                        expect(
                            "Vulkan0" in fields["STT_DEVICE"]["description"],
                            True,
                            "Vulkan GPU index",
                        )
                        expect(
                            "invalid" in fields["STT_COMPUTE_TYPE"]["enum"],
                            False,
                            "precision enum",
                        )
                    elif (self.directory / "voice-profile.txt").read_text().strip() == "Local":
                        expected.update(
                            ("voice_characters", "voice_design", "voice_preview", "voice_adjust")
                        )
                expect({tool["name"] for tool in tools}, expected, "MCP permissions")
                yield call
                server.stdin.close()
                expect(server.wait(timeout=TIMEOUT), 0, "MCP exit")
            finally:
                timeout.cancel()
                stop_if_running(server)

    def exercise_mcp(self):
        role = self.directory.name
        field = "STT_MAX_SECONDS" if role == "STT" else "TTS_MAX_REQUESTS_PER_MINUTE"
        path = self.directory / "voice-settings.json"
        original = path.read_bytes()
        with self.mcp() as call:
            settings = call("voice_settings")
            expect(settings["role"], role, "MCP role")
            expect(settings["values"]["VOICE_PORT"], str(self.port), "MCP settings")
            expect("VOICE_SERVICE_TOKEN_FILE" in settings["values"], False, "MCP private paths")
            expect(call("voice_validate")["valid"], True, "MCP validation")
            if role == "TTS":
                expect("TTS_QWEN_SPEAKER" in json.loads(original), False, "legacy Qwen settings")
                expect(settings["values"]["TTS_QWEN_SPEAKER"], "Sohee", "default Qwen speaker")
            before = settings["revision"]
            call("voice_apply", error=True, expected_revision=before, patch={field: "25"})
            call("voice_control", error=True, action="stop")
            call("voice_design", error=True, description="소년", text="안녕.")
            call("voice_characters", error=True, offset=0)
            expect(call("voice_status")["state"], "ready", "MCP read-only worker")

        with self.mcp(write=True) as call:
            patch = {field: "25"}
            if role == "TTS":
                call(
                    "voice_apply",
                    error=True,
                    expected_revision=before,
                    patch={"TTS_QWEN_SPEAKER": "../Sohee"},
                )
                expect(path.read_bytes() == original, True, "invalid speaker preserves settings")
                patch["TTS_QWEN_SPEAKER"] = "Ono_Anna"
            updated = call("voice_apply", expected_revision=before, patch=patch)
            expect(updated["revision"] != before, True, "MCP revision changed")
            call("voice_apply", error=True, expected_revision=before, patch={field: "20"})
            values = call("voice_settings")["values"]
            for key, value in patch.items():
                expect(values[key], value, "MCP stale patch")
            stored = json.loads(path.read_bytes())
            expect(stored == {**json.loads(original), **patch}, True, "MCP merge")
            running = call("voice_status")
            expect(running["revision"], before, "worker unchanged before restart")
            if role == "TTS":
                expect(running["voice"]["speaker"], "Sohee", "speaker before restart")
            else:
                expect("voice" in running, False, "STT status unchanged")
            previous = self.generation()
            call("voice_control", action="restart")
            self.generation(previous)
            until(lambda: self.command("--status") == 0, "ready after MCP restart")
            expect(call("voice_status")["revision"], updated["revision"], "MCP worker revision")
        self.check_private(path.read_bytes())

    def exercise_characters(self):
        # 연결을 닫으면 생성 프로세스와 잠금이 해제되어 다음 연결에서 작업할 수 있어야 한다.
        helper = self.directory / "voice_character.py"
        helper.write_text(
            "import os, time\nfrom pathlib import Path\n"
            "Path('generating.tmp').write_text(str(os.getpid()))\n"
            "Path('generating.tmp').rename('generating.pid')\ntime.sleep(120)\n",
            encoding="utf-8",
        )
        with ExitStack() as processes:
            with self.mcp(write=True) as call:
                job = call("voice_design", description="소년", text="안녕.")
                pid = self.directory / "generating.pid"
                until(pid.exists, "character generation started")
                exited = processes.enter_context(watch_processes([int(pid.read_text())]))
                expect(call("voice_preview", id=job["id"])["state"], "generating", "pending job")
                call("voice_design", error=True, description="소년", text="안녕.")
            until(exited, "generation stopped after disconnect")
            until(lambda: not (self.directory / ".character.lock").exists(), "generation unlocked")

        # GPU와 SoX 없이도 실제 프로필 저장·검증과 튜닝값 전달을 검사한다.
        source = Path(__file__).resolve().parents[2] / "voice_character.py"
        script = source.read_text(encoding="utf-8").replace(
            "    sys.exit(main())",
            "    _design = lambda p: _header(48000) + bytes([1, 0]) * 24000\n"
            "    _sox = lambda: None\n"
            "    adjust_audio = lambda wav, profile: wav\n"
            '    assert sys.flags.isolated and "VOICE_SERVICE_TOKEN_FILE" not in os.environ\n'
            "    sys.exit(main())",
        )
        helper.write_text(script, encoding="utf-8")
        with self.mcp(write=True) as call:

            def preview(job):
                def check():
                    result = call("voice_preview", id=job["id"])
                    return result if result["state"] == "ready" else None

                return until(check, "character preview")

            before = call("voice_settings")["revision"]
            call("voice_preview", error=True, id="../secrets")
            call("voice_design", error=True, description="x" * 801, text="안녕.")
            call("voice_design", error=True, description="소년", text=" ")
            first = preview(call("voice_design", description="조용한 소년", text="안녕."))
            expect(first["description"], "조용한 소년", "Korean design")
            expect(Path(first["preview_path"]).is_file(), True, "local preview")
            call("voice_adjust", error=True, source=first["id"], pitch=-4, speed=1)
            second = preview(call("voice_adjust", source=first["id"], pitch=-1.5, speed=0.96))
            expect((second["pitch"], second["speed"]), (-1.5, 0.96), "saved tuning")
            expect(second["id"] != first["id"], True, "preserve original")
            expect(len(call("voice_characters", offset=0)["characters"]), 2, "character list")
            expect(call("voice_settings")["revision"], before, "preview leaves worker alone")
            patch = {"TTS_BACKEND": "qwen-character", "TTS_QWEN_CHARACTER": second["id"]}
            call(
                "voice_apply",
                error=True,
                expected_revision=before,
                patch={**patch, "TTS_QWEN_CHARACTER": "0" * 32},
            )
            revision = call("voice_apply", expected_revision=before, patch=patch)["revision"]
            values = call("voice_settings")["values"]
            expect(values["TTS_QWEN_CHARACTER"], second["id"], "selected character")
            expect("TTS_QWEN_SPEAKER" in values, False, "inactive Qwen speaker")
            expect(call("voice_status")["voice"]["speaker"], "Ono_Anna", "pending character")
            previous = self.generation()
            call("voice_control", action="restart")
            self.generation(previous)
            until(lambda: self.command("--status") == 0, "character ready after restart")
            running = call("voice_status")
            expect(running["revision"], revision, "character worker revision")
            expect(
                running["voice"],
                {
                    "backend": "qwen-character",
                    "speaker": None,
                    "character_id": second["id"],
                    "pitch": second["pitch"],
                    "speed": second["speed"],
                },
                "running character and tuning without private metadata",
            )

    def exercise_piper(self):
        config = self.directory / "voice-settings.json"
        original = config.read_bytes()
        profile = self.directory / "voice-profile.txt"
        patch = {"TTS_BACKEND": "piper"}
        with self.mcp(write=True) as call:
            revision = call("voice_settings")["revision"]

            def reject(patch):
                call("voice_apply", error=True, expected_revision=revision, patch=patch)
                expect(config.read_bytes() == original, True, "failed switch preserves settings")

            # 모델이나 실행 환경이 없으면 현재 엔진을 바꾸지 않는다.
            reject(patch)
            for name in (
                "piper_plus.py",
                ".venv/Lib/site-packages/numpy/__init__.py",
                ".venv/Lib/site-packages/onnxruntime/__init__.py",
                "piper-plus/piper-plus.onnx",
                "piper-plus/piper-plus.onnx.json",
                "piper-plus/emotion/emotion_resonance.json",
            ):
                path = self.directory / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"mock")
            profile.write_text("CLOVA", encoding="ascii")
            reject(patch)
            profile.write_text("Piper", encoding="ascii")
            reject({"TTS_BACKEND": "qwen"})
            profile.write_text("Local", encoding="ascii")
            reject({**patch, "TTS_PIPER_SPEAKER": "Sohee"})

            revision = call("voice_apply", expected_revision=revision, patch=patch)["revision"]
            profile.write_text("Piper", encoding="ascii")
            values = call("voice_settings")["values"]
            expect(values["TTS_PIPER_SPEAKER"], "nangdok", "default Piper speaker")
            expect("TTS_QWEN_SPEAKER" in values, False, "inactive speaker hidden")
            patch["TTS_PIPER_SPEAKER"] = "지우"
            revision = call("voice_apply", expected_revision=revision, patch=patch)["revision"]
            expect(call("voice_settings")["values"]["TTS_PIPER_SPEAKER"], "지우", "Piper speaker")
            stored = json.loads(config.read_bytes())
            expect(stored == {**json.loads(original), **patch}, True, "engine switch merge")
            previous = self.generation()
            call("voice_control", action="restart")
            self.generation(previous)
            until(lambda: self.command("--status") == 0, "Piper ready after restart")
            running = call("voice_status")
            expect(running["revision"], revision, "Piper worker revision")
            expect(
                running["voice"],
                {
                    "backend": "piper",
                    "speaker": "지우",
                    "character_id": None,
                    "pitch": None,
                    "speed": None,
                },
                "Piper status excludes inactive character",
            )
        self.check_private(config.read_bytes())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-dir", type=Path, default=Path("dist/voice-winui"))
    options = parser.parse_args()
    if sys.platform != "win32":
        parser.error("Run this test in an interactive Windows session.")
    build = options.build_dir.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="WinUI test ", dir=build) as name:
        with ExitStack() as stack:
            stt = Desktop("STT", build, Path(name), stack)
            tts = Desktop("TTS", build, Path(name), stack)
            for tray, other in ((stt, tts), (tts, stt)):
                exercise(tray, other)
                until(lambda: tray.command("--status") == 0, "ready after token recovery")
                tray.exercise_mcp()
            tts.exercise_characters()
            tts.exercise_piper()

            with watch_processes(stt.generation()) as exited:
                stt.owner.kill()
                stt.owner.wait(timeout=TIMEOUT)
                until(exited, "STT child cleanup after forced tray termination")
            expect(tts.command("--status"), 0, "TTS independent of STT")
            expect(tts.command("--exit"), 0, "exit attached tray")
            expect(tts.desktop.wait(timeout=TIMEOUT), 0, "attached tray exit")
            expect(tts.command("--status"), 0, "background worker survives tray exit")
            with watch_processes(tts.generation()) as exited:
                expect(tts.command("--exit"), 0, "exit background host")
                expect(tts.owner.wait(timeout=TIMEOUT), 0, "background host exit")
                until(exited, "TTS child cleanup after host exit")
        for tray in (stt, tts):
            tray.check_private((tray.directory / "output.txt").read_bytes())
    print("WinUI STT and TTS smoke test passed.")


if __name__ == "__main__":
    main()
