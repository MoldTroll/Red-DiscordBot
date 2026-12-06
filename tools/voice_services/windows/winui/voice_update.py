"""트레이가 확인한 Windows 배포본을 설치하고 서비스 준비에 실패하면 복구한다."""

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path


MAX_ZIP = 400 * 1024**2
MAX_EXPANDED = 1024**3
RELEASE = "desktop/voice-release.json"
# b5454 어댑터의 Vulkan 장치 번호 2와 엔진별 모델 경로를 지원하는 x64 STT 배포본의 표식이다.
STT_VULKAN_ABI = 1
NATIVE = {
    "whisper-LICENSE.txt",
    "silero-LICENSE.txt",
    "silero-vad.psd1",
    "ggml-silero-v6.2.0.bin",
    "RedVoiceWhisper-x64.dll",
    "RedVoiceWhisper-arm64.dll",
}
WHISPER = {"whisper_cpp_backend.py", "requirements-stt-whispercpp.txt"}
PIPER = {"piper_plus.py", "requirements-tts-piper.txt"}


class Refused(ValueError):
    pass


def _plain(path, directory=False):
    info = path.lstat()
    expected = stat.S_IFDIR if directory else stat.S_IFREG
    if stat.S_IFMT(info.st_mode) != expected or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise Refused("INSTALL")
    return info


def _text(path):
    if _plain(path).st_size > 65536:
        raise Refused("INSTALL")
    return path.read_text(encoding="utf-8-sig").strip()


def _version(directory, args):
    def unique(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise Refused("ARCHIVE")
        return fields

    manifest = json.loads(_text(directory / RELEASE), object_pairs_hook=unique)
    version = manifest.get("version") if isinstance(manifest, dict) else None
    if (
        not isinstance(version, str)
        or manifest != {"role": args.role, "arch": args.arch, "version": version}
        or not re.fullmatch(r"(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}", version)
        or (directory != args.root and version != args.version)
    ):
        raise Refused("ARCHIVE")
    parts = tuple(map(int, version.split(".")))
    if max(parts) > 65534:
        raise Refused("ARCHIVE")
    return parts


def _workers(root, role):
    profile = _text(root / "voice-profile.txt").lower()
    if role == "STT":
        core = {"service_stt.py", "stt_diagnostics.py"}
        base = {"requirements-stt.txt"}
        if profile in ("cpu", "cuda"):
            # 활성 장치가 CPU여도 확장 설치본에서는 두 엔진의 워커를 함께 갱신한다.
            if os.path.lexists(root / "RedVoiceWhisper.dll"):
                return core | base | WHISPER, NATIVE, True
            return core | base, WHISPER | NATIVE, False
        if profile in ("whispercppcpu", "sparkcuda", "whispercppvulkan"):
            return core | WHISPER, base | NATIVE, profile == "whispercppvulkan"
    elif role == "TTS" and profile in ("local", "piper", "clova"):
        core = {"service_tts.py", "requirements-tts.txt"}
        local = {"requirements-tts-local.txt", "voice_character.py"}
        if profile == "local":
            core |= local
        if profile in ("local", "piper"):
            core |= PIPER
        return core, (PIPER | local) - core, False
    raise Refused("INSTALL")


def _runtime(role):
    app = "RedVoice" + role
    return {
        app + ".exe",
        app + ".dll",
        app + ".pri",
        app + ".deps.json",
        app + ".runtimeconfig.json",
        role + ".ico",
        "App.xbf",
        "coreclr.dll",
        "hostfxr.dll",
        "Microsoft.WinUI.dll",
        "Microsoft.ui.xaml.dll",
        "voice-release.json",
        "voice_update.py",
    }


def _desktop_file(name, role):
    return name in _runtime(role) | {"createdump.exe", "RestartAgent.exe"} or (
        Path(name).suffix.lower() in {".dll", ".pri", ".html", ".mui", ".png", ".winmd", ".xbf"}
    )


def _members(archive, role, allowed):
    items = archive.infolist()
    if len(items) > 4096 or sum(item.file_size for item in items) > MAX_EXPANDED:
        raise Refused("ARCHIVE")
    seen = set()
    paths = {}
    for item in items:
        name = item.orig_filename.replace("\\", "/")
        directory = item.is_dir()
        kind = stat.S_IFMT(item.external_attr >> 16)
        if (
            name != item.filename
            or len(name) > 240
            or kind not in (0, stat.S_IFDIR if directory else stat.S_IFREG)
            or item.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or item.compress_type not in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED)
            or item.flag_bits & 1
            or name.lower() in seen
        ):
            raise Refused("ARCHIVE")
        seen.add(name.lower())
        parts = name.removesuffix("/").split("/")
        for i, part in enumerate(parts):
            if (
                not re.fullmatch(r"[a-zA-Z0-9_+-][a-zA-Z0-9_.+-]*", part)
                or part.endswith(".")
                or re.fullmatch(r"CON|PRN|AUX|NUL|(?:COM|LPT)[0-9]", part.split(".")[0].upper())
            ):
                raise Refused("ARCHIVE")
            prefix = "/".join(parts[: i + 1])
            identity = (prefix, directory or i < len(parts) - 1)
            if paths.setdefault(prefix.lower(), identity) != identity:
                raise Refused("ARCHIVE")
        if parts[0] == "desktop":
            if not directory and not _desktop_file("/".join(parts[1:]), role):
                raise Refused("ARCHIVE")
        elif name not in allowed:
            raise Refused("ARCHIVE")
    return items


def _unpack(args, stage, workers, docs, skip):
    required = workers | {"desktop/" + name for name in _runtime(args.role)}
    # ZIP의 쓰기 공유 여부와 무관하게 해시를 확인한 동일한 사본으로 압축을 푼다.
    with args.zip.open("rb") as source, tempfile.TemporaryFile(dir=stage) as snapshot:
        if os.fstat(source.fileno()).st_size > MAX_ZIP:
            raise Refused("ARCHIVE")
        digest = hashlib.sha256()
        while block := source.read(1024**2):
            if snapshot.tell() + len(block) > MAX_ZIP:
                raise Refused("ARCHIVE")
            snapshot.write(block)
            digest.update(block)
        if digest.hexdigest() != args.sha256.lower():
            raise Refused("ARCHIVE")
        snapshot.seek(0)
        with zipfile.ZipFile(snapshot) as archive:
            items = _members(archive, args.role, workers | docs | skip)
            if not required <= {item.filename for item in items if item.file_size}:
                raise Refused("ARCHIVE")
            for item in items:
                if item.is_dir() or item.filename in skip:
                    continue
                path = stage / item.filename
                path.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(item) as data, path.open("xb") as output:
                    shutil.copyfileobj(data, output)
                    if output.tell() != item.file_size:
                        raise Refused("ARCHIVE")


def _requirements(path):
    return [
        s for line in _text(path).splitlines() if (s := line.strip()) and not s.startswith("#")
    ]


def _protect_data(root, files):
    config = root / "voice-settings.json"
    saved = json.loads(_text(config)) if os.path.lexists(config) else {}
    replaced = {root / name for name in files} | {root / ".voice-update-result"}
    for key in (
        "VOICE_SERVICE_TOKEN_FILE",
        "CLOVA_CLIENT_ID_FILE",
        "CLOVA_CLIENT_SECRET_FILE",
        "STT_MODEL",
        "STT_ALTERNATE_MODEL",
        "STT_WHISPER_CPP_DIR",
        "HF_HOME",
    ):
        for value in (saved.get(key), os.environ.get(key)):
            if not value:
                continue
            path = root / value
            if str(path).startswith(("\\\\", "//")):
                raise Refused("INSTALL")
            # 직접 지정한 경로와 연결을 따라간 실제 위치를 모두 확인한다.
            for location in (path, path.resolve()):
                if location in replaced or location.is_relative_to(root / "desktop"):
                    raise Refused("INSTALL")


def _stage(args, stage):
    root = args.root
    desktop = root / "desktop"
    _plain(desktop, True)
    current = _version(root, args)
    workers, skip, vulkan = _workers(root, args.role)
    docs = {"LICENSE", "WINDOWS.md", "README-" + args.role.lower() + ".md"}
    _unpack(args, stage, workers, docs, skip | {"Install-VoiceTray.ps1"})
    if _version(stage, args) <= current:
        raise Refused("ARCHIVE")
    if vulkan:
        # 0.1.0도 읽을 수 있도록 매니페스트와 ZIP 구조를 유지한다. 새 스크립트는 실행하지 않는다.
        marker = f"STT_VULKAN_ABI = {STT_VULKAN_ABI}".encode("ascii")
        with (stage / "desktop/voice_update.py").open("rb") as script:
            if args.arch != "x64" or marker not in script.read(4096).splitlines():
                raise Refused("VULKAN")
        _plain(root / "RedVoiceWhisper.dll")
        _plain(root / "ggml-silero-v6.2.0.bin")
    files = sorted(workers | {name for name in docs if (stage / name).is_file()})
    _protect_data(root, files)
    # 폴더를 통째로 바꿔도 사용자가 추가한 파일이 사라지지 않는지 확인한다.
    for path in desktop.rglob("*"):
        directory = path.is_dir()
        _plain(path, directory)
        if not directory and not (stage / path.relative_to(root)).is_file():
            raise Refused("INSTALL")
    for name in files:
        target = root / name
        # 캐릭터 기능 이전의 Local 설치본에는 이 모듈이 없다.
        if (name in workers and name != "voice_character.py") or os.path.lexists(target):
            _plain(target)
        # 설치된 프로필의 의존성이 달라지면 pip 실행 없이 수동 설치에 맡긴다.
        if name.startswith("requirements-") and _requirements(target) != _requirements(
            stage / name
        ):
            raise Refused("DEPENDENCIES")
    return ["desktop", *files]


def _move(source, destination):
    # 트레이 종료 직후에도 MCP나 백신이 파일을 잠시 열어 둘 수 있다.
    deadline = time.monotonic() + 8
    while True:
        try:
            source.rename(destination)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.25)


class Tray:
    def __init__(self, root, role):
        self.exe = root / "desktop" / f"RedVoice{role}.exe"
        self.scheduled = (root / "scheduled.mode").is_file()
        self.ui = None
        self.options = dict(
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

    def command(self, flag, check=True):
        return subprocess.run([self.exe, flag], timeout=45, check=check, **self.options).returncode

    def start(self):
        self.ui = subprocess.Popen([self.exe, "--tray"], **self.options)
        if self.scheduled:
            # 작업 스케줄러가 이전 작업의 종료를 반영할 시간을 준다.
            for _ in range(3):
                if self.command("--start", check=False) == 0:
                    break
                time.sleep(1)
            else:
                raise RuntimeError("예약 작업을 다시 시작할 수 없습니다.")
        deadline = time.monotonic() + 180
        while self.ui.poll() is None and time.monotonic() < deadline:
            status = self.command("--update-ready", check=False)
            if status == 0 and self.ui.poll() is None:
                return
            if status == 4:
                break
            time.sleep(1)
        raise RuntimeError("트레이와 워커의 시작을 확인하지 못했습니다.")

    def stop(self):
        if self.ui is not None and self.ui.poll() is None:
            try:
                self.command("--exit")
                self.ui.wait(timeout=30)
            except (OSError, subprocess.SubprocessError):
                # 새 EXE가 실행되지 않거나 응답하지 않아도 직접 띄운 트레이만 종료한다.
                if self.ui.poll() is None:
                    self.ui.kill()
                    self.ui.wait(timeout=10)
        self.ui = None
        self.command("--update-stop")


def _apply(root, stage, backup, files, tray):
    moves = []
    try:
        tray.stop()
        for name in files:
            target = root / name
            if os.path.lexists(target):
                _plain(target, name == "desktop")
                _move(target, backup / name)
                moves.append((backup / name, target))
            _move(stage / name, target)
            moves.append((target, stage / name))
        # 예약 작업의 환경 변수는 해당 워커가 실행된 뒤에만 검증할 수 있다.
        if not tray.scheduled:
            tray.command("--check")
        tray.start()
        return "ok"
    except Exception:
        # 새 EXE로 종료를 확인할 수 없으면 같은 설치 경로에서 이전 EXE로 재시도한다.
        if tray.ui is not None:
            try:
                tray.stop()
            except Exception:
                if tray.ui is not None and tray.ui.poll() is None:
                    raise
                for source, destination in reversed(moves):
                    if source.name == "desktop":
                        _move(source, destination)
                moves = [(s, d) for s, d in moves if s.name != "desktop"]
                tray.command("--update-stop")
        # 워커 종료가 확인되면 나머지 이동을 되돌린다. 복구 실패 시 남은 백업을 보존한다.
        for source, destination in reversed(moves):
            _move(source, destination)
        tray.start()
        return "rollback"


def _lock(path):
    flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_TEMPORARY
    try:
        return os.fdopen(os.open(path, flags), "rb")
    except FileExistsError:
        raise Refused("BUSY") from None


def _update(args):
    import _winapi

    root = args.root
    if root.resolve() != root:
        raise Refused("INSTALL")
    os.chdir(root)
    # 경로 검증부터 복구까지 설치 관리자와 Settings.Apply의 잠금을 유지한다.
    with _lock(root / ".install-redvoice.lock"), _lock(root / "voice-settings.json.lock"):
        work = Path(tempfile.mkdtemp(dir=root, prefix=".voice-update-"))
        stage, backup = work / "stage", work / "backup"
        result = None
        try:
            stage.mkdir()
            backup.mkdir()
            files = _stage(args, stage)
            tray = Tray(root, args.role)
            # 종료 전에 핸들을 확보해 같은 PID로 나중에 시작한 프로세스를 기다리지 않는다.
            handle = _winapi.OpenProcess(0x00100000, False, args.pid)
            try:
                args.ready = True
                print("READY", flush=True)
                if sys.stdin.readline(16).strip() != "APPLY":
                    return 1
                result = "failed"
                if _winapi.WaitForSingleObject(handle, 45000) == _winapi.WAIT_OBJECT_0:
                    result = _apply(root, stage, backup, files, tray)
            finally:
                _winapi.CloseHandle(handle)
        finally:
            if result:
                pending = work / "result"
                pending.write_text(result, encoding="ascii")
                pending.replace(root / ".voice-update-result")
            if result != "failed" or not any(backup.iterdir()):
                shutil.rmtree(work, ignore_errors=True)
        return 0 if result == "ok" else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zip", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--role", choices=["STT", "TTS"], required=True)
    parser.add_argument("--arch", choices=["x64", "arm64"], required=True)
    parser.add_argument("--pid", type=int, required=True)
    args = parser.parse_args()
    args.root = Path(__file__).absolute().parent.parent
    args.zip = args.zip.absolute()
    args.ready = False
    try:
        return _update(args)
    except Refused as exc:
        reason = str(exc)
    except (zipfile.BadZipFile, ValueError, KeyError):
        reason = "ARCHIVE"
    except Exception:
        reason = "INSTALL"
    if not args.ready:
        print("FAILED:" + reason, flush=True)
    return 1


if __name__ == "__main__":
    sys.exit(main())
