# 한국어 음성 전사 워커

`service_stt.py`는 화자 한 명의 발화 구간을 WAV로 받아 한국어 텍스트를 반환합니다. Red, TTS, 트레이 앱과 독립적으로 설치하고 실행할 수 있습니다.

## 설치와 로컬 모델

저장소 루트에서 대상 운영체제의 명령을 실행합니다. 설치 명령은 미리 빌드된 wheel만 사용합니다.

**Linux x86-64 (Bash)**

```bash
python3.11 -m venv .venv-stt
.venv-stt/bin/python -m pip install --only-binary=:all: -r tools/voice_services/requirements-stt.txt
.venv-stt/bin/python -m pip check
```

**Windows x64 (PowerShell)**

```powershell
py -3.11 -m venv .venv-stt
.\.venv-stt\Scripts\python.exe -m pip install --only-binary=:all: -r tools/voice_services/requirements-stt.txt
.\.venv-stt\Scripts\python.exe -m pip check
```

한국어를 지원하는 **다국어 CTranslate2 Whisper 모델**의 배포 디렉터리 전체를 로컬 경로에 복사합니다. 공식 small 모델은 `model.bin`, `config.json`, `tokenizer.json`, `vocabulary.txt`를 포함합니다. 모델이 제공하는 `preprocessor_config.json` 등 부속 파일도 함께 복사하세요. `STT_MODEL`에는 이 디렉터리를 지정합니다. 워커는 로컬 파일만 열며 토크나이저가 없거나 영어 전용 모델이면 시작 단계에서 중단합니다. [공식 small 모델 파일](https://huggingface.co/Systran/faster-whisper-small/tree/main) · [faster-whisper 모델 로딩](https://github.com/SYSTRAN/faster-whisper/blob/v1.2.1/faster_whisper/transcribe.py#L637-L699)

## 설정과 실행

| 환경 변수 | 기본값 | 용도 |
| --- | --- | --- |
| `VOICE_SERVICE_TOKEN` | 필수 | 공백 없는 출력 가능한 ASCII 비밀값. STT 워커와 호출하는 봇에 같은 값을 주입합니다. |
| `VOICE_HOST` | `127.0.0.1` | 워커가 수신할 주소 |
| `VOICE_PORT` | `8765` | STT 전용 TCP 포트 |
| `STT_MODEL` | 필수 | 로컬 CTranslate2 모델 디렉터리 |
| `STT_DEVICE` | `cpu` | `cpu` 또는 `cuda` |
| `STT_COMPUTE_TYPE` | CPU `int8`, CUDA `float16` | 선택한 장치에서 지원하는 연산 형식 |
| `STT_CPU_THREADS` | `2` | CTranslate2 작업당 CPU 스레드 수 |
| `STT_MAX_CONCURRENCY` | `1` | 업로드와 추론을 포함해 동시에 처리할 요청 수 |
| `STT_MAX_SECONDS` | `30` | 요청 하나에 담을 수 있는 최대 오디오 길이(초) |

아래에서 모델 경로를 바꾸고 STT 전용 토큰을 입력합니다. 상시 운영할 때는 서비스 관리자의 비밀 저장소에서 프로세스 환경에 주입하세요.

```bash
export STT_MODEL=/srv/models/faster-whisper-base
read -r -s -p 'STT token> ' VOICE_SERVICE_TOKEN
echo
export VOICE_SERVICE_TOKEN
.venv-stt/bin/python tools/voice_services/service_stt.py
```

```powershell
$env:STT_MODEL = 'D:\Models\faster-whisper-base'
$env:VOICE_SERVICE_TOKEN = [Net.NetworkCredential]::new('', (Read-Host 'STT token' -AsSecureString)).Password
.\.venv-stt\Scripts\python.exe tools/voice_services/service_stt.py
```

워커는 모델을 열고 생성한 샘플로 VAD와 디코더를 점검한 뒤 수신을 시작합니다. 인증된 `GET /health`의 200 응답으로 준비 상태를 확인하세요. 원격 연결에는 사설 VPN 주소 또는 loopback 워커 앞단의 HTTPS 리버스 프록시를 사용합니다. 방화벽의 허용 대상을 봇 VM으로 한정하고, 프록시에서도 Authorization 헤더와 요청·응답 본문 기록을 끕니다. 워커는 토큰, 음성, 전사 본문을 로그에 남기지 않습니다.

### 봇 두 개가 동시에 듣는 구성

기본값 `STT_MAX_CONCURRENCY=1`에서 두 봇의 전사 요청이 겹치면 나중 요청이 `503`을 받습니다. 두 Red 인스턴스의 `WorkerClient`를 사용한 통합 점검에서는 이 요청을 재시도하지 않아 해당 발화가 소실됐습니다. 이 경우 호출한 캐릭터가 답하지 않을 수 있습니다. **워커 한 개를 공유하려면** 선택한 모델을 동시에 실행할 RAM·VRAM이 충분한지 확인한 뒤 `STT_MAX_CONCURRENCY=2`를 지정하고 두 봇에서 동시에 요청해 보세요. **봇별 워커를 둘 경우** 각 워커에 별도 포트·토큰을 배정하고 각 봇에 해당 엔드포인트를 설정합니다.

4650GE 호스트의 2 vCPU/4 GB Linux VM에서는 다국어 tiny 또는 base, CPU `int8`, 동시성 1로 먼저 봇을 포함한 메모리 사용량과 지연을 측정하세요. 두 봇의 동시 요청을 처리할 여유가 부족하면 7950X/64 GB/RTX 5070 Ti 장비에서 워커를 시험할 수 있습니다. 두 구성의 처리량과 실제 통화 품질은 현장 검증 대상입니다.

### RTX 5070 Ti 실행 조건

RTX 5070 Ti는 CUDA compute capability 12.0(`sm_120`)입니다. CTranslate2 4.9.1의 Windows/Linux x86-64 wheel은 CUDA 12.8로 빌드되어 `sm_120` 네이티브 코드를 포함합니다. 두 wheel 모두 `WITH_CUDNN=OFF`로 빌드되어 별도 cuDNN 설치가 필요하지 않습니다. [NVIDIA GPU 목록](https://developer.nvidia.com/cuda/gpus) · [CTranslate2 Blackwell 빌드 변경](https://github.com/OpenNMT/CTranslate2/pull/2156) · [Windows wheel 설정](https://github.com/OpenNMT/CTranslate2/blob/v4.9.1/python/tools/prepare_build_environment_windows.sh) · [Linux wheel 설정](https://github.com/OpenNMT/CTranslate2/blob/v4.9.1/python/tools/prepare_build_environment_linux.sh)

RTX 5070 Ti를 지원하는 드라이버와 CUDA 12.8.x의 cuBLAS 12 런타임을 준비합니다. CUDA 12.8 Update 1의 대응 드라이버는 Windows 572.61, Linux 570.124.06 이상입니다. 워커 계정에서 Windows의 `PATH` 또는 Linux의 동적 라이브러리 검색 경로로 해당 라이브러리에 접근할 수 있어야 합니다. Windows는 x64 Visual C++ 런타임도 필요합니다. [CUDA 12.8 Update 1 릴리스 노트](https://docs.nvidia.com/cuda/archive/12.8.1/cuda-toolkit-release-notes/index.html#cuda-driver) · [CTranslate2 설치 문서](https://opennmt.net/CTranslate2/installation.html)

`nvidia-smi`에서 장치와 드라이버를 확인한 뒤, 가상환경의 Python으로 `python -c "import ctranslate2 as ct; print(ct.__version__, ct.get_supported_compute_types('cuda'))"`를 실행합니다. `float16`이 표시되면 `STT_DEVICE=cuda`로 워커를 시작하고 아래의 실제 WAV 점검까지 수행하세요. DLL 오류는 런타임 검색 경로를, 커널 이미지 오류는 CTranslate2 버전과 드라이버를 확인합니다.

## HTTP 계약과 검증

모든 요청에 `Authorization: Bearer <STT 토큰>`을 보냅니다. `POST /transcribe`의 `Content-Type`은 `audio/wav`이며 본문은 **16 kHz 모노 signed 16-bit little-endian PCM WAV 파일 전체**입니다. 워커는 감지한 발화를 순서대로 연결해 JSON `{"text":"안녕하세요"}`를 반환합니다. 무음은 `{"text":""}`입니다. 겹쳐 말한 사람은 수집 단계에서 사용자별 스트림으로 분리해 별도 요청을 보냅니다. 이미 혼합한 WAV를 보내면 두 사람의 말이 한 전사에 섞일 수 있습니다. 같은 화자의 구간은 최대 길이 전에 발화 경계에서 나누고 호출 측에서 순서를 보존하세요.

| 응답 | 처리 |
| --- | --- |
| `400` | WAV 손상, 채널, 샘플레이트, 비트 깊이를 확인합니다. |
| `401` | STT 전용 토큰과 Bearer 헤더를 확인합니다. |
| `408` | WAV 업로드가 30초를 초과했습니다. 연결을 확인합니다. |
| `413` | 구간 길이 또는 메타데이터 크기를 줄입니다. 전체 본문 한도는 `32,000 × STT_MAX_SECONDS + 65,536`바이트입니다. |
| `415` | `Content-Type: audio/wav`와 압축하지 않은 본문을 사용합니다. |
| `500` | 추론이 실패했습니다. 워커 호스트에서 모델 및 장치 상태를 확인합니다. |
| `503` | 워커가 가득 찼습니다. 재시도를 지원하는 클라이언트는 `Retry-After` 이후 유효한 발화만 다시 보냅니다. |

모델 없는 단독 테스트는 저장소 루트에서 `.venv-stt/bin/python -m unittest discover -s tools/voice_services -p test_service_stt.py`로 실행합니다. Windows에서는 `.\.venv-stt\Scripts\python.exe`를 사용합니다. Windows에서는 wheel 전용 단독 설치와 `pip check`, loopback 인증·동시성을 검증했습니다. 임시 합성 가중치로 실제 CLI를 띄워 CPU INT8 디코더 준비와 Silero VAD를 실행했고, 저음량 합성 PCM에서 빈 전사를 받았습니다. Linux CPython 3.11 x86-64는 wheel 해석(dry-run)까지 확인했습니다. 실제 Discord 통화, 운영 VM, RTX 5070 Ti와 운영 모델 전사는 검증 전입니다.

실제 오프라인 모델을 점검하려면 워커의 인터넷 접근을 차단한 뒤, 같은 토큰을 주입한 별도 로컬 터미널에서 아래 Python 예제를 실행하세요. 워커가 VPN 주소에서만 수신한다면 예제의 `127.0.0.1`을 해당 주소로 바꾸세요. `sample-ko.wav`에는 “오늘”이 들어간 짧은 문장을 녹음해 사용합니다. 결과에는 HTTP 상태와 예상 단어 인식 여부만 표시됩니다.

```python
import http.client
import json
import os
from pathlib import Path

headers = {"Authorization": "Bearer " + os.environ["VOICE_SERVICE_TOKEN"]}
conn = http.client.HTTPConnection("127.0.0.1", int(os.getenv("VOICE_PORT", "8765")), timeout=60)
conn.request("GET", "/health", headers=headers)
health = conn.getresponse()
health.read()
print("health", health.status)
assert health.status == 200

conn.request(
    "POST", "/transcribe", body=Path("sample-ko.wav").read_bytes(),
    headers={**headers, "Content-Type": "audio/wav"},
)
response = conn.getresponse()
print("transcribe", response.status)
assert response.status == 200
text = json.load(response)["text"]
print("예상 단어 인식", "오늘" in text)
conn.close()
```

같은 형식의 무음 WAV를 보내면 `text == ""`가 기대값입니다. 장치나 모델을 바꿔 비교할 때는 동일 샘플의 요청 시간, RAM·VRAM 사용량과 두 봇이 겹쳐 요청할 때의 503 빈도를 기록하세요.
