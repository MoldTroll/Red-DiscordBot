"""Windows 트레이 실행 테스트에 사용하는 로컬 HTTP 대역이다."""

import hmac
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import subprocess
import sys
import time


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        expected = "Bearer " + self.server.token
        if self.path != "/health":
            status = 404
        elif not hmac.compare_digest(self.headers.get("Authorization", ""), expected):
            status = 401
        elif Path("reject-health").exists():
            status = 401
        else:
            Path(f"healthy-{os.getpid()}").touch()
            status = 200
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


def main():
    if os.environ.get(os.environ["SMOKE_SETTING"]) != os.environ["SMOKE_EXPECTED"]:
        sys.exit(8)
    if os.environ.get("SMOKE_LOCAL_TTS") == "1":
        settings = json.loads(Path("voice-settings.json").read_bytes())
        engine = settings["TTS_BACKEND"]
        key = f"TTS_{engine.upper()}_SPEAKER"
        if engine == "qwen-character":
            key = "TTS_QWEN_CHARACTER"
            profile = json.loads(
                (Path("characters") / settings[key] / "profile.json").read_bytes()
            )
            if json.loads(os.environ["REDVOICE_CHARACTER_TUNING"]) != [
                profile["pitch"],
                profile["speed"],
            ]:
                sys.exit(8)
        default = {"qwen": "Sohee", "piper": "nangdok", "qwen-character": ""}[engine]
        expected = engine, settings.get(key, default)
        if (os.environ.get("TTS_BACKEND"), os.environ.get(key)) != expected:
            sys.exit(8)
    if "VOICE_SERVICE_TOKEN" in os.environ:
        sys.exit(9)
    if (
        "SMOKE_STT_BACKEND" in os.environ
        and os.environ.get("STT_BACKEND") != os.environ["SMOKE_STT_BACKEND"]
    ):
        sys.exit(10)
    if "SMOKE_BRIDGE" in os.environ:
        bridge = Path(os.environ["SMOKE_BRIDGE"])
        if os.environ.get("STT_WHISPER_CPP_BRIDGE") != str(bridge) or not bridge.is_file():
            sys.exit(10)
    token = Path(os.environ["VOICE_SERVICE_TOKEN_FILE"]).read_text(encoding="ascii").strip()
    for stream, value in [(sys.stderr, token), (sys.stdout, os.environ["MOCK_CONTENT"])]:
        if stream:
            try:
                print(value, file=stream, flush=True)
            except OSError:
                pass
    address = (os.environ["VOICE_HOST"], int(os.environ["VOICE_PORT"]))
    with HTTPServer(address, Health) as server:
        server.token = token
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(180)"])
        try:
            pending = Path("pids.tmp")
            pending.write_text(json.dumps([os.getpid(), child.pid]), encoding="ascii")
            # 읽기 핸들이 열린 이전 파일을 교체하지 않도록 실행마다 별도 기록을 게시한다.
            pending.replace(f"pids-{time.monotonic_ns():020d}.json")
            server.serve_forever()
        finally:
            child.terminate()
            child.wait()


if __name__ == "__main__":
    main()
