"""설치된 두 Windows 트레이 EXE를 로컬 대역 워커로 검증한다."""

import argparse
from contextlib import ExitStack, contextmanager
import http.client
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import sysconfig
import tempfile
import time
import zipfile


TIMEOUT = 20


def until(check, description):
    deadline = time.monotonic() + TIMEOUT
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.15)
    raise RuntimeError(f"Timed out waiting for {description}")


@contextmanager
def watch_processes(pids):
    # 종료된 PID가 재사용되어도 원래 프로세스의 종료 여부를 식별한다.
    import _winapi

    with ExitStack() as stack:
        handles = []
        for pid in pids:
            handle = _winapi.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
            stack.callback(_winapi.CloseHandle, handle)
            handles.append(handle)
        yield lambda: all(_winapi.WaitForSingleObject(h, 0) == 0 for h in handles)


def stop_if_running(process):
    if process.poll() is None:
        process.kill()
    process.wait(timeout=TIMEOUT)


class Tray:
    def __init__(self, role, build, temporary, stack, profile=None):
        package = build / f"RedVoice{role}"
        profile = profile or ("CUDA" if role == "STT" else "Local")
        self.directory = temporary / f"{role} {profile} install"
        self.exe = self.directory / f"RedVoice{role}.exe"
        source = temporary / f"{role} {profile} fixture"
        source.mkdir()
        kind = role.lower()
        shutil.copyfile(Path(__file__).with_name("mock_worker.py"), source / f"service_{kind}.py")
        (source / f"requirements-{kind}.txt").touch()
        if role == "TTS":
            (source / "requirements-tts-local.txt").touch()
        native = profile in ("WhisperCppCPU", "WhisperCppVulkan", "SparkCUDA")
        if native:
            (source / "requirements-stt-whispercpp.txt").touch()
            (source / "whisper_cpp_backend.py").touch()
            # 고정 wheelhouse에 없는 의존성을 써 두면 기존 manifest를 잘못 선택한 설치는 실패한다.
            (source / "requirements-stt.txt").write_text("red-voice-unused-test-package==1")
        powershell = shutil.which("powershell") or shutil.which("pwsh")
        setting = "STT_DEVICE" if role == "STT" else "TTS_BACKEND"
        expected = {
            "CPU": "cpu",
            "CUDA": "cuda",
            "Local": "qwen",
            "WhisperCppCPU": "cpu",
            "WhisperCppVulkan": "vulkan",
            "SparkCUDA": "cuda",
        }[profile]
        install_env = os.environ.copy()
        python_option = ["-Python", sys.executable]
        if profile == "CUDA":
            # 기본 설치에서 PATH의 첫 번째 Python을 사용하고 뒤의 동명 후보는 건너뛴다.
            other_python = temporary / "other Python"
            other_python.mkdir()
            (other_python / "python.exe").touch()
            install_env["PATH"] = os.pathsep.join(
                [str(Path(sys.executable).parent), str(other_python), install_env.get("PATH", "")]
            )
            python_option = []
        subprocess.run(
            [
                powershell,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(package / "Install-VoiceTray.ps1"),
                "-Profile",
                profile,
                "-Destination",
                str(self.directory),
                "-WorkerSource",
                str(source),
                "-Wheelhouse",
                str(temporary / "wheelhouse"),
                *python_option,
            ],
            cwd=temporary,
            env=install_env,
            check=True,
            timeout=120,
        )
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            self.port = reservation.getsockname()[1]
        self.env = os.environ.copy()
        for key in (
            setting,
            "STT_BACKEND",
            "CLOVA_CLIENT_ID",
            "CLOVA_CLIENT_SECRET",
            "CLOVA_CLIENT_ID_FILE",
            "CLOVA_CLIENT_SECRET_FILE",
        ):
            self.env.pop(key, None)
        self.env.update(
            VOICE_HOST="127.0.0.1",
            VOICE_PORT=str(self.port),
            VOICE_SERVICE_TOKEN=secrets.token_hex(24),
            MOCK_CONTENT=secrets.token_hex(24),
            SMOKE_SETTING=setting,
            SMOKE_EXPECTED=expected,
        )
        if role == "STT":
            self.env["SMOKE_STT_BACKEND"] = "whisper.cpp" if native else "faster-whisper"
        if profile in ("CPU", "CUDA"):
            # 네이티브 CLI에서 사용한 백엔드가 남아도 기존 설치의 엔진으로 기동한다.
            self.env["STT_BACKEND"] = "whisper.cpp"
        if profile == "CPU":
            # 기존 프로필에서는 셸에서 장치를 바꿀 수 있다.
            self.env.update(STT_DEVICE="cuda", SMOKE_EXPECTED="cuda")
        if native:
            self.env["STT_WHISPER_CPP_BRIDGE"] = "ignored-by-installed-profile.dll"
            self.env["SMOKE_BRIDGE"] = str(
                self.directory
                / (
                    "RedVoiceWhisper-arm64.dll"
                    if profile == "SparkCUDA"
                    else "RedVoiceWhisper.dll"
                )
            )
        secret_file = temporary / f"{role}.token"
        secret_file.write_text(self.env["VOICE_SERVICE_TOKEN"], encoding="ascii")
        self.env["VOICE_SERVICE_TOKEN_FILE"] = str(secret_file)
        self.token = self.env.pop("VOICE_SERVICE_TOKEN")
        self.output = stack.enter_context((self.directory / "captured-output.txt").open("wb"))
        self.owner = subprocess.Popen(
            [str(self.exe)],
            cwd=self.directory,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=self.output,
            stderr=self.output,
        )
        stack.callback(stop_if_running, self.owner)
        self.generation()

    def command(self, *args):
        # 기존 사용자 트레이에 명령을 보내지 않도록 직접 실행한 프로세스를 확인한다.
        if self.owner.poll() is not None:
            raise RuntimeError(f"{self.exe.name} exited ({self.owner.returncode})")
        return subprocess.run(
            [str(self.exe), *args],
            cwd=self.directory,
            env=self.env,
            stdout=self.output,
            stderr=self.output,
            timeout=10,
        ).returncode

    def latest_pid_record(self):
        return max(self.directory.glob("pids-*.json"), default=None)

    def generation(self, old=None):
        def ready():
            if self.owner.poll() is not None:
                raise RuntimeError(
                    f"{self.exe.name} exited ({self.owner.returncode}); check for an existing tray"
                )
            record = self.latest_pid_record()
            if record is None:
                return None
            pids = json.loads(record.read_text(encoding="ascii"))
            return (
                pids if pids != old and (self.directory / f"healthy-{pids[0]}").exists() else None
            )

        try:
            return until(ready, f"{self.exe.name} to launch and authenticate to a new worker")
        except RuntimeError:
            if self.owner.poll() is None:
                status = subprocess.run(
                    [str(self.exe), "--status"], capture_output=True, timeout=10
                )
                print(f"{self.exe.name} status: {status.stdout.decode(errors='replace').strip()}")
            raise

    def health(self, token):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
        try:
            connection.request("GET", "/health", headers={"Authorization": f"Bearer {token}"})
            return connection.getresponse().status
        finally:
            connection.close()


def expect(value, wanted, operation):
    if value != wanted:
        raise RuntimeError(f"{operation}: expected {wanted!r}, got {value!r}")


def exercise(tray, other):
    label = tray.exe.name
    until(lambda: tray.command("--status") == 0, f"{label} healthy status")
    expect(tray.command(), 2, f"{label} duplicate")
    expect(tray.health("wrong-token"), 401, "invalid credentials")
    expect(tray.health(tray.token), 200, "authenticated request")
    flag = tray.directory / "reject-health"
    flag.touch()
    until(lambda: tray.command("--status") == 1, f"{label} to notice failed health checks")
    flag.unlink()
    until(lambda: tray.command("--status") == 0, f"{label} to recover")

    pids = tray.generation()
    with watch_processes(pids) as exited:
        expect(tray.command("--stop"), 0, f"{label} stop")
        until(exited, f"{label} worker and child to stop")
    expect(tray.command("--status"), 1, f"{label} stopped status")
    expect(other.command("--status"), 0, f"{other.exe.name} independent status")
    expect(tray.command("--start"), 0, f"{label} start")
    pids = tray.generation(pids)
    with watch_processes(pids) as exited:
        # 기존 PID 기록을 열어 둔 상태에서도 새 워커는 PID와 인증 성공 상태를 게시해야 한다.
        with tray.latest_pid_record().open("rb"):
            expect(tray.command("--restart"), 0, f"{label} restart")
            pids = tray.generation(pids)
        until(exited, f"{label} previous worker and child to stop")

    expect(tray.command("--stop"), 0, f"{label} stop before immediate start")
    expect(tray.command("--start"), 0, f"{label} immediate start")
    pids = tray.generation(pids)

    # 비밀 파일 누락은 CLI에 즉시 실패로 전달되고 파일 복구 뒤에는 다시 시작할 수 있다.
    secret_file = Path(tray.env["VOICE_SERVICE_TOKEN_FILE"])
    secret_file.unlink()
    expect(tray.command("--restart"), 1, f"{label} restart with missing token")
    expect(tray.command("--start"), 1, f"{label} start with missing token")
    expect(tray.command("--status"), 1, f"{label} unavailable status")
    # 워커가 허용하는 최대 길이의 토큰 파일과 초과 파일을 구별한다.
    limit = 8183 if label == "RedVoiceSTT.exe" else 4096
    secret_file.write_bytes(b"x" * (limit + 1))
    expect(tray.command("--start"), 1, f"{label} oversized token")
    secret_file.write_bytes(b"x" * limit + b"\r\n")
    expect(tray.command("--start"), 0, f"{label} maximum token")
    pids = tray.generation(pids)
    secret_file.write_text(tray.token, encoding="ascii")
    expect(tray.command("--restart"), 0, f"{label} restart after token recovery")
    tray.generation(pids)


def check_rejected_setup(tray, env, detail):
    owner = subprocess.Popen([str(tray.exe)], cwd=tray.directory, env=env)
    try:

        def rejected():
            if owner.poll() is not None:
                raise RuntimeError(f"{tray.exe.name} could not acquire its own instance")
            reply = subprocess.run([str(tray.exe), "--status"], capture_output=True, timeout=10)
            return reply.returncode == 1 and detail in reply.stdout

        until(rejected, f"{tray.exe.name} to reject invalid configuration")
        expect(
            subprocess.run([str(tray.exe), "--start"], timeout=10).returncode, 1, "invalid setup"
        )
        expect(subprocess.run([str(tray.exe), "--exit"], timeout=10).returncode, 0, "exit")
        expect(owner.wait(timeout=TIMEOUT), 0, "invalid-configuration tray exit")
    finally:
        stop_if_running(owner)


def check_rejected_credentials(tray):
    # 원문만 전달한 경우와 원문·파일을 함께 전달한 경우 모두 워커를 시작하면 안 된다.
    for keep_file in (False, True):
        env = dict(tray.env, VOICE_SERVICE_TOKEN=tray.token)
        if not keep_file:
            del env["VOICE_SERVICE_TOKEN_FILE"]
        check_rejected_setup(tray, env, b"Clear VOICE_SERVICE_TOKEN")


def check_rejected_install(package, profile, destination, detail):
    result = subprocess.run(
        [
            shutil.which("powershell") or shutil.which("pwsh"),
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(package / "Install-VoiceTray.ps1"),
            "-Profile",
            profile,
            "-Destination",
            str(destination),
            "-Python",
            sys.executable,
        ],
        capture_output=True,
        timeout=120,
    )
    if result.returncode == 0 or detail not in result.stderr:
        raise RuntimeError(f"{profile} installer did not report expected error {detail!r}")


def check_whisper_profiles(packages, temporary):
    stt = packages / "RedVoiceSTT"
    tts = packages / "RedVoiceTTS"
    for architecture, machine in (("x64", 0x8664), ("arm64", 0xAA64)):
        name = f"RedVoiceWhisper-{architecture}.dll"
        image = (stt / name).read_bytes()
        offset = struct.unpack_from("<I", image, 0x3C)[0]
        expect(struct.unpack_from("<4sH", image, offset), (b"PE\0\0", machine), name)
        expect((tts / name).exists(), False, "TTS package role isolation")
    for name in (
        "whisper_cpp_backend.py",
        "requirements-stt-whispercpp.txt",
        "whisper-LICENSE.txt",
        "silero-LICENSE.txt",
        "silero-vad.psd1",
        "ggml-silero-v6.2.0.bin",
    ):
        expect((stt / name).is_file(), True, "STT package " + name)
        expect((tts / name).exists(), False, "TTS package " + name)
    arm = sysconfig.get_platform() == "win-arm64"
    for profile in ("WhisperCppCPU", "SparkCUDA" if arm else "WhisperCppVulkan"):
        with ExitStack() as stack:
            tray = Tray("STT", packages, temporary, stack, profile)
            until(lambda: tray.command("--status") == 0, f"{profile} healthy status")
            for name in ("ggml-silero-v6.2.0.bin", "silero-LICENSE.txt", "silero-vad.psd1"):
                if (tray.directory / name).read_bytes() != (stt / name).read_bytes():
                    raise RuntimeError(f"{profile} installed different {name} bytes")
            expect(tray.command("--exit"), 0, f"{profile} exit")
            tray.owner.wait(timeout=TIMEOUT)
        wrong_device = "cuda" if profile == "WhisperCppCPU" else "cpu"
        check_rejected_setup(
            tray, dict(tray.env, STT_DEVICE=wrong_device), b"STT_DEVICE conflicts"
        )
        check_rejected_setup(
            tray, dict(tray.env, STT_BACKEND="faster-whisper"), b"STT_BACKEND conflicts"
        )
        check_output(tray)
    if arm:
        check_rejected_install(
            stt, "WhisperCppVulkan", temporary / "Vulkan rejected", b"requires Windows x64 Python"
        )
    else:
        check_rejected_install(
            stt, "SparkCUDA", temporary / "Spark rejected", b"requires native Windows ARM64 Python"
        )
    (stt / "ggml-silero-v6.2.0.bin").write_bytes(b"damaged model")
    rejected_dest = temporary / "invalid VAD"
    check_rejected_install(stt, "WhisperCppCPU", rejected_dest, b"failed SHA-256 verification")
    check_rejected_install(stt, "WhisperCppVulkan", rejected_dest, b"failed SHA-256 verification")
    expect(rejected_dest.exists(), False, "damaged Silero VAD installer preflight")


def check_output(tray):
    # 상속한 표준 출력과 EXE 옆에 생성한 파일에서 민감한 값이 남았는지 확인한다.
    markers = [tray.env["MOCK_CONTENT"], tray.token]
    for directory, subdirs, files in os.walk(tray.directory):
        subdirs[:] = [d for d in subdirs if d != ".venv"]
        for name in files:
            content = (Path(directory) / name).read_bytes()
            if any(
                mark.encode(enc) in content for mark in markers for enc in ("ascii", "utf-16-le")
            ):
                raise RuntimeError(
                    f"{tray.exe.name} exposed a test credential or content in {name}"
                )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-dir", type=Path, required=True)
    parser.add_argument("--with-whisper-cpp", action="store_true")
    options = parser.parse_args()
    if sys.platform != "win32":
        parser.error("This test runs native Windows tray executables")
    build = options.build_dir.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="Red voice tray ", dir=build) as name:
        temporary = Path(name)
        (temporary / "wheelhouse").mkdir()
        packages = temporary / "packages"
        for role in ("STT", "TTS"):
            with zipfile.ZipFile(build / f"RedVoice{role}.zip") as archive:
                archive.extractall(packages / f"RedVoice{role}")
        with ExitStack() as stack:
            stt = Tray("STT", packages, temporary, stack)
            tts = Tray("TTS", packages, temporary, stack)
            for tray, other in ((stt, tts), (tts, stt)):
                exercise(tray, other)
            with watch_processes(stt.generation()) as exited:
                stt.owner.kill()
                stt.owner.wait(timeout=TIMEOUT)
                until(exited, "STT worker and child to exit after forced tray termination")
            expect(tts.command("--status"), 0, "TTS independent status after STT quit")
            with watch_processes(tts.generation()) as exited:
                expect(tts.command("--exit"), 0, "TTS exit")
                tts.owner.wait(timeout=TIMEOUT)
                until(exited, "TTS worker and child to exit with tray")
        for tray in (stt, tts):
            check_rejected_credentials(tray)
            check_output(tray)
        with ExitStack() as stack:
            cpu = Tray("STT", packages, temporary, stack, "CPU")
            until(lambda: cpu.command("--status") == 0, "legacy CPU profile with CUDA override")
            expect(cpu.command("--exit"), 0, "legacy CPU profile exit")
            cpu.owner.wait(timeout=TIMEOUT)
        if options.with_whisper_cpp:
            check_whisper_profiles(packages, temporary)
    print("Windows STT and TTS tray smoke test passed.")


if __name__ == "__main__":
    main()
