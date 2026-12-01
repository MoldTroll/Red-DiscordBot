# 한국어 음성 전사 워커

`service_stt.py`는 화자 한 명의 WAV 발화 구간을 한국어로 전사합니다. Red, TTS, 트레이 앱과 독립적으로 설치하고 실행할 수 있습니다.

## 설치와 로컬 모델

저장소 루트에서 대상 운영체제의 명령을 실행합니다. 설치 명령은 미리 빌드된 wheel만 사용합니다.

**Linux x86-64 (Bash)**

```bash
python3.11 -m venv .venv-stt
.venv-stt/bin/python -m pip install --only-binary=:all: -r tools/voice_services/requirements-stt.txt
.venv-stt/bin/python -m pip check
```

**Windows x64 (PowerShell)**

CPU와 CUDA 모두 Microsoft Visual C++ x64 재배포 가능 패키지가 필요합니다. 설치 후 `import ctranslate2`로 네이티브 라이브러리까지 로딩되는지 확인하세요. [CTranslate2 Windows 요구 사항](https://github.com/OpenNMT/CTranslate2/blob/v4.9.1/docs/installation.md#L19-L23)

```powershell
py -3.11 -m venv .venv-stt
.\.venv-stt\Scripts\python.exe -m pip install --only-binary=:all: -r tools/voice_services/requirements-stt.txt
.\.venv-stt\Scripts\python.exe -m pip check
.\.venv-stt\Scripts\python.exe -c "import ctranslate2"
```

한국어를 지원하는 다국어 CTranslate2 Whisper 모델의 배포 디렉터리 전체를 준비합니다. 워커는 `model.bin`, `config.json`, `tokenizer.json`을 확인하고 로컬 파일만 읽습니다. 어휘 파일과 `preprocessor_config.json` 등 모델이 제공하는 부속 파일도 보존하세요. 영어 전용 모델이면 시작 단계에서 중단합니다. [faster-whisper 모델 로딩](https://github.com/SYSTRAN/faster-whisper/blob/v1.2.1/faster_whisper/transcribe.py#L637-L699)

## 인증과 실행

배포 담당자가 STT 전용 토큰 파일을 준비하고 워커와 호출자에게 각 환경에서 읽을 수 있는 **파일 경로**를 전달합니다. 파일 접근 권한은 배포 담당자와 해당 서비스 계정으로 한정하세요. 아래는 저장소 루트를 기준으로 한 가상의 모델·비밀 파일 경로입니다. 비밀 파일은 작업 트리 밖에 둡니다.

| 환경 변수 | 기본값 | 용도 |
| --- | --- | --- |
| `VOICE_SERVICE_TOKEN_FILE` | 배포 시 지정 | 공백 없는 출력 가능한 ASCII 토큰 한 줄. BOM 없이 최대 8183바이트이며 끝의 LF 또는 CRLF 한 번을 허용합니다. |
| `VOICE_SERVICE_TOKEN` | 기존 배포 호환 | 이전에 직접 주입하던 토큰을 단독 설정한 경우에만 사용합니다. 두 변수가 모두 있으면 빈 값이라도 시작에 실패합니다. |
| `VOICE_HOST` | `127.0.0.1` | 워커가 수신할 주소 |
| `VOICE_PORT` | `8765` | STT 전용 TCP 포트 |
| `STT_MODEL` | 필수 | 로컬 CTranslate2 모델 디렉터리 |
| `STT_DEVICE` | `cpu` | `cpu` 또는 `cuda` |
| `STT_COMPUTE_TYPE` | CPU `int8`, CUDA `float16` | 선택한 장치에서 지원하는 연산 형식 |
| `STT_CPU_THREADS` | `2` | CTranslate2 작업당 CPU 스레드 수 |
| `STT_MAX_CONCURRENCY` | `1` | 업로드와 추론을 포함한 동시 요청 수 |
| `STT_MAX_SECONDS` | `30` | 한 요청의 최대 오디오 길이(초) |

```bash
export VOICE_SERVICE_TOKEN_FILE=../example-secrets/stt-token
export STT_MODEL=../example-models/multilingual-whisper
.venv-stt/bin/python tools/voice_services/service_stt.py
```

```powershell
$env:VOICE_SERVICE_TOKEN_FILE = '../example-secrets/stt-token'
$env:STT_MODEL = '../example-models/multilingual-whisper'
.\.venv-stt\Scripts\python.exe tools/voice_services/service_stt.py
```

사람은 위 명령을 터미널에서 실행합니다. 위임받은 자동화는 서비스 관리자에서 같은 작업 디렉터리, 같은 Python 실행 파일과 환경 변수를 설정해 시작합니다. STT 워커의 설정 인터페이스는 CLI이며 `main()`의 `Config.from_env()`가 두 경우에 같은 규칙을 적용합니다. 별도 설정 GUI나 MCP 도구는 제공하지 않습니다. 파일과 환경변수의 유효성만 점검하려면 해당 가상환경에서 `python -c "from tools.voice_services.service_stt import Config; Config.from_env()"`를 실행합니다.

트레이 등 외부 실행기가 파일 모드를 선택하면 자식 워커에는 `VOICE_SERVICE_TOKEN_FILE`만 전달하고 상속된 `VOICE_SERVICE_TOKEN`은 자식 환경에서 제거합니다. 실행기가 직접 호출하는 `/health`에도 같은 파일의 토큰을 사용합니다. 다른 프로세스나 부모 프로세스의 환경은 변경할 필요가 없습니다.

워커는 시작할 때 파일을 읽고 설정 원본에 쓰지 않습니다. 토큰을 교체할 때는 읽기 권한을 유지한 새 파일을 준비해 같은 파일시스템에서 원자적으로 교체하고 워커와 호출자를 함께 갱신·재시작하세요. 배포 설정의 동시 편집은 관리 도구에서 최신 버전을 다시 읽고 자신이 담당한 키만 바꿉니다. 버전 충돌이 발생하면 다른 사람의 변경을 보존한 뒤 다시 적용합니다.

모델, 음성 활동 감지(VAD), 디코더가 시작 점검을 통과하면 워커가 포트를 엽니다. 원격 연결에는 사설 VPN 또는 loopback 워커 앞단의 HTTPS 리버스 프록시를 사용합니다. 방화벽은 호출자의 접근만 허용하고 프록시에서도 인증 헤더와 요청·응답 본문 기록을 끕니다.

## 동시 전사와 GPU

두 봇의 전사 요청이 겹치면 기본값 `STT_MAX_CONCURRENCY=1`에서는 뒤의 요청이 `503`을 받습니다. 두 인스턴스의 `WorkerClient`를 연결한 점검에서는 호출 대상 봇이 이 발화를 놓쳐 응답하지 못할 수 있었습니다. 워커 한 개를 공유할 때는 모델을 두 번 동시에 실행할 RAM·VRAM이 충분한지 확인한 뒤 `STT_MAX_CONCURRENCY=2`로 점검하세요. 봇별로 분리하면 각 워커에 서로 다른 포트와 전용 토큰 파일을 지정합니다. 자원이 적은 CPU 환경에서는 작은 다국어 모델과 `int8`, 동시성 1부터 요청 지연과 메모리 사용량을 측정합니다.

CUDA compute capability 12.0(`sm_120`)인 Blackwell GPU에서는 CTranslate2 4.9.1의 Windows/Linux x86-64 wheel을 사용할 수 있습니다. CUDA 12.8로 빌드된 두 wheel에는 `sm_120` 네이티브 코드가 들어 있으며 별도 cuDNN 설치가 필요하지 않습니다. [GPU별 연산 능력](https://developer.nvidia.com/cuda/gpus) · [CTranslate2의 Blackwell 빌드 변경](https://github.com/OpenNMT/CTranslate2/pull/2156) · [Windows wheel 설정](https://github.com/OpenNMT/CTranslate2/blob/v4.9.1/python/tools/prepare_build_environment_windows.sh) · [Linux wheel 설정](https://github.com/OpenNMT/CTranslate2/blob/v4.9.1/python/tools/prepare_build_environment_linux.sh)

해당 GPU와 CUDA 12.8.x를 지원하는 드라이버 및 cuBLAS 12 런타임을 준비합니다. 워커 계정의 라이브러리 검색 경로에 런타임이 있어야 하며 Windows는 x64 Visual C++ 런타임도 필요합니다. `nvidia-smi`로 장치와 드라이버를 확인하고, 가상환경에서 `python -c "import ctranslate2 as ct; print(ct.get_supported_compute_types('cuda'))"`를 실행합니다. `float16`이 표시되면 `STT_DEVICE=cuda`로 워커를 시작하고 테스트 WAV를 전사합니다. [NVIDIA CUDA 드라이버 요구 사항](https://docs.nvidia.com/cuda/archive/12.8.1/cuda-toolkit-release-notes/index.html#cuda-driver) · [CTranslate2 설치](https://opennmt.net/CTranslate2/installation.html)

## HTTP 계약과 점검

두 엔드포인트 모두 Bearer 인증을 요구합니다. 클라이언트는 토큰 파일에서 읽은 값 앞에 `Bearer `를 붙여 `Authorization` 헤더로 보냅니다.

| 요청 | 성공 응답 |
| --- | --- |
| `GET /health` | `200` 및 `{"status":"ok"}` |
| `POST /transcribe` | `Content-Type: audio/wav`로 16 kHz 모노 signed 16-bit little-endian PCM WAV 전체를 보내면 `200` 및 `{"text":"…"}`. 무음은 `{"text":""}`입니다. |

겹쳐 말하는 화자는 수집 단계에서 사용자별 스트림으로 나눠 요청합니다. 같은 화자의 구간은 최대 길이 전에 발화 경계에서 나누고 호출 측에서 순서를 보존합니다. `400`은 잘못된 WAV, `401`은 인증 실패, `408`은 업로드 30초 초과, `413`은 크기·길이 초과, `415`는 지원하지 않는 미디어 형식·압축을 뜻합니다. 전체 본문 한도는 `32,000 × STT_MAX_SECONDS + 65,536`바이트입니다. 추론 실패는 `500`입니다. `503`을 재시도하는 클라이언트는 `Retry-After` 이후에도 유효한 발화만 다시 보냅니다.

인터넷 접근을 차단한 워커를 점검하려면 저장소 루트에서 같은 토큰 파일 경로를 설정한 별도 터미널을 엽니다. “오늘”이 포함된 비식별 테스트 발화를 `sample-ko.wav`로 준비하고 아래 예제를 가상환경 Python으로 실행합니다. VPN 주소로만 수신하는 워커는 예제의 loopback 주소를 해당 주소로 바꾸세요. HTTPS 프록시를 이용할 때는 `HTTPSConnection`과 공개한 TLS 포트를 사용합니다.

```python
import http.client
import json
import os
from pathlib import Path

from tools.voice_services.service_stt import read_service_token

headers = {"Authorization": "Bearer " + read_service_token()}
conn = http.client.HTTPConnection("127.0.0.1", int(os.getenv("VOICE_PORT", "8765")), timeout=60)
try:
    conn.request("GET", "/health", headers=headers)
    health = conn.getresponse()
    health.read()
    assert health.status == 200
    conn.request("POST", "/transcribe", body=Path("sample-ko.wav").read_bytes(),
                 headers={**headers, "Content-Type": "audio/wav"})
    result = conn.getresponse()
    assert result.status == 200
    print("예상 단어 인식", "오늘" in json.load(result)["text"])
finally:
    conn.close()
```

모델 없는 단독 테스트는 저장소 루트에서 `.venv-stt/bin/python -m unittest discover -s tools/voice_services -p test_service_stt.py`로 실행합니다. Windows에서는 `.\.venv-stt\Scripts\python.exe`를 사용합니다. [구현과 검증 기록](../../docs/voicechat/stt/IMPLEMENTATION.md) · [남은 운영 검증](../../docs/voicechat/stt/TODO.md)
