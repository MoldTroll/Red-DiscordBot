# Windows 음성 워커 트레이

STT(음성 인식)와 TTS(음성 합성)는 각각 별도 EXE, Python 가상환경, 서비스 토큰을 사용합니다. 추론용 Windows PC에 필요한 역할만 설치합니다. 두 역할을 같은 PC에서 실행할 수 있습니다. Red가 실행되는 Linux VM에는 이 트레이를 설치할 필요가 없습니다.

## 빌드와 배포 파일

Windows 10 또는 Windows Server 2016 이상의 대화형 데스크톱과 .NET Framework 4.8 이상이 필요합니다. 트레이 빌드는 Windows에 있는 C# 컴파일러를 사용합니다. Python 패키지, 모델, GPU, 클라우드 계정 없이 빌드할 수 있습니다. [Windows용 .NET Framework 설치 안내](https://learn.microsoft.com/en-us/dotnet/framework/install/on-windows-and-server)

저장소 루트에서 PowerShell로 실행합니다.

```powershell
.\tools\voice_services\windows\Build-VoiceTray.ps1
```

| 역할 | 배포용 ZIP | 빌드된 EXE |
| --- | --- | --- |
| STT | `dist/voice-windows/RedVoiceSTT.zip` | `dist/voice-windows/RedVoiceSTT/RedVoiceSTT.exe` |
| TTS | `dist/voice-windows/RedVoiceTTS.zip` | `dist/voice-windows/RedVoiceTTS/RedVoiceTTS.exe` |

한 역할만 만들려면 `-Role STT` 또는 `-Role TTS`를 지정합니다. 완성된 워커 소스가 다른 체크아웃에 있다면 해당 `tools/voice_services` 경로를 `-WorkerSource`로 지정합니다. 트레이만 들어 있는 브랜치에서 빌드한 ZIP으로 설치할 때도 같은 옵션으로 워커 파일을 제공할 수 있습니다. 병합 전 워커 소스는 역할별 PR에서 받을 수 있습니다. [STT 워커 PR](https://github.com/MoldTroll/Red-DiscordBot/pull/9) · [TTS 워커 PR](https://github.com/MoldTroll/Red-DiscordBot/pull/8)

## 역할별 설치

64비트 Windows용 Python과 해당 역할의 ZIP을 준비합니다. 워커와 requirements 파일은 같은 리비전에서 가져옵니다. STT는 `service_stt.py`와 `requirements-stt.txt`, TTS는 `service_tts.py`와 `requirements-tts.txt`를 사용합니다. 로컬 TTS에는 `requirements-tts-local.txt`도 필요합니다. 모델 파일, 지원 화자, 백엔드별 환경 변수는 역할별 워커 문서를 참고하세요. [STT 설치 및 모델 구성](README-stt.md) · [TTS 설치 및 백엔드 구성](README-tts.md)

ZIP을 풀고 `Install-VoiceTray.ps1`이 있는 디렉터리에서 실행합니다. 아래 예시는 워커 파일이 포함된 ZIP을 사용자 계정에 설치합니다. 런처 전용 ZIP이라면 저장소의 `tools/voice_services`를 가리키는 `-WorkerSource`를 추가합니다.

```powershell
# RedVoiceSTT.zip
.\Install-VoiceTray.ps1 -Destination "$env:LOCALAPPDATA\RedVoice\STT" -Profile CPU

# RedVoiceTTS.zip
.\Install-VoiceTray.ps1 -Destination "$env:LOCALAPPDATA\RedVoice\TTS" -Profile CLOVA
```

| 프로필 | 준비 사항 |
| --- | --- |
| STT `CPU` | 한국어를 지원하는 로컬 CTranslate2 Whisper 모델을 준비합니다. `STT_MODEL`에 `model.bin`, `config.json`, `tokenizer.json`이 들어 있는 폴더를 지정합니다. |
| STT `CUDA` | CTranslate2 4.9.1 Windows x64 wheel을 GPU에서 실행하려면 호환 NVIDIA 드라이버, CUDA 12.8의 cuBLAS 12, x64 Visual C++ 런타임이 필요합니다. cuBLAS DLL을 워커의 `PATH`에서 찾을 수 있어야 합니다. 모델 형식은 CPU와 같습니다. [고정된 wheel의 GPU 요구 사항](README-stt.md) |
| TTS `CLOVA` | 워커를 시작하는 세션에서 `CLOVA_CLIENT_ID_FILE`과 `CLOVA_CLIENT_SECRET_FILE`에 각 자격 증명 파일의 경로를 지정합니다. `CLOVA_SPEAKER`로 화자를 선택할 수 있습니다. 합성 요청에는 제공자의 요금이 적용될 수 있습니다. |
| TTS `Local` | 워커 문서에 맞는 CUDA용 PyTorch·torchaudio wheel과 Qwen3-TTS 의존성을 준비합니다. SoX는 워커의 `PATH`에 있어야 합니다. 최초 기동 시 모델을 받으므로 오프라인 운용에는 준비된 Hugging Face 캐시가 필요합니다. |

`-Python`으로 설치에 사용할 `python.exe`를 선택할 수 있습니다. 오프라인 설치에는 해당 Python 버전과 Windows 아키텍처에 맞는 wheel 및 모든 전이 의존성을 한 폴더에 모아 `-Wheelhouse`로 지정합니다. 설치 도중 실패하면 같은 명령으로 재시도할 수 있습니다. 이미 설치한 역할을 업그레이드하려면 새 폴더에 설치한 후 기존 트레이를 종료하고 새 EXE를 시작합니다.

**로컬 TTS**는 CUDA 지원 PyTorch와 SoX를 준비한 환경에서 실행합니다. 워커 문서의 Windows 절차로 최종 설치 위치의 `.venv`를 먼저 구성한 경우, 아래 명령으로 GPU 인식을 확인한 뒤 설치를 마칩니다. `-UseExistingVenv`는 그 위치의 준비된 패키지를 오프라인으로 검증합니다. CUDA wheel, Python SoX 래퍼를 포함한 모든 의존성을 wheelhouse로 제공할 때는 일반 설치에 `-Profile Local -Wheelhouse <경로>`를 지정할 수 있습니다.

```powershell
$destination = "$env:LOCALAPPDATA\RedVoice\TTS-Local"
# 워커 문서의 GPU 환경을 $destination\.venv 에 준비한 뒤 실행
& "$destination\.venv\Scripts\python.exe" -c "import torch; print(torch.cuda.is_available(), torch.version.cuda)"
sox --version
.\Install-VoiceTray.ps1 -Destination $destination -Profile Local -UseExistingVenv
```

설치 프로필은 EXE 옆 `voice-profile.txt`에 기록됩니다. CPU/CUDA는 `STT_DEVICE=cpu/cuda`, CLOVA/Local은 `TTS_BACKEND=clova/qwen`으로 전달됩니다. 트레이를 실행한 셸에서 같은 변수를 지정하면 그 값이 우선합니다.

## 실행과 인증

STT와 TTS는 각자 다른 Bearer 토큰을 사용합니다. 워커 계정만 읽을 수 있는 폴더에 ASCII 텍스트 파일로 준비하고 봇의 해당 역할에도 같은 값을 구성합니다. 각 파일에는 공백 없는 출력 가능 ASCII 값 하나를 넣습니다. 파일 경로를 사용할 때는 원문 환경 변수를 해제합니다. STT는 기존 `VOICE_SERVICE_TOKEN` 단독 설정도 지원합니다. CLOVA용 파일은 TTS 워커만 읽습니다. 기본 주소는 loopback이며 기본 포트는 STT `8765`, TTS `8766`입니다.

역할별로 별도의 PowerShell 창에서 실행합니다. 아래 폴더와 모델 이름은 예시입니다.

```powershell
# STT 창
$env:VOICE_SERVICE_TOKEN = $null
$env:STT_MODEL = (Resolve-Path .\models\faster-whisper-small).Path
$env:VOICE_SERVICE_TOKEN_FILE = (Resolve-Path .\secrets\stt-token).Path
Start-Process "$env:LOCALAPPDATA\RedVoice\STT\RedVoiceSTT.exe"
```

```powershell
# TTS 창, CLOVA 프로필
$env:VOICE_SERVICE_TOKEN = $null
$env:CLOVA_CLIENT_ID = $null
$env:CLOVA_CLIENT_SECRET = $null
$env:VOICE_SERVICE_TOKEN_FILE = (Resolve-Path .\secrets\tts-token).Path
$env:CLOVA_CLIENT_ID_FILE = (Resolve-Path .\secrets\clova-id).Path
$env:CLOVA_CLIENT_SECRET_FILE = (Resolve-Path .\secrets\clova-secret).Path
Start-Process "$env:LOCALAPPDATA\RedVoice\TTS\RedVoiceTTS.exe"
```

다른 호스트에서 접근할 때는 실행 **전**에 `VOICE_HOST`를 Windows PC의 사설 VPN 인터페이스 IP로 지정하고, 접근을 허용할 봇 호스트로 방화벽 범위를 제한합니다. TLS 역방향 프록시를 사용하는 경우에는 워커를 loopback에 바인딩하고 봇에서 HTTPS 프록시 주소로 연결합니다. `VOICE_PORT`를 바꾸면 봇에서 사용하는 URL의 포트도 함께 바꿉니다. 트레이는 로그인한 Windows 사용자의 알림 영역에서 실행됩니다. 시작프로그램, 방화벽, 서비스 등록은 설치 과정에 포함되지 않습니다.

## 운영

트레이 메뉴에서 상태를 보고 워커를 시작·중지·재시작하거나 트레이를 종료할 수 있습니다. 실행 중인 워커의 인증된 `GET /health`가 HTTP 200을 반환하면 준비 상태로 표시됩니다. 트레이 메뉴에서 재시작한 워커는 트레이를 처음 실행할 때의 환경을 상속합니다. 비밀 파일은 워커 시작 때마다 다시 읽습니다. 파일 내용만 교체한 경우에는 워커 재시작으로 반영됩니다. 파일 경로나 환경 변수 자체를 바꾼 경우 트레이를 종료하고 새 환경에서 EXE를 다시 실행합니다.

위임받은 자동화도 같은 설치 스크립트와 EXE를 사용합니다. 사람이 트레이 메뉴를 누를 때와 같은 처리 경로를 사용하며 실행 중인 사용자의 Windows 세션에서 명령을 보냅니다. 동시 설치는 디렉터리별 잠금으로 보호하고 설치된 EXE의 덮어쓰기를 거부합니다. 스크립트에서는 명령 종료를 기다려 코드를 읽습니다.

```powershell
$tray = "$env:LOCALAPPDATA\RedVoice\STT\RedVoiceSTT.exe"
(Start-Process -FilePath $tray -ArgumentList '--status' -Wait -PassThru).ExitCode
```

`--status`는 준비되면 0, 그 외에는 1을 반환합니다. 표준 출력을 캡처하면 트레이 메뉴와 같은 상태 설명을 읽을 수 있습니다. `--start`, `--stop`, `--restart`, `--exit`도 같은 역할의 트레이를 제어합니다. `--start`와 `--restart`는 프로세스 생성에 성공하면 0, 비밀 파일 누락이나 포트 충돌 등으로 시작에 실패하면 1을 반환합니다. 모델 로딩과 HTTP 준비 완료는 `--status`로 확인합니다. 작업 도중 중지하거나 종료하면 해당 워커가 처리하던 요청도 중단됩니다. 다른 역할의 트레이는 계속 동작합니다.

준비 상태가 되지 않으면 토큰, 설치 경로의 `.venv\Scripts\python.exe` 및 역할별 워커 파일, 포트 충돌, 선택한 모델·백엔드 설정 순서로 확인합니다. 트레이는 워커의 표준 출력과 표준 오류를 저장하지 않습니다. 상태와 오류 분류를 보고 문제를 구분할 수 있습니다.

## 모델 없는 실행 확인

저장소 루트에서 두 EXE를 빌드한 뒤 아래 명령을 실행합니다. 테스트는 임시 설치 디렉터리와 loopback 포트에서 표준 라이브러리 기반 HTTP 대역을 구동합니다.

```powershell
python tools/voice_services/windows/tests/smoke_tray.py --build-dir dist/voice-windows
```

이 검사는 Windows EXE와 자식 프로세스의 수명, 상태 확인 및 제어를 검증합니다. 실제 Discord 통화, 모델 인식·합성 품질, GPU 처리량, CLOVA 계정 연동은 별도로 확인해야 합니다.
