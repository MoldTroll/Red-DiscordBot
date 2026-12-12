# 한국어 TTS 워커

Red와 MoldVoiceBot은 하나의 워커에 한국어 텍스트와 감정을 보내고 WAV 또는 실시간 PCM을 받아 재생할 수 있다. 기본 주소는 `http://127.0.0.1:8766`이다. 두 플랫폼은 [같은 HTTP 계약](#봇-연결과-http-확인)을 사용한다.

## Windows C# 워커

[WinUI 트레이와 설치 가이드](WINDOWS.md)에 따라 TTS ZIP을 설치한다. Windows에서는 Python 가상환경이나 pip 패키지가 필요 없다. CLOVA는 서비스 계정의 인증 파일, Piper Plus는 로컬 ONNX 파일, Qwen3-TTS는 고정 GGUF 모델을 준비한다. 모델 준비 절차는 설치 루트의 `README-qwen.md`에 있다. 저장소에서는 `windows/worker` 폴더에서 같은 문서를 찾을 수 있다. Qwen 기본 화자와 보정 없는 캐릭터는 별도의 가속 패키지 없이 PCM 스트리밍을 제공한다.

트레이에서 워커를 중지한 상태라면 TTS 설치 루트에서 직접 기동할 수 있다. 다음은 `Local` 프로필에서 모델을 준비한 후 기본 한국어 화자를 쓰는 예시다. 워커 토큰은 서비스 계정만 읽을 수 있는 파일에 둔다. CLI나 MCP에서 트레이 설정을 바꾸는 경우 [트레이 안내](WINDOWS.md)의 설정 검증과 버전 확인 절차를 따른다.

```powershell
$env:VOICE_SERVICE_TOKEN_FILE = '.data/tts/worker-token'
$env:TTS_BACKEND = 'qwen'
$env:TTS_QWEN_SPEAKER = 'Sohee'
.\desktop\worker\RedVoice.Worker.exe TTS
```

별도 PowerShell 창에서 같은 설치 루트를 연 뒤 기본 포트의 워커를 확인한다. 아래 요청은 로컬 Qwen을 선택했을 때 사용한다. CLOVA를 선택한 워커에서 실행하면 네이버에 원문이 전송되고 요금이 발생할 수 있다.

```powershell
$headers = @{ Authorization = 'Bearer ' + (Get-Content -LiteralPath '.data/tts/worker-token' -Raw).Trim() }
try {
    $url = 'http://127.0.0.1:8766'
    Invoke-RestMethod -Uri "$url/health" -Headers $headers -MaximumRedirection 0
    $body = [Text.Encoding]::UTF8.GetBytes('{"text":"반갑습니다.","tone":"happy"}')
    Invoke-WebRequest -UseBasicParsing -Uri "$url/synthesize" -Method Post -Headers $headers `
        -MaximumRedirection 0 -ContentType 'application/json' -Body $body -OutFile .\greeting.wav
} finally {
    $headers.Clear()
}
```

## Linux 기존 Python 워커

다음 설치·검증 명령은 Linux에서 기존 Python 워커를 별도로 유지하는 환경을 위한 것이다. 저장소 루트에서 실행한다.

### CLOVA로 시작하기

CLOVA 합성은 네이버에서 수행한다. 봇 VM에 워커를 함께 두면 두 인스턴스가 같은 주소와 토큰을 사용할 수 있다. 봇이 다른 VM에 있다면 아래 원격 연결 설정을 사용한다.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install --only-binary=:all: -r tools/voice_services/requirements-tts.txt
python -m pip check
```

네이버 클라우드 콘솔에서 애플리케이션의 CLOVA Voice 사용을 활성화한다. 운영자가 비밀 저장소에서 자격 증명을 각각 별도 파일로 제공하고 워커 서비스 계정에 읽기 권한을 부여한다. 환경 설정에는 파일 경로를 넣는다.

| 환경 변수 | 값 또는 기본값 |
| --- | --- |
| `TTS_BACKEND` | `clova` (기본값), `qwen`, `qwen-character` 또는 `piper` |
| `VOICE_SERVICE_TOKEN_FILE` | 필수. 봇과 TTS 워커가 공유하는 Bearer 토큰 파일 경로. |
| `VOICE_HOST`, `VOICE_PORT` | 기본값 `127.0.0.1`, `8766` |
| `CLOVA_CLIENT_ID_FILE`, `CLOVA_CLIENT_SECRET_FILE` | CLOVA 클라이언트 ID 파일과 비밀 키 파일 경로. CLOVA 워커만 읽는다. |
| `CLOVA_SPEAKER` | 기본값 `vara`. `vmikyung`, `vdain`, `vyuna`, `vgoeun`, `vdaeseong`도 네 감정을 지원한다. |
| `TTS_MAX_REQUESTS_PER_MINUTE` | 기본값 `30`. 두 봇을 합쳐 한 워커 프로세스가 최근 60초간 수락할 합성 요청 수. |
| `TTS_TIMEOUT_SECONDS` | 기본값 `60`. 합성 요청에 응답을 기다리는 최대 시간(초). 기본 Cog와 조합할 때 지원 범위는 1~60초다. Cog의 HTTP 제한 75초에 전송 시간을 남긴다. |

#### 사람이 설정할 때

가상 경로 예시인 `.data/tts/` 아래 파일 세 개를 운영자의 비밀 저장소나 볼륨으로 제공한다. Unix에서는 서비스 계정 소유의 0700 디렉터리와 0600 파일, Windows에서는 해당 계정만 읽을 수 있는 ACL을 사용한다. 파일마다 공백 없는 출력 가능한 ASCII 값 하나(1~4096바이트)를 저장한다. 마지막 LF 또는 CRLF 한 개는 허용한다. 예전 원문 환경 변수 `VOICE_SERVICE_TOKEN`, `CLOVA_CLIENT_ID`, `CLOVA_CLIENT_SECRET`를 쓰던 설치는 같은 값을 각 파일로 옮긴 후 해당 변수를 해제한다. 활성 백엔드의 원문 변수가 남아 있으면 설정 검사가 실패한다. Qwen과 Piper는 워커 토큰 파일 하나만 요구한다.

저장소 루트에서 아래 경로를 운영자가 준비한 경로로 바꾼다. 서비스 관리자로 실행할 때도 같은 작업 디렉터리와 경로를 지정한다. `--check-config`는 설정과 파일 접근을 검증하고 성공 시 0, 실패 시 0이 아닌 종료 코드를 반환한다. 이 단계에는 모델 로드·포트 바인딩·외부 합성이 없다.

```bash
export VOICE_SERVICE_TOKEN_FILE=.data/tts/worker-token
export CLOVA_CLIENT_ID_FILE=.data/tts/client-id
export CLOVA_CLIENT_SECRET_FILE=.data/tts/client-secret
python tools/voice_services/service_tts.py --check-config && python tools/voice_services/service_tts.py
```

#### 위임한 자동화에서 설정할 때

작업 지시에는 백엔드, 작업 디렉터리, 비밀 파일 경로, 바꿀 설정 이름만 전달한다. 자동화는 서비스 관리자의 최신 설정에서 위임받은 항목만 수정한다. 설정 파일이나 관리자가 버전 검사를 지원하면 처음 읽은 버전과 비교해 저장하고, 중간에 변경되었으면 최신값을 다시 읽어 적용한다. 기존 비밀 파일은 운영자가 관리한다. 워커는 기동 시 읽기만 하므로 파일 교체 후에는 재시작한다. 자동화도 같은 서비스 계정과 환경으로 `python tools/voice_services/service_tts.py --check-config`의 종료 코드를 확인한 뒤 기동하고 `GET /health`로 준비 상태를 확인한다. 외부 실행기가 워커를 시작할 때도 같은 `*_FILE` 환경 변수를 전달한다.

### 로컬 GPU에서 Qwen 사용하기

원격 추론용 워커는 지원되는 NVIDIA GPU와 CUDA 드라이버가 있는 호스트에 배치한다. 아래 예시는 Python 3.12와 공식 CUDA 12.8 wheel을 사용한다. 시스템 패키지 관리자로 SoX를 설치하고 `nvidia-smi`로 드라이버와 GPU를 확인한다. 패키지 설치 시 필요한 Python SoX 래퍼는 소스 배포를 사용한다. [Qwen 설치·API](https://github.com/QwenLM/Qwen3-TTS) · [PyTorch CUDA wheel](https://pytorch.org/get-started/previous-versions/)

```bash
python3.12 -m venv tools/voice_services/.venv
source tools/voice_services/.venv/bin/activate
python -m pip install --upgrade pip
python -m pip install --only-binary=:all: torch==2.10.0 torchaudio==2.10.0 --index-url https://download.pytorch.org/whl/cu128
python -m pip install --only-binary=:all: --no-binary=sox -r tools/voice_services/requirements-tts-local.txt
python -m pip check
python -c 'import torch; print(torch.cuda.is_available(), torch.version.cuda)'
export TTS_BACKEND=qwen
export VOICE_SERVICE_TOKEN_FILE=.data/tts/worker-token
python tools/voice_services/service_tts.py --check-config
python tools/voice_services/service_tts.py
```

첫 기동 시 모델·프로세서·음성 토크나이저의 구성과 safetensors 가중치를 동일한 공식 리비전에서 워커 계정의 캐시에 받는다. 워커 계정과 운영자만 캐시에 쓸 수 있게 한다. [고정한 공식 파일 목록](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice/tree/0c0e3051f131929182e2c023b9537f8b1c68adfe)

캐시 위치를 고정하려면 최초 다운로드 전에 `HF_HOME`을 설정한다. 가중치가 준비된 뒤 같은 캐시에서 `HF_HUB_OFFLINE=1`로 재기동해 오프라인 준비 상태를 확인할 수 있다. 워커는 시작할 때 GPU 0에 BF16과 eager attention으로 모델을 한 번 로드하고 준비가 끝나면 HTTP를 연다. `TTS_QWEN_SPEAKER`로 선택한 화자에게 한국어로 각 감정에 대응하는 고정 지시문을 전달한다. 모델이 반환한 샘플레이트를 사용해 mono PCM16 WAV로 변환한다. [공식 CustomVoice 모델 카드](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice)

기본 화자는 한국어가 모국어인 `Sohee`다. `Vivian`, `Serena`, `Uncle_Fu`, `Dylan`, `Eric`, `Ryan`, `Aiden`, `Ono_Anna`도 한국어로 합성한다. 화자를 바꿀 때는 워커를 재시작한다. 요청별로는 감정만 지정하며 같은 워커에 연결된 모든 봇이 같은 화자를 사용한다.

#### 한국어 캐릭터 만들기

원하는 음색과 말투를 설명하면 [VoiceDesign](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign/tree/5ecdb67327fd37bb2e042aab12ff7391903235d3)이 한국어 기준 대사를 읽는다. 캐릭터를 선택하면 워커가 시작할 때 [Base](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-Base/tree/fd4b254389122332181a7c3db7f27e918eec64e3)로 기준 음성과 대사를 분석한 뒤 새 문장마다 재사용한다. 두 모델의 고정 리비전 파일이 캐시에 있으면 `HF_HUB_OFFLINE=1`로 사용할 수 있다. 후보 생성 중에는 실행 중인 워커와 별도로 GPU 메모리를 사용한다.

CLI에서는 `python -I tools/voice_services/voice_character.py`의 표준 입력으로 UTF-8 JSON 객체 한 개를 보낸다. `id`는 매번 새로 생성한 UUID의 소문자 32자리 16진수다. `action=design`에는 `id, description, text, pitch, speed`가 필요하다. `action=adjust`에는 `id, source, pitch, speed`를 지정한다. `source`는 이전 ID다. 성공하면 종료 코드 0과 함께 스크립트 옆 `characters/<id>/`에 `profile.json`, `reference.wav`, `preview.wav`가 생긴다. 설명과 대사는 평문으로 보관하므로 개인정보를 넣지 않는다.

워커에는 `TTS_BACKEND=qwen-character`와 `TTS_QWEN_CHARACTER=<id>`를 지정한다. `--check-config`는 기준 음성을 검사한다. 모델 로드와 실제 발음은 기동 후 별도로 확인한다. 기본값인 `pitch=0, speed=1`에서는 가속 설치 시 PCM 스트리밍을 사용할 수 있다. 음높이 또는 속도를 보정하면 PATH의 SoX로 문장 전체를 처리한 뒤 WAV를 반환한다. 일반 Base는 기준 음성의 말투를 따르며 별도 감정 지시를 받지 않는다. 가속 모드에서 기쁨·슬픔·분노 지시는 실험적이며, 문장마다 음색과 억양이 달라질 수 있다.

#### 선택 설치 — CUDA 그래프와 스트리밍

이 버전의 워커와 Red를 함께 쓰면 첫 음성 조각부터 재생할 수 있다. 같은 1.7B 모델·화자·감정 지시를 사용한다. 워커는 SDPA와 CUDA 그래프를 사용하고 시작할 때 짧은 고정 입력으로 디코더를 준비한다. 일반 설치보다 시작 시간이 길고 GPU 메모리를 더 사용한다.

위의 Local 의존성 설치를 마친 뒤 워커 가상환경에서 [faster-qwen3-tts 0.3.2](https://pypi.org/project/faster-qwen3-tts/0.3.2/)를 추가한다. Qwen과 Transformers 버전 호환성을 위해 지정 버전을 유지한다.

```bash
python -m pip install --only-binary=:all: --no-deps faster-qwen3-tts==0.3.2
python -m pip check
touch tools/voice_services/qwen-fast.enabled
```

워커를 재시작하고 인증된 상태 확인과 합성 한 건으로 검증한다. 가속 패키지나 GPU가 호환되지 않아 시작에 실패하면 이 파일을 제거하고 재시작해 기본 WAV 모드로 돌아간다.

가속 설치에서 기존 클라이언트도 완성형 WAV 합성의 가속을 사용할 수 있다. 새 Red는 동일한 `POST /synthesize`에 `Accept: application/vnd.redvoice.pcm-v1`과 `Accept: audio/wav;q=0.9`를 순서대로 보낸다. 가속 워커는 두 헤더가 쉼표로 합쳐져도 PCM을 선택한다. 워커가 PCM으로 응답하면 24 kHz 모노 PCM16LE를 읽으면서 재생한다. 각 블록은 4바이트 빅엔디언 길이와 해당 바이트 수의 PCM으로 구성된다. 블록 길이는 2~65,536의 짝수이며 길이 0과 HTTP 본문 종료가 정상 완료를 나타낸다. 8 MiB·120초 한도는 유지한다. 연결이 일찍 끊기면 재생을 중지한다. 프록시를 거칠 때는 해당 경로의 응답 버퍼링을 꺼야 한다.

지원하지 않는 워커나 CLOVA가 `audio/wav`로 응답하면 같은 요청의 WAV를 재생한다. 오류가 발생해도 자동으로 재요청하지 않는다. 스트리밍은 첫 블록을 보낸 뒤 실패해도 HTTP 상태를 바꿀 수 없으므로 종료 표시까지 확인한다.

### 로컬 CPU에서 Piper Plus 사용하기

[watchpen의 Piper Plus](https://github.com/wacthpen/piper-plus)는 비상업용으로만 무료다. 상업적 사용에는 저작자의 사전 허가가 필요하며 응용·수정 시 저작자와 저장소 주소를 표시해야 한다. 모델과 공명표는 별도로 내려받는다. Windows 설치와 미리듣기는 [트레이 안내](WINDOWS.md)를 참고한다.

Python 3.12 가상환경에서 다음을 실행한다. 설치 대상 계정만 모델 폴더에 쓸 수 있도록 관리한다. 기존과 같은 방식으로 `VOICE_SERVICE_TOKEN_FILE`을 지정하고 빈 로컬 포트를 사용한다.

```bash
python -m pip install --only-binary=:all: -r tools/voice_services/requirements-tts-piper.txt
python -m pip check
python -I tools/voice_services/piper_plus.py --prepare
export TTS_BACKEND=piper
export TTS_PIPER_SPEAKER=nangdok
python -I tools/voice_services/service_tts.py --check-config && python -I tools/voice_services/service_tts.py
```

다운로드는 준비 명령에서만 수행한다. 워커는 시작할 때 로컬 파일을 검증하고 ONNX Runtime의 CPU 모드로 합성한다. 화자는 `nangdok`, `seungwoo`, `joyjjang`, `seungchul`, `소라`, `지우` 중에서 고른다. 기본·기쁨·슬픔·분노를 각각 무감정·기쁨·비탄·분노에 대응시킨다. 현재 응답은 22,050 Hz 모노 PCM16 WAV이며 Red는 전체를 받은 후 재생한다. 영어와 숫자는 글자 단위로 읽고 일부 기호는 생략한다. Qwen 장애 시 자동 전환 기능은 없다.

## 봇 연결과 HTTP 확인

같은 VM에서는 loopback을 쓴다. 원격 GPU 호스트를 사용할 때는 워커의 `VOICE_HOST`를 사설 VPN 주소로 설정하고 방화벽에서 봇 VM만 허용하거나, 워커를 loopback에 두고 TLS 역방향 프록시로 연결한다. 두 봇 각각에 같은 TTS 기본 URL과 워커용 토큰을 설정한다. STT 워커를 함께 쓴다면 별도 토큰을 지정한다. 프록시에서도 Authorization 헤더와 요청 본문 로깅을 끈다. CLOVA 선택 시 합성할 원문은 네이버로 전송되고 사용량에 따라 과금된다.

두 경로는 모두 `Authorization: Bearer <token>`을 요구한다. 준비 확인은 모델 합성이나 유료 호출 없이 HTTP 200과 `{"status":"ok"}`를 반환한다.

```bash
TTS_URL=http://127.0.0.1:8766
{ printf 'Authorization: Bearer '; tr -d '\r\n' < "$VOICE_SERVICE_TOKEN_FILE"; printf '\n'; } |
  curl --fail --silent --show-error -H @- "$TTS_URL/health"
```

`POST /synthesize`는 압축하지 않은 UTF-8 `application/json`을 받는다. `text`와 `tone`은 모두 필수다. 텍스트는 양끝 공백을 제거한 뒤 1~200자이고 JSON 전체 한도는 8 KiB다. CLOVA는 한국어 요청당 2,000자, 문장당 200자를 허용한다. 모든 백엔드에 같은 요청을 보낼 수 있도록 워커가 발화당 200자로 제한한다. [CLOVA Premium 요청·응답](https://api.ncloud-docs.com/docs/ai-naver-clovavoice-ttspremium) · [CLOVA 오류 코드](https://api.ncloud-docs.com/docs/ai-naver-clovavoice)

| `tone` | CLOVA `emotion` | Qwen 지시 |
| --- | --- | --- |
| `neutral` | 0 | 차분하고 자연스럽게 |
| `happy` | 2 | 밝고 기쁘게 |
| `sad` | 1 | 부드럽고 슬프게 |
| `angry` | 3 | 단호하고 화난 목소리로 |

아래 명령은 실제 합성을 한 건 요청한다. CLOVA로 실행하면 과금될 수 있다. 성공 시 `audio/wav`에 mono signed PCM16이 들어 있으며 CLOVA 샘플레이트는 24 kHz다. 모든 백엔드 모두 WAV 파일을 최대 8 MiB, 재생 길이를 최대 120초로 제한한다. 봇에서도 같은 수신·재생 한도를 사용한다. 합성 대기시간(기본 60초)에 네트워크 전송 여유를 더해 클라이언트의 HTTP 타임아웃을 설정하고, 재생에는 반환한 WAV 길이에 맞는 별도 시간을 허용한다.

```bash
{ printf 'Authorization: Bearer '; tr -d '\r\n' < "$VOICE_SERVICE_TOKEN_FILE"; printf '\n'; } |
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

## Linux 기존 Python 워커를 유료 호출 없이 검증하기

기본 워커 가상환경에서 다음 명령을 실행한다. HTTP 테스트는 loopback mock 공급자를 사용한다. 실제 Discord 통화, 네이버 유료 합성, 운영 GPU의 추론 지연과 감정별 청감은 배포 전 현장 검증 항목이다.

```bash
python -m unittest discover -s tools/voice_services/tests -p test_service_tts.py -v
```
