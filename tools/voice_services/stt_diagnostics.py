"""Windows STT 워커의 일시적 전사 기록. 제어 파이프에는 상태만 반환한다."""

import json
import math
import os
import re
import threading
import time
import uuid
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

import pywintypes
import win32api
import win32con
import win32file
import win32pipe
import win32security
import winerror
from win32com.shell import shell, shellcon


WINDOW_SECONDS = 600


def _security():
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    finally:
        token.Close()
    account = win32security.ConvertSidToStringSid(sid)
    attributes = pywintypes.SECURITY_ATTRIBUTES()
    attributes.SECURITY_DESCRIPTOR = (
        win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
            f"O:{account}D:P(A;;FA;;;{account})", win32security.SDDL_REVISION_1
        )
    )
    return sid, attributes


def _check_private(handle, user):
    info = win32security.GetSecurityInfo(
        handle,
        win32security.SE_FILE_OBJECT,
        win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION,
    )
    acl = info.GetSecurityDescriptorDacl()
    if (
        info.GetSecurityDescriptorOwner() != user
        or not info.GetSecurityDescriptorControl()[0] & win32security.SE_DACL_PROTECTED
        or acl is None
        or acl.GetAceCount() != 1
        or acl.GetAce(0)[0][0] != win32security.ACCESS_ALLOWED_ACE_TYPE
        or acl.GetAce(0)[2] != user
    ):
        raise PermissionError


def _local_app_data():
    return Path(shell.SHGetFolderPath(0, shellcon.CSIDL_LOCAL_APPDATA, None, 0))


def _open_record(stack, filename):
    user, attributes = _security()
    root = _local_app_data() / "RedVoice"
    directory = root / "STT-Diagnostics"
    # 디렉터리를 바꿔치기할 수 없도록 핸들을 유지하고 정션이나 심볼릭 링크는 거부한다.
    for path in (root, directory):
        try:
            win32file.CreateDirectory(str(path), attributes)
        except pywintypes.error as exc:
            if exc.winerror != winerror.ERROR_ALREADY_EXISTS:
                raise
        handle = win32file.CreateFile(
            str(path),
            win32con.GENERIC_READ,
            win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE,
            None,
            win32con.OPEN_EXISTING,
            win32con.FILE_FLAG_BACKUP_SEMANTICS | win32file.FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        stack.callback(handle.Close)
        if win32file.GetFileInformationByHandle(handle)[0] & win32con.FILE_ATTRIBUTE_REPARSE_POINT:
            raise PermissionError
        if path == directory:
            _check_private(handle, user)
    handle = win32file.CreateFile(
        str(directory / filename),
        win32con.GENERIC_WRITE | win32con.READ_CONTROL,
        0,
        attributes,
        win32con.CREATE_NEW,
        win32con.FILE_ATTRIBUTE_NOT_CONTENT_INDEXED,
        None,
    )
    stack.callback(handle.Close)
    _check_private(handle, user)
    return handle


class Recording:
    def __init__(self):
        self.lock = threading.RLock()
        self.resources = ExitStack()
        self.handle = None
        self.filename = ""
        self.deadline = 0.0
        self.failed = False

    def _stop(self):
        self.handle = None
        self.deadline = 0.0
        self.resources.close()

    def _expire(self):
        with self.lock:
            if self.handle is not None and time.monotonic() >= self.deadline:
                self._stop()

    def command(self, action):
        with self.lock:
            self._expire()
            if action == b"debug-stop":
                self._stop()
            elif action == b"debug-start" and self.handle is None:
                self.failed = False
                self.filename = ""
                try:
                    now = datetime.now(timezone.utc)
                    name = f"{now:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex}.jsonl"
                    self.handle = _open_record(self.resources, name)
                    self.filename = name
                    self.deadline = time.monotonic() + WINDOW_SECONDS
                    timer = threading.Timer(WINDOW_SECONDS, self._expire)
                    timer.daemon = True
                    self.resources.callback(timer.cancel)
                    timer.start()
                except Exception:
                    self.failed = True
                    self._stop()
            elif action not in (b"debug-status", b"debug-start"):
                raise ValueError
            return {
                "seconds": max(0, math.ceil(self.deadline - time.monotonic())),
                "file": self.filename,
                "error": self.failed,
            }

    def ticket(self):
        with self.lock:
            self._expire()
            return self.filename if self.handle is not None else None

    def record(self, ticket, duration_ms, text):
        # 요청과 응답 모두 같은 기록 구간에 들어와야 한다.
        if ticket is None:
            return
        with self.lock:
            if ticket != self.ticket():
                return
            try:
                row = {
                    "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                    "duration_ms": duration_ms,
                    "text": text,
                }
                data = (json.dumps(row, ensure_ascii=False) + "\n").encode(
                    "utf-8", "backslashreplace"
                )
                if ticket != self.ticket():
                    return
                _, written = win32file.WriteFile(self.handle, data)
                if written != len(data):
                    raise OSError
            except Exception:
                self.failed = True
                self._stop()


def _serve(pipe, supervisor, recording):
    try:
        while True:
            try:
                win32pipe.ConnectNamedPipe(pipe, None)
                if win32pipe.GetNamedPipeClientProcessId(pipe) != supervisor:
                    continue
                _, command = win32file.ReadFile(pipe, 16)
                response = recording.command(command)
                win32file.WriteFile(pipe, json.dumps(response).encode("ascii"))
                win32file.FlushFileBuffers(pipe)
            except (pywintypes.error, ValueError):
                continue
            finally:
                win32pipe.DisconnectNamedPipe(pipe)
    finally:
        recording.command(b"debug-stop")
        pipe.Close()


def attach():
    name = os.environ.pop("REDVOICE_STT_TRACE_PIPE")
    supervisor = int(os.environ.pop("REDVOICE_STT_TRACE_PID"))
    if not re.fullmatch(r"RedVoice\.Trace\.[0-9a-f]{32}", name) or supervisor <= 0:
        raise ValueError
    _, attributes = _security()
    pipe = win32pipe.CreateNamedPipe(
        "\\\\.\\pipe\\" + name,
        win32pipe.PIPE_ACCESS_DUPLEX | win32pipe.FILE_FLAG_FIRST_PIPE_INSTANCE,
        win32pipe.PIPE_TYPE_MESSAGE
        | win32pipe.PIPE_READMODE_MESSAGE
        | win32pipe.PIPE_REJECT_REMOTE_CLIENTS,
        1,
        512,
        16,
        1000,
        attributes,
    )
    recording = Recording()
    threading.Thread(target=_serve, args=(pipe, supervisor, recording), daemon=True).start()
    return recording
