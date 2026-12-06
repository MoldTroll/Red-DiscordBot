"""WinUI 배포 ZIP 두 버전으로 TTS 업데이트와 STT 상태 검사 실패 시 복구를 시험한다."""

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
from threading import Timer
import zipfile

from smoke_tray import TIMEOUT, expect, stop_if_running, until, watch_processes


MANIFEST = "desktop/voice-release.json"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def prepare(old, new, root, archive, role):
    worker = f"service_{role.lower()}.py"
    mock = Path(__file__).with_name("mock_worker.py").read_bytes()
    with zipfile.ZipFile(old) as bundle:
        bundle.extractall(root)
    (root / worker).write_bytes(mock)
    # 새 STT 워커는 인증이 성공해도 오류를 반환한다. 복구 후에는 같은 설정으로 성공해야 한다.
    updated = mock + b"\n"
    if role == "STT":
        updated = updated.replace(
            b"status = 200", b'Path("rejected").touch()\n            status = 503'
        )
    with zipfile.ZipFile(new) as bundle, zipfile.ZipFile(archive, "x") as out:
        version = json.loads(bundle.read(MANIFEST))["version"]
        for member in bundle.infolist():
            data = updated if member.filename == worker else bundle.read(member)
            out.writestr(member, data, compresslevel=1)

    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", root / ".venv"],
        check=True,
        timeout=TIMEOUT,
    )
    (root / ".voice-updates-disabled").touch()
    (root / f".install-redvoice-{role.lower()}").touch()
    (root / "token").write_text(secrets.token_hex(24), encoding="ascii")
    with socket.socket() as port:
        port.bind(("127.0.0.1", 0))
        settings = {"VOICE_PORT": str(port.getsockname()[1]), "VOICE_SERVICE_TOKEN_FILE": "token"}
    profile = "Local" if role == "TTS" else "CPU"
    if role == "STT":
        (root / "model").mkdir()
        for file in ("model.bin", "config.json", "tokenizer.json"):
            (root / "model" / file).touch()
        settings["STT_MODEL"] = "model"
    (root / "voice-profile.txt").write_text(profile, encoding="ascii")
    (root / "voice-settings.json").write_text(json.dumps(settings), encoding="utf-8")
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("VOICE_", "STT_", "TTS_", "CLOVA_", "HF_", "SMOKE_"))
    }
    env.update(
        MOCK_CONTENT="test", SMOKE_SETTING="VOICE_PORT", SMOKE_EXPECTED=settings["VOICE_PORT"]
    )
    return env, version, updated


def line(process):
    timeout = Timer(60, process.kill)
    timeout.start()
    try:
        return process.stdout.readline().strip()
    finally:
        timeout.cancel()


def exercise(args, role):
    filename = f"RedVoice{role}-win-{args.arch}.zip"
    with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
        root = Path(temp).resolve() / f"test {role}"
        archive = root.parent / filename
        env, target, updated = prepare(
            args.old / filename, args.new / filename, root, archive, role
        )
        options = dict(cwd=root, env=env, creationflags=subprocess.CREATE_NO_WINDOW)
        exe = root / "desktop" / f"RedVoice{role}.exe"
        worker = root / f"service_{role.lower()}.py"
        old = json.loads((root / MANIFEST).read_bytes())["version"]
        original = worker.read_bytes()
        assembly = f"desktop/RedVoice{role}.dll"
        with zipfile.ZipFile((args.new if role == "TTS" else args.old) / filename) as bundle:
            expected_assembly = hashlib.sha256(bundle.read(assembly)).hexdigest()
        names = [
            "voice-settings.json",
            "voice-profile.txt",
            "token",
            ".venv/pyvenv.cfg",
            ".voice-updates-disabled",
        ]
        before = {name: digest(root / name) for name in names}

        def launch(*command):
            process = stack.enter_context(
                subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, **options)
            )
            stack.callback(stop_if_running, process)
            return process

        def exit_tray(check=True):
            subprocess.run(
                [exe, "--exit"], **options, check=check, capture_output=True, timeout=TIMEOUT
            )

        def healthy():
            record = max(root.glob("pids-*.json"), default=None)
            if record:
                pids = json.loads(record.read_bytes())
                if (root / f"healthy-{pids[0]}").exists():
                    return pids

        tray = launch(exe, "--tray")
        previous = until(healthy, "initial worker health")
        stopped = stack.enter_context(watch_processes(previous))
        if role == "TTS":
            # 입력 파이프를 닫지 않아도 업데이트 신호만으로 MCP가 종료되어야 한다.
            mcp = launch(exe, "--mcp")
            params = {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "update-test", "version": "1"},
            }
            request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params}
            mcp.stdin.write(json.dumps(request).encode() + b"\n")
            mcp.stdin.flush()
            expect(json.loads(line(mcp))["result"]["serverInfo"]["version"], old, "MCP version")
            mcp.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            mcp.stdin.flush()

        helper = launch(
            root / ".venv/Scripts/python.exe",
            "-I",
            "-B",
            root / "desktop/voice_update.py",
            "--zip",
            archive,
            "--sha256",
            digest(archive),
            "--version",
            target,
            "--role",
            role,
            "--arch",
            args.arch,
            "--pid",
            str(tray.pid),
        )
        expect(line(helper), b"READY", "updater staging")
        archive.unlink()
        if role == "TTS":
            expect(mcp.poll(), None, "MCP still connected")
        helper.stdin.write(b"APPLY\n")
        helper.stdin.flush()
        exit_tray()
        expect(tray.wait(TIMEOUT), 0, "old tray exit")
        until(stopped, "old worker and child exit")
        try:
            result = helper.wait(90)
            if role == "TTS":
                expect(mcp.wait(TIMEOUT), 0, "idle MCP exit")
            expect(result, 0 if role == "TTS" else 1, "updater exit")
            current = until(healthy, "new worker health")
            expect(current != previous, True, "worker restarted")
            expect((root / "rejected").exists(), role == "STT", "failed health probe")
            version = json.loads((root / MANIFEST).read_bytes())["version"]
            expect(version, target if role == "TTS" else old, "installed version")
            expect(digest(root / assembly), expected_assembly, "installed assembly")
            expect(worker.read_bytes() == (updated if role == "TTS" else original), True, "worker")
            expect(before == {name: digest(root / name) for name in names}, True, "user files")
            expect((root / ".install-redvoice.lock").exists(), False, "installer lock released")
        finally:
            # 도우미가 새로 띄운 트레이도 임시 설치 경로에만 종료 요청을 보낸다.
            exit_tray(check=False)

            def released():
                try:
                    with exe.open("r+b"):
                        return True
                except PermissionError:
                    return False

            until(released, "updated tray exit")
        print(f"{role} {old} -> {target}, installed {version}: OK", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("old", type=Path, help="이전 버전의 배포 ZIP 폴더")
    parser.add_argument("new", type=Path, help="새 버전의 배포 ZIP 폴더")
    parser.add_argument("--arch", choices=("x64", "arm64"), default="x64")
    args = parser.parse_args()
    for role in ("STT", "TTS"):
        exercise(args, role)


if __name__ == "__main__":
    main()
