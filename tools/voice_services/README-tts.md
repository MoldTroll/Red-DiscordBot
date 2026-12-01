# 한국어 TTS 워커

두 Red 인스턴스가 하나의 워커에 한국어 텍스트와 감정을 보내고, 각각 WAV를 받아 재생할 수 있다. 기본 주소는 `http://127.0.0.1:8766`이다. 아래 명령은 Linux의 저장소 루트에서 실행한다.

## CLOVA로 시작하기

CLOVA 합성은 네이버에서 수행한다. 2 vCPU·4 GB 봇 VM에 워커를 함께 두면 두 인스턴스가 같은 주소와 토큰을 사용할 수 있다. 봇이 다른 VM에 있다면 아래 원격 연결 설정을 사용한다.

```bash
python3.11 -m venv ~/.venvs/red-tts
source ~/.venvs/red-tts/bin/activate
python -m pip install --upgrade pip
python -m pip install --only-binary=:all: -r tools/voice_services/requirements-tts.txt
python -m pip check
```

네이버 클라우드 콘솔에서 애플리케이션의 CLOVA Voice 사용을 활성화한다. 서비스 관리자의 비밀 저장소 또는 워커 계정만 읽을 수 있는 환경 파일에 다음 값을 설정한다.

| 환경 변수 | 값 또는 기본값 |
| --- | --- |
| `TTS_BACKEND` | `clova` (기본값) 또는 `qwen` |
| `VOICE_SERVICE_TOKEN` | 필수. 봇과 이 TTS 워커가 공유하는 임의의 Bearer 토큰. 예를 들어 `openssl rand -hex 32`로 생성한다. |
| `VOICE_HOST`, `VOICE_PORT` | 기본값 `127.0.0.1`, `8766` |
| `CLOVA_CLIENT_ID`, `CLOVA_CLIENT_SECRET` | CLOVA 사용 시 워커에만 설정한다. |
| `CLOVA_SPEAKER` | 기본값 `vara`. `vmikyung`, `vdain`, `vyuna`, `vgoeun`, `vdaeseong`도 네 감정을 지원한다. |
| `TTS_MAX_REQUESTS_PER_MINUTE` | 기본값 `30`. 두 봇을 합쳐 한 워커 프로세스가 최근 60초간 수락할 합성 요청 수. |
| `TTS_TIMEOUT_SECONDS` | 기본값 `60`. 합성 요청에 응답을 기다리는 최대 시간(초). |

환경을 로드한 뒤 가상환경의 Python으로 워커를 실행한다. 서비스 관리자를 사용하는 경우 같은 가상환경과 환경 변수를 지정한다.

```bash
python tools/voice_services/service_tts.py
```

## 로컬 GPU에서 Qwen 사용하기

7950X·64 GB·RTX 5070 Ti 호스트가 원격 추론 후보라면 CUDA가 보이는 Linux 환경에 워커를 배치한다. 아래 예시는 Python 3.12와 공식 CUDA 12.8 wheel을 사용한다. 시스템 패키지 관리자로 SoX를 설치하고 `nvidia-smi`로 드라이버와 GPU를 확인한다. 패키지 설치 시 필요한 Python SoX 래퍼는 소스 배포를 사용한다. [Qwen 설치·API](https://github.com/QwenLM/Qwen3-TTS) · [PyTorch CUDA wheel](https://pytorch.org/get-started/previous-versions/)

```bash
python3.12 -m venv ~/.venvs/red-tts-qwen
source ~/.venvs/red-tts-qwen/bin/activate
python -m pip install --upgrade pip
python -m pip install --only-binary=:all: torch==2.8.0 torchaudio==2.8.0 --index-url https://download.pytorch.org/whl/cu128
python -m pip install --only-binary=:all: --no-binary=sox -r tools/voice_services/requirements-tts-local.txt
python -m pip check
python -c 'import torch; print(torch.cuda.is_available(), torch.version.cuda)'
export TTS_BACKEND=qwen
# VOICE_SERVICE_TOKEN 등 공통 환경 변수를 로드한다.
python tools/voice_services/service_tts.py
```

첫 기동 시 Hugging Face에서 모델과 토크나이저를 워커 계정의 캐시에 받는다. 캐시 위치를 고정하려면 최초 다운로드 전에 `HF_HOME`을 설정한다. 가중치가 준비된 뒤 같은 캐시에서 `HF_HUB_OFFLINE=1`로 재기동해 오프라인 준비 상태를 확인할 수 있다. 워커는 시작할 때 GPU 0에 BF16과 eager attention으로 모델을 한 번 로드하고 준비가 끝나면 HTTP를 연다. 한국어 Sohee 화자에게 각 감정에 대응하는 고정 지시문을 전달한다. 모델이 반환한 샘플레이트를 사용해 mono PCM16 WAV로 변환한다. [공식 CustomVoice 모델 카드](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice)

## Windows에서 직접 실행하기

PowerShell에서도 같은 워커와 환경 변수를 사용한다. 저장소 루트에서 아래 명령으로 CLOVA용 환경을 만들고, 서비스 계정의 환경에 토큰과 CLOVA 키를 지정한 후 실행한다.

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: -r tools/voice_services/requirements-tts.txt
.\.venv\Scripts\python.exe tools/voice_services/service_tts.py
```

Qwen용으로는 `py -3.12 -m venv .venv-qwen`으로 별도 환경을 만들고 위 GPU 설치 명령의 `python`을 `.\.venv-qwen\Scripts\python.exe`로 바꿔 실행한다. 서비스 계정의 PATH에서 `sox --version`과 `nvidia-smi`를 확인한 후 `$env:TTS_BACKEND = 'qwen'`으로 같은 스크립트를 실행한다.

## 봇 연결과 HTTP 확인

같은 VM에서는 loopback을 쓴다. 원격 GPU 호스트를 사용할 때는 워커의 `VOICE_HOST`를 사설 VPN 주소로 설정하고 방화벽에서 봇 VM만 허용하거나, 워커를 loopback에 두고 TLS 역방향 프록시로 연결한다. 두 봇 각각에 같은 TTS 기본 URL과 워커용 토큰을 설정한다. STT 워커를 함께 쓴다면 별도 토큰을 지정한다. 프록시에서도 Authorization 헤더와 요청 본문 로깅을 끈다. CLOVA 선택 시 합성할 원문은 네이버로 전송되고 사용량에 따라 과금된다.

두 경로는 모두 `Authorization: Bearer <token>`을 요구한다. 준비 확인은 모델 합성이나 유료 호출 없이 HTTP 200과 `{"status":"ok"}`를 반환한다.

```bash
TTS_URL=http://127.0.0.1:8766
printf 'Authorization: Bearer %s\n' "$VOICE_SERVICE_TOKEN" |
  curl --fail --silent --show-error -H @- "$TTS_URL/health"
```

`POST /synthesize`는 압축하지 않은 UTF-8 `application/json`을 받는다. `text`와 `tone`은 모두 필수다. 텍스트는 양끝 공백을 제거한 뒤 1~200자이고 JSON 전체 한도는 8 KiB다. CLOVA는 한국어 요청당 2,000자, 문장당 200자를 허용한다. 두 백엔드에 같은 요청을 보낼 수 있도록 워커가 발화당 200자로 제한한다. [CLOVA Premium 요청·응답](https://api.ncloud-docs.com/docs/ai-naver-clovavoice-ttspremium) · [CLOVA 오류 코드](https://api.ncloud-docs.com/docs/ai-naver-clovavoice)

| `tone` | CLOVA `emotion` | Qwen 지시 |
| --- | --- | --- |
| `neutral` | 0 | 차분하고 자연스럽게 |
| `happy` | 2 | 밝고 기쁘게 |
| `sad` | 1 | 부드럽고 슬프게 |
| `angry` | 3 | 단호하고 화난 목소리로 |

아래 명령은 실제 합성을 한 건 요청한다. CLOVA로 실행하면 과금될 수 있다. 성공 시 `audio/wav`에 mono signed PCM16이 들어 있으며 CLOVA 샘플레이트는 24 kHz다. 두 백엔드 모두 WAV 파일을 최대 8 MiB, 재생 길이를 최대 120초로 제한한다. 봇에서도 같은 수신·재생 한도를 사용한다. 합성 대기시간(기본 60초)에 네트워크 전송 여유를 더해 클라이언트의 HTTP 타임아웃을 설정하고, 재생에는 반환한 WAV 길이에 맞는 별도 시간을 허용한다.

```bash
printf 'Authorization: Bearer %s\n' "$VOICE_SERVICE_TOKEN" |
  curl --fail --silent --show-error "$TTS_URL/synthesize" \
  -H @- \
  -H 'Content-Type: application/json' \
  --data '{"text":"반갑습니다.","tone":"happy"}' --output greeting.wav
```

한 번에 한 건만 합성한다. 429 응답의 `Retry-After`는 초 단위다. CLOVA 호출을 시작한 후에는 오류나 타임아웃도 분당 한도에 포함한다. 504를 받은 후에도 Qwen이 이미 시작한 GPU 작업을 마치는 동안 다른 요청은 429를 받을 수 있다. CLOVA 타임아웃 뒤의 재요청은 추가 과금될 수 있다.

| HTTP | 운영 시 확인할 항목 |
| --- | --- |
| 400, 408, 413, 415 | JSON 필드·감정·텍스트 길이, 본문 전송 시간, 8 KiB 한도와 Content-Type·압축 여부 |
| 401 | 클라이언트와 워커가 같은 토큰을 쓰는지 확인 |
| 429 | 진행 중인 합성 또는 최근 60초 한도. `Retry-After` 확인 |
| 502 | CLOVA 자격 증명·음성 설정, 예상과 다른 WAV, 또는 로컬 모델 추론 오류 |
| 503 | CLOVA가 429/503을 반환. 사용량, 콘솔 API 활성화 여부와 서비스 상태 확인 |
| 504 | 합성 대기 시간 초과. 입력 길이, 원격 네트워크와 GPU 상태 확인 |

GPU 추론이 멈추면 HTTP 프로세스는 살아 있어서 `/health`가 200일 수 있다. 504 이후 새 요청이 계속 429를 받으면 두 봇의 합성 요청을 잠시 중지하고 GPU 사용 상태를 확인한다. 진행이 멈춘 경우 워커 서비스만 재시작한다. systemd를 사용하는 경우 서비스에 유한한 `TimeoutStopSec`(예: 90초)를 두면 정상 종료를 기다린 뒤 멈춘 워커 프로세스를 종료할 수 있다. 재시작 후 `/health`를 확인하고 짧은 발화 한 건으로 복구를 확인한다.

## 유료 호출 없이 검증하기

기본 워커 가상환경에서 다음 명령을 실행한다. HTTP 테스트는 loopback mock 공급자를 사용한다. 실제 Discord 통화, 네이버 유료 합성, 운영 GPU의 추론 지연과 감정별 청감은 배포 전 현장 검증 항목이다.

```bash
python -m unittest discover -s tools/voice_services/tests -p test_service_tts.py -v
```
