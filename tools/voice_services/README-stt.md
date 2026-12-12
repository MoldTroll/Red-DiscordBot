# 한국어 음성 전사 워커

Windows STT는 .NET 10 워커가 한 번에 한 화자의 WAV를 받고 같은 프로세스에서 whisper.cpp로 한국어를 전사합니다. Windows 설치·실행에는 Python이 필요 없습니다. [트레이 설치 및 관리](WINDOWS.md)와 [기존 Linux 워커](#기존-linux-워커)는 별도 절차입니다.

## Windows 설치와 로컬 모델

워커와 네이티브 어댑터는 설치 ZIP의 아키텍처를 사용합니다. Windows x64에서 CPU·CUDA·Vulkan, ARM64에서 CPU·CUDA를 선택할 수 있습니다. 기존 faster-whisper의 CTranslate2 모델 디렉터리는 그대로 사용할 수 없습니다. 한국어를 지원하는 **다국어 GGML 파일**을 준비하세요. 영어 전용 `.en` 모델은 시작 단계에서 거부됩니다.

STT ZIP에는 CPU에서 발화 구간을 감지하는 Silero VAD 모델도 들어 있습니다. 워커는 이를 시작할 때 한 번 열고, 발화가 없는 구간은 `{"text":""}`로 반환합니다. 독립 CLI도 어댑터와 같은 폴더의 `ggml-silero-v6.2.0.bin`을 사용합니다. 어댑터를 직접 빌드한 경우 아래 고정 파일을 같은 위치에 두고 SHA-256 `2aa269b785eeb53a82983a20501ddf7c1d9c48e33ab63a41391ac6c9f7fb6987`을 확인합니다. [whisper.cpp용 공식 Silero v6.2.0 GGML](https://huggingface.co/ggml-org/whisper-vad/resolve/9ffd54a1e1ee413ddf265af9913beaf518d1639b/ggml-silero-v6.2.0.bin) · [b5454의 지원 모델](https://github.com/ggml-org/whisper.cpp/blob/d1be6fde11ac6e0407606b4e42fe72d34add8037/models/download-vad-model.sh#L33)

공식 b5454 Windows ARM64 CPU·CUDA ZIP은 **ARMv8.7-A 명령어를 지원하는 CPU**가 필요합니다. 두 배포본 모두 호스트 코드를 `-march=armv8.7-a`로 빌드합니다. [b5454 CPU 설정](https://github.com/ggml-org/whisper.cpp/blob/d1be6fde11ac6e0407606b4e42fe72d34add8037/cmake/arm64-windows-llvm.cmake#L12) · [같은 설정을 사용하는 CUDA 도구 모음](https://github.com/ggml-org/whisper.cpp/blob/d1be6fde11ac6e0407606b4e42fe72d34add8037/cmake/arm64-windows-llvm-cuda.cmake#L1)

CPU·CUDA는 아래에서 **대상에 맞는 ZIP 하나와 다국어 모델 하나**를 받습니다. Vulkan은 다국어 모델을 받고 [런타임을 직접 빌드](#radeon-vulkan-런타임)합니다. 어댑터의 C API 기준은 whisper.cpp `b5454`의 커밋 `d1be6fde11ac6e0407606b4e42fe72d34add8037`입니다. 다른 버전으로 교체할 때는 어댑터 ABI와 드라이버를 다시 검증해야 합니다. [b5454 공식 자산 및 해시](https://api.github.com/repos/ggml-org/whisper.cpp/releases/tags/b5454)

| 대상 | 공식 다운로드 | SHA-256 |
| --- | --- | --- |
| SparkCUDA · ARM64 | [whisper-bin-win-cuda-13.4-arm64.zip](https://github.com/ggml-org/whisper.cpp/releases/download/b5454/whisper-bin-win-cuda-13.4-arm64.zip) | `6184ae8887d38ea9add68e883b9c846e7bf562ba1bf619ffc7ee9f8ec7e1699c` |
| CPU · ARM64 | [whisper-bin-win-cpu-arm64.zip](https://github.com/ggml-org/whisper.cpp/releases/download/b5454/whisper-bin-win-cpu-arm64.zip) | `28c37e7b598c3d9bbfef94f3bd67f2ee6f12b7c86f3da5edcf5e4308d615ff6d` |
| CPU · x64 | [whisper-bin-x64.zip](https://github.com/ggml-org/whisper.cpp/releases/download/b5454/whisper-bin-x64.zip) | `6ba69e3482d7826214f90a6a9c84ca07782aec1e1d0c6a7c30c994fd5d816ccb` |
| CUDA · x64 | [whisper-bin-win-cuda-12.4.0-x64.zip](https://github.com/ggml-org/whisper.cpp/releases/download/b5454/whisper-bin-win-cuda-12.4.0-x64.zip) | `afef0b881c500958921c3f5523b50e59ee2ec9b6f5cbd25b324c51ed308a957a` |
| 공통 · 다국어 tiny | [ggml-tiny.bin](https://huggingface.co/ggerganov/whisper.cpp/resolve/5359861c739e955e79d9a303bcbc70fb988958b1/ggml-tiny.bin) | `be07e048e1e599ad46341c8d2a135645097a538221678b7acdd1b1919c6e1b21` |
| 공통 · 다국어 small | [ggml-small.bin](https://huggingface.co/ggerganov/whisper.cpp/resolve/5359861c739e955e79d9a303bcbc70fb988958b1/ggml-small.bin) | `1be3a9b2063867b937e64e2ec7483364a79917e157fa98c5d94b5c1fffea987b` |

설치 전에 두 파일 모두 `Get-FileHash -Algorithm SHA256` 결과를 위 표와 대조합니다. 일치하는 ZIP을 **빈 전용 디렉터리**에 풀고 `Release` 폴더를 그대로 유지하세요. 모델 파일과 DLL 폴더는 배포 담당자만 수정할 수 있도록 권한을 설정합니다. x64 CPU는 명령어 집합별 `ggml-cpu-*.dll`, ARM64는 `ggml-cpu.dll`와 `libomp140.aarch64.dll`을 사용합니다. CUDA 13.4 ZIP에는 `ggml-cuda.dll`, cuBLAS 13, cuBLASLt 13, CUDA Runtime 13이 함께 들어 있습니다. 워커는 별도의 whisper-server를 기동하지 않습니다.

Spark용 다운로드를 확인하고 푸는 PowerShell 예제입니다. 어댑터는 고정 커밋의 구조체를 값으로 전달하므로, DLL의 버전 문자열이 같아도 릴리스 ZIP의 해시를 확인해야 합니다.

```powershell
$zip = '.\whisper-bin-win-cuda-13.4-arm64.zip'
$model = '.\ggml-tiny.bin'
if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne '6184ae8887d38ea9add68e883b9c846e7bf562ba1bf619ffc7ee9f8ec7e1699c') { throw 'Runtime ZIP hash mismatch' }
if ((Get-FileHash -LiteralPath $model -Algorithm SHA256).Hash -ne 'be07e048e1e599ad46341c8d2a135645097a538221678b7acdd1b1919c6e1b21') { throw 'Model hash mismatch' }
if (Test-Path -LiteralPath '../example-runtime') { throw 'Choose a new runtime directory' }
Expand-Archive -LiteralPath $zip -DestinationPath '../example-runtime'
```

워커 아키텍처와 일치하는 Microsoft Visual C++ v14 재배포 가능 패키지를 설치합니다. RTX Spark의 Windows ARM64 CUDA 13.4 드라이버는 **616.41 이상**이 필요합니다. 대상에서 `nvidia-smi`로 버전을 확인하세요. [Microsoft 재배포 가능 패키지](https://learn.microsoft.com/en-us/cpp/windows/latest-supported-vc-redist) · [NVIDIA CUDA 13.4 릴리스 노트](https://docs.nvidia.com/cuda/archive/13.4.3/pdf/CUDA_Toolkit_Release_Notes.pdf#page=9)

## 인증과 실행

설치한 `RedVoiceSTT` 폴더에서 트레이를 통하지 않고 실행하는 예제입니다. 아래의 상대 경로는 예시입니다. 트레이로 실행할 때는 같은 항목을 [설정 창이나 CLI·MCP](WINDOWS.md)에서 지정합니다. 두 방식을 같은 포트에서 동시에 실행할 수 없습니다.

```powershell
$env:VOICE_SERVICE_TOKEN_FILE = (Resolve-Path ../example-secrets/stt-token).Path
$env:VOICE_SERVICE_TOKEN = $null
$env:STT_BACKEND = 'whisper.cpp'
$env:STT_DEVICE = 'cpu'
$env:STT_MODEL = (Resolve-Path ../example-models/ggml-tiny.bin).Path
$env:STT_WHISPER_CPP_DIR = (Resolve-Path ../example-runtime/Release).Path
$env:STT_WHISPER_CPP_BRIDGE = (Resolve-Path ./RedVoiceWhisper.dll).Path
./desktop/worker/RedVoice.Worker.exe STT
```

배포 담당자가 STT 전용 토큰 파일을 작업 트리 밖에 준비하고 워커와 호출자에게 각 환경에서 읽을 수 있는 **파일 경로**를 전달합니다. 파일 접근 권한은 배포 담당자와 해당 서비스 계정으로 한정하세요.

| 환경 변수 | 기본값 | 용도 |
| --- | --- | --- |
| `VOICE_SERVICE_TOKEN_FILE` | 필수 | 공백 없는 출력 가능한 ASCII 토큰 한 줄. BOM 없이 최대 8183바이트이며 끝의 LF 또는 CRLF 한 번을 허용합니다. |
| `VOICE_HOST` | `127.0.0.1` | 워커가 수신할 주소 |
| `VOICE_PORT` | `8765` | STT 전용 TCP 포트 |
| `STT_BACKEND` | `whisper.cpp` | Windows용 워커가 지원하는 엔진 |
| `STT_MODEL` | 필수 | 로컬 다국어 GGML 모델 파일 |
| `STT_WHISPER_CPP_DIR` | 필수 | 공식 ZIP의 `Release` 또는 직접 빌드한 Vulkan DLL 전용 디렉터리 |
| `STT_WHISPER_CPP_BRIDGE` | 필수 | 같은 아키텍처의 RedVoiceWhisper 어댑터 DLL 절대 경로. 트레이가 자동 지정 |
| `STT_DEVICE` | `cpu` | `cpu`, `cuda` 또는 Windows x64 whisper.cpp 전용 `vulkan` |
| `STT_CPU_THREADS` | `2` | 추론 작업당 CPU 스레드 수 |
| `STT_MAX_CONCURRENCY` | `1` | 업로드·대기·추론을 포함해 수락할 요청 수, 1~64 |
| `STT_MAX_SECONDS` | `30` | 한 요청의 최대 오디오 길이, 1~120초 |

원문을 담은 기존 `VOICE_SERVICE_TOKEN` 환경 변수는 해제하세요. 원문과 파일을 함께 설정하면 시작을 거부합니다.

워커는 시작할 때 파일을 읽고 설정 원본에 쓰지 않습니다. 토큰을 교체할 때는 읽기 권한을 유지한 새 파일을 준비해 같은 파일시스템에서 원자적으로 교체하고 워커와 호출자를 함께 갱신·재시작하세요. 배포 설정의 동시 편집은 관리 도구에서 최신 버전을 다시 읽고 자신이 담당한 키만 바꿉니다. 버전 충돌이 발생하면 다른 사람의 변경을 보존한 뒤 다시 적용합니다.

워커는 VAD와 다국어 모델을 열고 디코더의 시작 점검이 끝난 뒤 포트를 엽니다. whisper.cpp CUDA 프로필은 요청한 장치에서 모델 가중치 할당과 백엔드 선택을 확인하고 워밍업합니다. 원격 연결에는 사설 VPN 또는 loopback 워커 앞단의 HTTPS 리버스 프록시를 사용합니다. 방화벽은 호출자의 접근만 허용하고 프록시에서도 인증 헤더와 요청·응답 본문 기록을 끕니다.

두 봇이 한 워커를 공유할 때는 `STT_MAX_CONCURRENCY=2`로 설정하면 두 발화를 모두 수락하고 한 모델에서 차례로 처리합니다. 슬롯이 가득 차면 `503` 및 `Retry-After`를 반환합니다. 발화 대기 중 연결을 끊으면 대기 요청을 취소합니다. 이미 시작한 추론은 완료 후 슬롯을 반환합니다.

### Radeon Vulkan 런타임

Windows x64에서 `vulkaninfo --summary`로 드라이버와 장치를 확인합니다. 장치가 여러 개이면 whisper.cpp가 열거한 첫 번째 Vulkan 장치(`Vulkan0`)를 사용합니다. GPU에 모델 가중치를 할당하고 해당 백엔드로 워밍업까지 성공해야 포트가 열립니다. CPU로 자동 전환하지 않습니다. 음성 감지에는 CPU를 사용합니다.

b5454 Windows x64 Vulkan 런타임은 직접 빌드해야 합니다. Visual Studio C++ x64 개발자 PowerShell에서 Git, CMake, Ninja, Incredibuild, Vulkan SDK(`glslc`)를 준비하세요. 아래 명령은 배포할 PC에서 이 저장소 루트를 기준으로 실행합니다. 소스가 있는 빌드 폴더를 재사용하지 마세요. CMake의 컴파일러 점검과 빌드 모두 IBConsole을 거칩니다.

```powershell
. ./tools/voice_services/windows/Invoke-VoiceBuild.ps1
$work = [IO.Directory]::CreateTempSubdirectory('redvoice-vulkan-')
Push-Location $work.FullName
try {
    git clone --depth 1 --branch b5454 https://github.com/ggml-org/whisper.cpp.git src
    if ($LASTEXITCODE -ne 0 -or (git -C src rev-parse HEAD) -ne 'd1be6fde11ac6e0407606b4e42fe72d34add8037') { throw 'Unexpected source' }
    $cmake = Get-VoiceCMake
    Invoke-VoiceBuild $cmake @('-S','src','-B','build','-G','Ninja','-DCMAKE_BUILD_TYPE=Release',
        '-DGGML_VULKAN=ON','-DBUILD_SHARED_LIBS=ON','-DGGML_NATIVE=ON','-DWHISPER_BUILD_TESTS=OFF',
        '-DWHISPER_BUILD_SERVER=OFF','-DWHISPER_BUILD_EXAMPLES=ON','-DCMAKE_C_FLAGS=/utf-8','-DCMAKE_CXX_FLAGS=/utf-8')
    Invoke-VoiceBuild $cmake @('--build','build','--target','whisper-cli','--parallel','4')
    Write-Output (Resolve-Path ./build/bin).Path
} finally { Pop-Location }
```

`build/bin`에서 `whisper.dll`, `ggml.dll`, `ggml-base.dll`, `ggml-cpu.dll`, `ggml-vulkan.dll`을 빈 전용 폴더에 복사합니다. 다른 빌드의 DLL을 섞지 마세요. 빌드한 파일의 SHA-256을 기록하고 폴더 쓰기 권한을 제한하세요. 버전과 커밋 검사는 DLL의 출처를 보증하지 않습니다. 모델 해시를 위 표와 대조합니다.

`STT_DEVICE=vulkan`으로 지정하고 `STT_WHISPER_CPP_DIR`에 위 DLL 전용 폴더를 지정합니다. 모델에는 같은 다국어 GGML 파일을 사용합니다. 워커와 어댑터는 x64 설치본을 사용합니다.

## HTTP 계약과 점검

모든 엔드포인트가 Bearer 인증을 요구합니다. 클라이언트는 토큰 파일에서 읽은 값 앞에 `Bearer `를 붙여 `Authorization` 헤더로 보냅니다.

| 요청 | 성공 응답 |
| --- | --- |
| `GET /health` | `200` 및 `{"status":"ok","transcription":"redvoice-v2"}` |
| `POST /v2/transcribe` | `Content-Type: application/vnd.redvoice.wav-v2`로 16 kHz 모노 signed 16-bit little-endian PCM WAV 전체를 보내면 `200` 및 `{"text":"…"}`. 무음은 `{"text":""}`입니다. |
| `POST /transcribe` | 기존 `audio/wav` 요청용입니다. 응답은 동일하며 어떤 헤더를 보내도 원문을 기록하지 않습니다. |

새 경로에서 `X-RedVoice-Record`를 생략하거나 `0`으로 보내면 기록하지 않습니다. 화자가 기록에 따로 동의한 발화에만 `1`을 보냅니다. 중복 헤더나 다른 값은 `400`으로 거부합니다. `1`도 [Windows 임시 기록](WINDOWS.md)이 켜져 있을 때만 유효합니다. HTTP로 기록 구간을 시작할 수는 없습니다. 워커는 화자를 알 수 없어 인증된 봇의 판단을 신뢰합니다. 동의한 발화만 전송하는 봇에만 토큰을 부여하세요.

### 구버전에서 전환하기

이전 Windows 가상환경 및 설정 파일은 보존하고 [새 설치 절차](WINDOWS.md)에 따라 빈 폴더에서 시작하세요. 기존 `STT_COMPUTE_TYPE`과 `STT_ALTERNATE_MODEL`은 사용하지 않습니다. 장치, GGML 모델과 DLL 폴더를 함께 확인하세요.

1. 모든 봇의 음성 세션을 종료하고 공용 전사 기록을 중지합니다. STT 워커를 먼저 업데이트하고 재시작합니다. 여러 워커를 연결했다면 모두 교체합니다.
2. 인증된 `GET /health` 응답에 `"transcription":"redvoice-v2"`가 있는지 확인합니다. 프록시는 이 응답을 캐시하지 않고 새 경로, 미디어 유형, 동의 헤더를 원래대로 전달해야 합니다.
3. 음성 세션을 시작하는 봇도 모두 업데이트합니다. 구형 봇에는 개인별 음성 전송 차단이 없습니다. 새 봇은 연결 시점과 발화마다 호환성을 확인합니다. 실패하면 오디오를 보내지 않습니다. 확인 직후 워커가 바뀌어도 구버전은 새 경로와 미디어 유형을 처리할 수 없습니다. 봇은 기존 경로로 재시도하지 않습니다.
4. 버전을 되돌릴 때는 먼저 모든 음성 세션과 기록을 중지합니다. 워커와 봇 모두 개인 동의 기능을 지원할 때까지 음성 대화를 재개하지 마세요.

### 전사 요청과 오류

겹쳐 말하는 화자는 수집 단계에서 사용자별 스트림으로 나눠 요청합니다. 같은 화자의 구간은 최대 길이 전에 발화 경계에서 나누고 호출 측에서 순서를 보존합니다. `400`은 잘못된 WAV, `401`은 인증 실패, `408`은 업로드 30초 초과, `413`은 크기·길이 초과, `415`는 지원하지 않는 미디어 형식·압축을 뜻합니다. 전체 본문 한도는 `32,000 × STT_MAX_SECONDS + 65,536`바이트입니다. 추론 실패는 `500`입니다. `503`을 재시도하는 클라이언트는 `Retry-After` 이후에도 유효한 발화만 다시 보냅니다.

### 한국어와 비발화 검사

저장소 루트의 PowerShell 7에서 실행합니다. 모의 전사만 검사할 때는 환경 변수 지정 단계를 생략합니다. 실제 워커를 점검할 때는 테스트용 인증 파일과 예상 단어가 있는 16 kHz 모노 PCM16 합성 WAV를 준비합니다. 4초짜리 비발화 신호 다섯 개와 음량을 낮춘 한국어 발화 두 건을 전송합니다. 모든 요청은 기록을 거부하며 성공 여부만 표시합니다.

```powershell
. ./tools/voice_services/windows/Invoke-VoiceBuild.ps1
$checks = 'tools/voice_services/windows/tests/worker'
Invoke-VoiceBuild dotnet.exe @('build', "$checks/WorkerChecks.csproj", '-c', 'Release',
    '--disable-build-servers', '-p:UseSharedCompilation=false')
$env:VOICE_SERVICE_TOKEN_FILE = (Resolve-Path ../example-secrets/stt-token).Path
$env:REDVOICE_CHECK_VAD = '1'
$env:REDVOICE_CHECK_URL = 'http://127.0.0.1:8765'
$env:REDVOICE_CHECK_WAV = (Resolve-Path ./sample-ko.wav).Path
$env:REDVOICE_CHECK_WORD = '오늘'
dotnet "$checks/bin/Release/net10.0-windows/WorkerChecks.dll"
```

설치 ZIP까지 확인하려면 PowerShell 7.4 이상에서 다음 검사를 실행합니다. 임시 설치 폴더와 별도 토큰으로 설정 덮어쓰기 방지, 백그라운드 시작, 발화별 동의, 재시작과 종료를 확인합니다. 합성 발화만 사용하고 이번 검사에서 생성한 진단 파일을 삭제합니다.

```powershell
./tools/voice_services/windows/tests/Smoke-Tray.ps1 -SttZip ./dist/voice-winui/RedVoiceSTT.zip -Device cpu `
    -Runtime ../example-runtime/Release -Model ../example-models/ggml-tiny.bin
```

[구현과 검증 기록](https://github.com/MoldTroll/Red-DiscordBot/blob/V3/develop/docs/voicechat/stt/IMPLEMENTATION.md) · [남은 운영 검증](https://github.com/MoldTroll/Red-DiscordBot/blob/V3/develop/docs/voicechat/stt/TODO.md)

## 기존 Linux 워커

Linux x86-64에서 기존 독립 `service_stt.py`를 계속 운영할 때만 다음 절차를 사용합니다. 이 경로는 Python 3.11 및 faster-whisper에 의존하며 Windows 설치 ZIP에 포함되지 않습니다.

한국어를 지원하는 다국어 CTranslate2 Whisper 모델의 배포 디렉터리 전체를 준비합니다. 워커는 `model.bin`, `config.json`, `tokenizer.json`을 확인하고 로컬 파일만 읽습니다. 어휘 파일과 `preprocessor_config.json` 등 모델이 제공하는 부속 파일도 보존하세요. 영어 전용 모델이면 시작 단계에서 중단합니다. [faster-whisper 모델 로딩](https://github.com/SYSTRAN/faster-whisper/blob/v1.2.1/faster_whisper/transcribe.py#L637-L699)

```bash
python3.11 -m venv .venv-stt
.venv-stt/bin/python -m pip install --only-binary=:all: -r tools/voice_services/requirements-stt.txt
.venv-stt/bin/python -m pip check
export VOICE_SERVICE_TOKEN_FILE=../example-secrets/stt-token
export STT_MODEL=../example-models/multilingual-whisper
.venv-stt/bin/python tools/voice_services/service_stt.py
```

기본 엔진은 `faster-whisper`입니다. CPU는 기본 `STT_COMPUTE_TYPE=int8`, CUDA는 기본 `float16`을 사용합니다. 워커 시작 시 한국어 지원 및 VAD와 디코더를 점검합니다. 동시성 수만큼 모델 작업을 병렬 실행할 수 있어 메모리 여유가 필요합니다. 독립 회귀 검사는 저장소 루트에서 `.venv-stt/bin/python -m unittest discover -s tools/voice_services -p test_service_stt.py`로 실행합니다.
