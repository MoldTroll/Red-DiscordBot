# Windows 음성 워커 트레이

STT(음성 인식)와 TTS(음성 합성)는 각각 별도 EXE, Python 가상환경, 서비스 토큰을 사용합니다. 추론용 Windows PC에 필요한 역할만 설치합니다. 두 역할을 같은 PC에서 실행할 수 있습니다. Red가 실행되는 Linux VM에는 이 트레이를 설치할 필요가 없습니다.

## WinUI 3 설정 창과 알림 영역

Windows 10 빌드 19041 이상 또는 해당 빌드 이상의 Windows Server 데스크톱에서 사용합니다. 빌드 PC에는 .NET 10 SDK가 필요합니다. 저장소 루트에서 실행하면 .NET과 Windows App SDK 런타임을 포함한 x64 ZIP 두 개가 생성됩니다.

```powershell
.\tools\voice_services\windows\Build-VoiceTray.ps1 -WinUI
```
- `dist/voice-winui/RedVoiceSTT.zip`에 음성 인식용 마이크 아이콘과 설정 창이 들어 있습니다.
- `dist/voice-winui/RedVoiceTTS.zip`에 음성 합성용 스피커 아이콘과 설정 창이 들어 있습니다.

필요한 ZIP만 풀고 아래 **역할별 설치** 절차를 따릅니다. 로컬 GPU 합성에는 `Local` 프로필의 CUDA·SoX 준비가 필요합니다. ARM64용 빌드는 `-Architecture arm64`를 지정하고 whisper.cpp용 STT는 `-Role STT -WithWhisperCpp`를 추가합니다. 아키텍처별 산출물을 보관하려면 서로 다른 `-OutputDirectory`를 지정합니다.

설치기가 출력한 `desktop/RedVoiceSTT.exe` 또는 `desktop/RedVoiceTTS.exe`를 엽니다. EXE와 같은 폴더의 파일이 모두 필요합니다.

0.1.0 설정 창에는 메뉴 버튼과 창 제목이 한 줄에 있습니다. 왼쪽 위 메뉴 버튼을 누르면 탐색 메뉴가 접히거나 펼쳐집니다.

1. 제목 표시줄 왼쪽의 메뉴 버튼으로 탐색 메뉴와 서비스 제어 버튼을 접거나 펼칩니다. **음성 인식**에서 모델, 연산 장치, 정밀도를 선택합니다. **음성 합성**에서는 설치 프로필에 따라 Qwen3-TTS, Piper Plus 또는 CLOVA와 화자를 선택합니다.
2. **연결 및 인증**에서 수신 주소와 포트, 봇과 공유하는 해당 역할의 토큰 파일을 지정합니다. 주소나 토큰을 바꾸면 봇 측 설정도 맞춥니다.
3. **서비스 설정**에서 처리 한도를 설정한 뒤 **저장 후 재시작**을 누릅니다. **저장**만 누르면 다음 워커 시작 때 적용됩니다. **Windows 로그인 시 트레이 실행**은 선택 즉시 현재 사용자에게 적용됩니다.
4. 창을 닫으면 알림 영역에서 계속 실행됩니다. 아이콘을 클릭하면 설정을 열고, 우클릭하면 시작·중지·재시작·종료 메뉴를 엽니다. 아이콘이 보이지 않으면 작업 표시줄의 숨겨진 아이콘을 확인합니다.

### CPU와 Radeon Vulkan 전환

Windows x64에서 `-WinUI -Role STT -WithWhisperCpp`로 빌드한 확장 ZIP을 풀고 `-Profile CPU`로 설치합니다. 이 설치본은 faster-whisper를 기본으로 사용하면서 Vulkan용 어댑터와 음성 감지 모델도 갖춥니다. 기존 설치본을 교체할 때는 새 폴더에 설치하고, 설정 파일의 상대 경로와 권한을 확인하세요. 설치 파일만 준비하는 동안에는 기존 워커를 변경할 필요가 없습니다.

1. [Vulkan 런타임 빌드 및 모델 검증](README-stt.md#radeon-vulkan-런타임)을 마친 뒤 설치 루트의 `vulkan` 폴더에 DLL 다섯 개와 `ggml-small.bin`을 둡니다. 다른 위치도 설정 창에서 지정할 수 있습니다. 기존 트레이와 부팅 작업의 `--background` 제어기를 새 버전으로 실행하고 MCP 클라이언트도 다시 연결하세요. 이전 제어기는 새 설정을 읽을 수 없습니다.
2. **음성 인식 → 인식 엔진과 연산 장치 → whisper.cpp · Vulkan0 (Radeon 등)**을 선택합니다. whisper.cpp가 찾은 첫 번째 Vulkan GPU를 사용하므로 여러 GPU가 있다면 Radeon이 아닐 수 있습니다. GGML 파일과 런타임 폴더를 확인합니다. 이 엔진의 가중치 정밀도는 모델 파일에 따라 달라집니다.
3. **저장 후 재시작**을 누르고 정상 동작을 확인합니다. GPU 초기화가 실패하면 CPU를 직접 선택하고 다시 시작하세요. 기존 faster-whisper 모델 폴더와 연산 정밀도는 유지됩니다.

CLI의 `--apply` 파일과 MCP의 `voice_apply.patch`에는 아래와 같이 엔진과 장치를 함께 지정합니다. [버전 확인, 검증 및 재시작 절차](#cli와-로컬-mcp)를 따릅니다.

| 전환 대상 | 변경할 설정 |
| --- | --- |
| Radeon Vulkan | `{"STT_BACKEND":"whisper.cpp","STT_DEVICE":"vulkan"}` |
| CPU INT8 | `{"STT_BACKEND":"faster-whisper","STT_DEVICE":"cpu","STT_COMPUTE_TYPE":"int8"}` |

처음 Vulkan을 선택하면 `vulkan/ggml-small.bin`과 `vulkan`을 제안합니다. 다른 위치를 쓰려면 같은 변경에 `STT_MODEL`과 `STT_WHISPER_CPP_DIR`을 포함합니다. 엔진을 바꿀 때 이전 모델 경로는 `STT_ALTERNATE_MODEL`에 저장합니다. MCP는 경로의 지정 여부만 반환합니다. 기본 ZIP과 기존 .NET Framework 트레이에서는 이 전환 메뉴를 제공하지 않습니다.

### 새 버전 알림과 업데이트

**캐릭터 기능이 없는 WinUI TTS를 처음 갱신할 때**는 Local·Piper·CLOVA 모두 수동 교체가 필요합니다. 이전 업데이터는 `voice_character.py`가 들어 있는 ZIP을 거부합니다.

1. 설정을 저장하고 MCP 연결, 워커와 트레이를 종료하세요. 부팅 작업을 사용하는 설치본은 작업 스케줄러에서 해당 설치본의 `RedVoice-TTS` 작업도 종료하세요.
2. 기존 앱과 워커를 백업한 뒤 같은 아키텍처의 ZIP에서 `desktop` 폴더와 `service_tts.py`를 교체합니다. Local은 설치 루트에 `voice_character.py`도 추가합니다. `characters`, 설정, 인증 파일, 가상환경과 모델은 유지하세요.
3. 종료한 부팅 작업이 있으면 다시 시작하세요. 트레이를 시작해 워커 상태를 확인한 뒤 MCP를 다시 연결하세요.

**0.1.0 CPU 전용 설치에서 Vulkan을 추가할 때**는 0.1.1 x64 확장 ZIP을 별도 폴더에 풀고 새 설치 경로에 `-Profile CPU`로 설치하세요. 기존 설치의 `voice-settings.json`을 새 설치 루트에 복사하고 모델과 토큰 파일의 상대 경로·접근 권한을 확인합니다. 설정을 검사한 후 기존 워커를 중지하고 트레이와 부팅 작업의 실행 경로를 새 설치본으로 변경하세요. 위의 [전환 절차](#cpu와-radeon-vulkan-전환)에 따라 Vulkan 런타임과 GGML 모델도 준비합니다. 0.1.0 트레이의 **지금 업데이트**는 기존 프로필을 유지하며 CPU 전용 설치에 네이티브 어댑터를 추가하지 않습니다.

WinUI 트레이는 시작할 때와 6시간마다 [MoldTroll/Red-DiscordBot의 공개 릴리스](https://github.com/MoldTroll/Red-DiscordBot/releases)를 확인합니다. STT·TTS 역할과 앱 아키텍처가 맞는 새 정식 버전이 있으면 Windows 알림과 **업데이트** 메뉴에 표시합니다. 같은 실행 중에는 동일한 버전의 알림을 반복하지 않습니다. 알림이 차단된 경우에도 트레이 아이콘을 우클릭하거나 설정 창의 **업데이트**를 여세요. 이 화면에서 자동 확인을 끄거나 **업데이트 확인**을 눌러 수동으로 조회할 수 있습니다.

1. 바뀐 설정을 저장·반영하거나 다시 읽으세요. 워커가 정상 실행 중이고 STT 전사 기록이 꺼져 있어야 합니다.
2. **지금 업데이트**를 눌러 버전과 중단 안내를 확인하고 승인하세요. 해당 역할의 워커와 트레이를 재시작하므로 진행 중인 요청이 중단될 수 있습니다. 새로 연결하기 전까지 이 설치본의 MCP 연결도 해제됩니다.
3. ZIP의 SHA-256, 역할, 버전과 파일 구성을 검사합니다. 설정, 인증 파일, 가상환경, 모델, 터널과 로그인 등록은 유지합니다. 새 워커가 준비되지 않으면 이전 파일로 복구하고 다시 시작합니다. 복구에도 실패하면 설치 폴더의 `.voice-update-*` 하위 백업을 확인하세요.

업데이트는 GitHub와 해당 저장소 게시자를 신뢰합니다. 조회에 서비스 토큰을 보내지 않습니다. 의존성 목록이 바뀌거나 설치 구조가 호환되지 않으면 자동 설치를 중단합니다. 예약 작업은 같은 설치 경로와 사용자로 필요할 때 시작할 수 있어야 합니다. 새 라이브러리·네이티브 DLL이 필요한 경우 릴리스의 수동 설치 절차를 따르세요.

Vulkan을 지원하는 확장 STT 설치본은 CPU 사용 중에도 새 배포본의 Vulkan 호환 선언과 필수 워커 파일을 확인합니다. 호환되지 않으면 워커를 중지하기 전에 설치를 거부합니다. 호환되는 업데이트는 현재 모델과 다른 엔진용 모델, 런타임 DLL과 음성 감지 모델을 유지합니다.

업데이트 메뉴가 없는 구버전은 처음 한 번 수동 교체가 필요합니다. 기존 설치 전체에 ZIP을 덮어쓰지 마세요. 워커와 트레이를 종료하고 기존 앱과 워커 파일을 백업한 뒤 해당 역할의 앱과 호환되는 워커만 교체하세요. `desktop`은 앱 파일만 보관하는 폴더입니다. 개인 파일과 모델은 이 폴더 밖에 보관하세요.

CLI의 `--version`은 앱 버전만 읽습니다. `--update-check`는 GitHub를 한 번 조회하고 현재 버전, 새 버전과 대상 파일명을 JSON으로 반환합니다. 배포 담당자는 해당 릴리스의 소스 코드에 있는 `tools/voice_services/RELEASES.md`를 참고하세요.

### 로컬 목소리 미리듣기

**목소리 미리듣기**에서 모델과 감정을 고른 뒤 화자 이름을 누르면 고정된 한국어 문장을 이 PC의 기본 오디오 장치로 재생합니다. 다시 누르거나 다른 화면으로 이동하면 재생이 중지됩니다. 워커가 꺼져 있어도 사용할 수 있습니다. Discord, 합성 API, 서비스 토큰에 접근하지 않습니다.

**선택**은 편집 중인 합성 방식과 목소리만 바꿉니다. **저장 후 재시작**을 눌러야 그 워커를 쓰는 모든 봇에 즉시 반영됩니다. **저장**만 누르면 다음 기동 시 반영됩니다. 감정은 계속해서 각 봇이 답변마다 지정합니다. 기존 Local 설치의 기본 화자는 Sohee입니다.

Qwen 샘플 36개는 TTS 앱에 포함됩니다. 개발자가 샘플을 다시 만들 때는 로컬 CUDA 가상환경과 고정된 모델 캐시를 사용해 저장소의 `tools/voice_services/generate_qwen_samples.py`에 새 출력 폴더를 전달합니다. 한국어 문장과 재생 품질을 확인하고 `windows/winui/Previews`에 넣어 빌드합니다.

### Piper Plus 설치

[watchpen의 Piper Plus](https://github.com/wacthpen/piper-plus)는 **비상업용으로만 무료**입니다. 상업적 이용에는 저작자의 사전 허가가 필요합니다. 응용·수정 시 저작자와 저장소 주소를 표시해야 합니다. Red 배포 ZIP에는 해당 모델, 공명표, Piper 음성 샘플이 들어 있지 않습니다.

CPU만 사용할 때는 TTS ZIP에서 `-Profile Piper`로 설치합니다. Python 3.12 x64가 필요하며 CUDA, PyTorch, SoX는 사용하지 않습니다. Local 프로필도 Piper로 전환할 수 있습니다. Local 설치 폴더에서는 먼저 다음 명령을 실행합니다.

```powershell
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: -r .\requirements-tts-piper.txt
.\.venv\Scripts\python.exe -m pip check
```

이용 조건을 확인한 후 두 프로필 모두 설치 폴더에서 다음 준비 명령을 한 번 실행합니다. 워커가 자동으로 모델을 내려받지는 않습니다.

```powershell
.\.venv\Scripts\python.exe -I .\piper_plus.py --prepare
```

고정 리비전의 파일 3개를 SHA-256으로 검증한 후 `piper-plus` 하위에 저장하고 CPU에서 샘플 24개를 만듭니다. 모델 및 샘플이 준비된 뒤에는 오프라인으로 사용할 수 있습니다. 실제 워커는 **음성 합성**에서 Piper Plus를 선택하고 **저장 후 재시작**할 때 전환됩니다. 장애 시 자동으로 모델이 전환되지는 않습니다.

### STT 공용 전사 임시 기록

WinUI STT 설치기는 로컬 제어와 파일 권한 검사에 필요한 Windows용 pywin32 wheel을 설치합니다. **기본 상태는 꺼짐**입니다. 먼저 [STT 워커와 봇을 함께 업데이트](README-stt.md#구버전에서-전환하기)하세요. 봇의 참여 메뉴에서 화자 본인이 원문 기록을 따로 허용한 발화만 기록합니다. 호출명이 없는 발화와 다른 봇·채널에서 별도로 동의한 발화도 포함될 수 있으므로 시험 참여자와 시간을 정하고 시작하세요. 트레이에서 **10분 기록 시작**을 확인하면 남은 시간이 표시됩니다. **전사 기록 중지**를 누르면 즉시 중지합니다. 중복 시작으로 시간이 연장되지 않습니다. 600초가 지나거나 워커를 중지·재시작하면 꺼집니다.

같은 계정에서 STT EXE의 `--debug-start`, `--debug-status`, `--debug-stop`으로도 제어합니다. 위임받은 자동화는 운영자가 시험 준비를 알린 뒤 시작합니다. 표준 출력으로 받는 JSON에는 활성 여부, 남은 초, 파일명과 오류만 담깁니다. 제어 실패 시 종료 코드는 1입니다. 일반 설정에 기록 여부를 저장하지 않으며 HTTP와 MCP에서는 기록 구간을 시작하거나 원문 파일을 조회할 수 없습니다.

워커는 새 경로의 요청에 단일 동의 헤더(`X-RedVoice-Record: 1`)가 있는지 확인합니다. 한 기록 구간에 해당 요청과 성공 응답이 모두 들어온 경우 UTC 응답 생성 시각(`timestamp`), PCM 길이(`duration_ms`), 응답과 같은 `text` 세 필드를 JSONL에 기록합니다. 공백·문장부호·빈 문자열도 그대로 보존합니다. 채널이나 화자 식별자는 수집하지 않습니다. 시험 시각을 메모하고 공용 기록의 인접 항목은 분절 후보로만 해석하세요.

파일은 현재 사용자의 `%LOCALAPPDATA%\RedVoice\STT-Diagnostics`에 해당 계정 전용 권한으로 생성합니다. **동의 철회, 기록 중지, 만료 후에도 파일은 남습니다.** 이미 보낸 요청은 철회 후에도 기록될 수 있습니다. 기록 중에는 파일을 독점 사용합니다. 분석은 로컬에서 수행하고 결과는 원문 없이 집계합니다. 삭제하려면 기록을 중지하고 상태에 표시된 파일명 한 개를 확인해 해당 파일만 영구 삭제하세요.

### 부팅 작업에서 실행

로그인 전부터 서비스가 필요한 경우 해당 역할의 설치 루트에 빈 `scheduled.mode` 파일을 만들고, 저장된 설정으로 `--check`가 성공하는지 확인합니다. Windows 작업 스케줄러에서 트레이를 사용할 계정의 일반 권한으로 부팅 시 `desktop/RedVoiceSTT.exe --background`를 실행하는 `RedVoice-STT` 작업을 등록합니다. TTS는 각각 `RedVoiceTTS.exe`, `RedVoice-TTS`를 사용합니다. 로그인 여부에 관계없이 실행하도록 하고 실행 시간 제한을 해제합니다. 같은 역할의 기존 직접 실행 워커는 전환 전에 종료합니다.

부팅 작업 모드에서는 IPv4 loopback과 역할별 기본 포트를 고정합니다. 원격 봇에는 별도로 암호화된 터널 또는 HTTPS 프록시를 구성합니다. 로그인하면 동일한 사용자의 트레이가 백그라운드 작업에 연결됩니다. 트레이를 종료하거나 로그아웃해도 서비스는 계속 실행됩니다. 서비스 중지는 **중지** 메뉴로 요청합니다.

### CLI와 로컬 MCP

일반 설치에서 트레이를 완전히 종료했다면 EXE를 `--tray`로 실행한 뒤 제어합니다. 부팅 작업이 꺼진 상태에서 시작 요청을 받으면 현재 계정과 설치 경로가 일치하는 일반 권한의 단일 실행 작업만 시작합니다.

저장할 때는 기존 파일에 명시적으로 편집한 항목만 반영합니다. 부팅 작업과 트레이는 서로 다른 환경 변수를 상속할 수 있으므로 부팅에 필요한 모델과 인증 파일 경로는 설정에 명시합니다. CLOVA 전용 설치는 CLOVA만 선택할 수 있습니다. Local 설치에서는 두 엔진을 선택할 수 있습니다.

설정은 설치 루트의 `voice-settings.json`에 저장합니다. 저장된 값, 실행 환경, 설치 프로필 기본값 순으로 적용합니다. 상대 경로는 설치 루트 기준입니다. 자격 증명은 접근 권한을 제한한 별도 파일에 둡니다. GUI·CLI·MCP는 같은 설정 검증과 파일 잠금, SHA-256 버전 검사를 사용합니다.

위임받은 자동화는 역할별 EXE에서 `--revision`으로 버전을 읽고 `--apply <JSON 파일> --expect <버전>`으로 요청받은 항목만 저장합니다. JSON 예시는 `{"STT_CPU_THREADS":"2"}`입니다. `--check`로 유효성을 검사하고, 적용 시점에 `--restart` 후 `--status`를 확인합니다. 충돌하면 최신 설정을 다시 읽고 수정 항목을 대조합니다. `--settings`는 설정 창을 열고 `--tray`는 알림 영역에서 시작합니다. `--login-on`과 `--login-off`는 현재 설치본의 트레이 자동 시작을 제어합니다.

로컬 MCP 클라이언트의 stdio 명령에 설치한 EXE의 전체 경로를 지정합니다. 각 설치본은 해당 역할만 관리합니다. 기본 인수 `--mcp`로 `voice_status`, `voice_settings`, `voice_validate`를 사용할 수 있습니다. 운영자가 편집·제어를 허용한 경우 `--mcp --write`로 실행합니다. TTS가 다른 PC에 있으면 거기서 별도로 등록합니다.

```powershell
# 해당 역할의 설치 폴더에서 실행하는 읽기 전용 등록 예시
codex mcp add redvoice-stt -- (Resolve-Path .\desktop\RedVoiceSTT.exe).Path --mcp
```

쓰기 모드에서는 `voice_settings`가 반환한 `revision`을 `voice_apply`의 `expected_revision`에 넣고 변경할 문자열 항목만 `patch`로 전달합니다. `voice_validate`로 확인한 뒤 `voice_control`에 `{"action":"restart"}`를 보내고 `voice_status`에서 `ready`와 적용 버전을 확인합니다. `voice_login`은 로그인 자동 시작을 바꿉니다. MCP는 워커의 HTTP 음성 처리와 독립적으로 실행됩니다.

두 EXE와 로컬 HTTP 대역으로 반복 검증하려면 WinUI 빌드 후 저장소 루트에서 `python tools/voice_services/windows/tests/smoke_winui.py`를 실행합니다.

### 한국어 캐릭터 음성

Local TTS 설치본을 `--mcp --write`로 연결하면 “음침한 꼬마인데 목소리는 또래보다 조금 낮게”, “방금 목소리 그대로 조금만 더 천천히”, “두 번째 걸 봇에 적용해”처럼 요청할 수 있습니다. MCP 클라이언트의 AI가 설명을 풀어 쓰고 조절값을 정합니다. 음성 합성은 이 PC에서 진행합니다. 생성과 미리듣기만으로 봇 설정이 바뀌지는 않습니다.

| 도구 | 작업 |
| --- | --- |
| `voice_design` | `description`에 연령대, 음색, 억양과 말투를 800자 이내로 묘사합니다. `text`에는 실제로 읽을 한국어 대사만 200자 이내로 넣습니다. 같은 설명으로 다시 만들면 다른 목소리가 나올 수 있습니다. |
| `voice_preview` | 생성 도구가 반환한 `id`를 같은 연결에서 조회합니다. `generating`이면 잠시 후 다시 조회하고, `ready`이면 `preview_path`의 로컬 WAV를 들려줍니다. |
| `voice_adjust` | 이전 `source`의 원본에서 `pitch`를 −3~3반음, `speed`를 0.8~1.2배로 지정합니다. “조금 더 낮게”는 이전 값에서 약 0.5~1반음 낮추고 속도는 유지합니다. 매번 원본에 적용할 최종 값을 보내며 새 ID로 저장합니다. |
| `voice_characters` | `offset=0`부터 최근 후보 20개를 조회합니다. `more=true`이면 20씩 더해 조회합니다. 완료된 후보는 다음 연결에서도 남습니다. |

한 설치본에서 한 번에 한 후보를 생성합니다. 생성 중에 MCP 연결을 끊거나 15분이 지나면 작업이 중단됩니다. 모델 준비와 가속 모드의 제약은 [워커 안내](README-tts.md#한국어-캐릭터-만들기)를 참고하세요. 설명, 대사와 음성은 설치 루트의 `characters`에 보관합니다. 쓰기 권한이 있는 MCP 클라이언트에서 설명, 대사와 미리듣기 경로를 조회할 수 있습니다.

봇에 적용해 달라는 요청이 오면 다음 순서로 진행합니다.

1. `voice_settings`에서 현재 엔진, 선택된 화자 또는 캐릭터와 설정 버전을 기록합니다.
2. `voice_apply`에 버전과 `{"TTS_BACKEND":"qwen-character","TTS_QWEN_CHARACTER":"선택한 ID"}`를 패치로 전달합니다.
3. `voice_validate` 후 워커를 재시작하고 `voice_status`에서 `ready`와 저장한 버전을 확인합니다. 이 워커를 공유하는 모든 봇에 적용됩니다. 기동에 실패하면 설정 버전이 그대로인 경우에만 이전 엔진과 화자를 복원하고 다시 시작합니다.

트레이의 **목소리 미리듣기 → Qwen3-TTS 캐릭터**에서도 후보를 듣고 선택할 수 있습니다. 캐릭터 기능 이전의 업데이터는 새 Python 파일을 거부하므로 처음 한 번은 위의 수동 교체 절차로 앱과 TTS 워커를 함께 갱신하고 MCP를 다시 연결하세요.

트레이 아이콘에 마우스를 올리거나 **음성 합성**을 열면 실행 중인 목소리를 확인할 수 있습니다. 캐릭터는 ID 앞 8자와 새 대사에 적용하는 음높이·속도를 표시합니다. 설정 창의 해당 줄에 마우스를 올리면 전체 ID가 보입니다. 기준 음성 파일에 이미 반영된 조정은 이 값에 더하지 않습니다. MCP에서는 `voice_status`의 `state`가 `ready`일 때 `voice`에서 합성 방식, 화자 또는 캐릭터 ID와 튜닝값을 확인하세요.

MCP나 CLI에서 저장하면 편집하지 않은 설정 창은 자동으로 갱신됩니다. 재시작 전에는 **실행 중**과 **저장됨 · 재시작 대기**가 따로 표시됩니다. 창에 미저장 편집이 있으면 입력값을 보존하고 저장을 잠급니다. **다시 읽기 → 내 편집 유지**로 바꾼 항목을 최신 저장값에 합친 뒤 결과를 확인하고 저장하세요. **편집 버리기**를 선택하면 최신 저장값만 불러옵니다.

## 기존 .NET Framework 트레이 빌드와 배포 파일

Windows 10 또는 Windows Server 2016 이상의 대화형 데스크톱과 .NET Framework 4.8 이상이 필요합니다. 트레이 빌드는 Windows에 있는 C# 컴파일러를 사용합니다. Python 패키지, 모델, GPU, 클라우드 계정 없이 빌드할 수 있습니다. [Windows용 .NET Framework 설치 안내](https://learn.microsoft.com/en-us/dotnet/framework/install/on-windows-and-server)

저장소 루트에서 PowerShell로 실행합니다.

```powershell
.\tools\voice_services\windows\Build-VoiceTray.ps1
```

| 역할 | 배포용 ZIP | 빌드된 EXE |
| --- | --- | --- |
| STT | `dist/voice-windows/RedVoiceSTT.zip` | `dist/voice-windows/RedVoiceSTT/RedVoiceSTT.exe` |
| TTS | `dist/voice-windows/RedVoiceTTS.zip` | `dist/voice-windows/RedVoiceTTS/RedVoiceTTS.exe` |

기본 빌드는 같은 체크아웃의 워커, 의존성 목록과 운영 문서를 각 ZIP에 포함합니다. 한 역할만 만들려면 `-Role STT` 또는 `-Role TTS`를 지정합니다. 워커를 별도 경로에서 패키징할 때는 해당 `tools/voice_services` 디렉터리를 `-WorkerSource`로 지정합니다. 워커가 없는 체크아웃에서는 런처 전용 ZIP을 만들 수 있습니다.

**Windows ARM64 / RTX Spark용 STT 배포본**은 아래 명령으로 만듭니다. 빌드 PC에 Visual Studio C++ x64·ARM64 빌드 도구, Windows SDK와 CMake 3.21 이상이 필요합니다. 빌드에서 고정된 upstream 헤더와 Silero VAD 모델을 SHA-256으로 검증합니다. `RedVoiceSTT.zip` 하나에 두 아키텍처의 어댑터, VAD 모델, 라이선스 및 설치기를 담으며 기존 STT 프로필도 사용할 수 있습니다. 다국어 GGML 음성 인식 모델과 upstream DLL은 배포 대상에서 별도로 준비합니다.

```powershell
.\tools\voice_services\windows\Build-VoiceTray.ps1 -Role STT -WithWhisperCpp
```

## 역할별 설치

64비트 Windows용 Python과 해당 역할의 ZIP을 준비합니다. 워커와 requirements 파일은 같은 리비전에서 가져옵니다. STT는 `service_stt.py`와 `requirements-stt.txt`, TTS는 `service_tts.py`와 `requirements-tts.txt`를 사용합니다. 로컬 TTS에는 `requirements-tts-local.txt`도 필요합니다. 모델 파일, 지원 화자, 백엔드별 환경 변수는 설치한 역할의 ZIP에 포함된 `README-stt.md` 또는 `README-tts.md`를 참고하세요.

ZIP을 풀고 `Install-VoiceTray.ps1`이 있는 디렉터리에서 실행합니다. 아래 예시는 워커 파일이 포함된 ZIP을 사용자 계정에 설치합니다. 런처 전용 ZIP이라면 저장소의 `tools/voice_services`를 가리키는 `-WorkerSource`를 추가합니다.

```powershell
# RedVoiceSTT.zip
.\Install-VoiceTray.ps1 -Destination "$env:LOCALAPPDATA\RedVoice\STT" -Profile CPU

# RedVoiceTTS.zip
.\Install-VoiceTray.ps1 -Destination "$env:LOCALAPPDATA\RedVoice\TTS" -Profile CLOVA
```

| 프로필 | 준비 사항 |
| --- | --- |
| STT `CPU` | x64 Visual C++ 런타임과 한국어를 지원하는 로컬 CTranslate2 Whisper 모델을 준비합니다. `STT_MODEL`에 `model.bin`, `config.json`, `tokenizer.json`이 들어 있는 폴더를 지정합니다. |
| STT `WhisperCppVulkan` | Vulkan 전용 설치입니다. 확장 ZIP, Windows x64 CPython 3.11, VC++ 런타임, Vulkan 드라이버, [b5454 Vulkan DLL과 다국어 GGML 모델](README-stt.md#radeon-vulkan-런타임)을 준비합니다. CPU INT8과 전환하려면 WinUI 확장 ZIP의 `CPU` 프로필을 사용합니다. |
| STT `CUDA` | CTranslate2 4.9.1 Windows x64 wheel을 GPU에서 실행하려면 호환 NVIDIA 드라이버, CUDA 12.8의 cuBLAS 12, x64 Visual C++ 런타임이 필요합니다. cuBLAS DLL을 워커의 `PATH`에서 찾을 수 있어야 합니다. 모델 형식은 CPU와 같습니다. [고정된 wheel의 GPU 요구 사항](README-stt.md) |
| STT `WhisperCppCPU` | 확장 ZIP, 대상 아키텍처의 64비트 CPython 3.11, VC++ 런타임, 공식 b5454 CPU ZIP(x64 또는 ARM64), 다국어 GGML 모델 파일을 준비합니다. ARM64 ZIP은 ARMv8.7-A 명령어를 지원하는 CPU가 필요합니다. [b5454 CPU 빌드 설정](https://github.com/ggml-org/whisper.cpp/blob/d1be6fde11ac6e0407606b4e42fe72d34add8037/cmake/arm64-windows-llvm.cmake#L12) |
| STT `SparkCUDA` | ARMv8.7-A 명령어를 지원하는 CPU, 확장 ZIP, ARM64 CPython 3.11, ARM64 VC++ 런타임, RTX Spark 드라이버 616.41 이상, 공식 b5454 Windows ARM64 CUDA 13.4 ZIP 및 다국어 GGML 모델 파일을 준비합니다. [b5454 CUDA 도구 모음](https://github.com/ggml-org/whisper.cpp/blob/d1be6fde11ac6e0407606b4e42fe72d34add8037/cmake/arm64-windows-llvm-cuda.cmake#L1) |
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

설치 프로필은 설치 루트의 `voice-profile.txt`에 기록됩니다. 기존 .NET Framework 트레이에서 CPU/CUDA는 `STT_DEVICE=cpu/cuda`, CLOVA/Local은 `TTS_BACKEND=clova/qwen`을 전달하며 같은 변수를 실행 셸에서 지정하면 그 값을 사용합니다. WhisperCppCPU·WhisperCppVulkan·SparkCUDA는 프로필에서 `STT_BACKEND=whisper.cpp`와 대상 장치를 정합니다. `STT_MODEL`과 `STT_WHISPER_CPP_DIR`은 실행 환경에 지정하세요. 프로필과 모순되는 백엔드나 장치를 지정하면 기동이 실패합니다.

### RTX Spark 설치와 시작

확장 STT ZIP을 풉니다. [STT 모델과 공식 ZIP 해시 표](README-stt.md)에서 해당 파일 두 개를 받고 해시를 대조합니다. 런타임 ZIP을 비어 있는 별도 폴더에 풀고 모델과 토큰 파일을 준비합니다. 아래 예제의 `python`은 ARM64 CPython입니다. x64 또는 ARM64 CPU 검증에는 같은 절차에서 CPU용 런타임과 `-Profile WhisperCppCPU`를 사용합니다.

`-WorkerSource`로 워커 파일을 별도로 공급할 때도 어댑터와 같은 리비전을 사용합니다. VAD를 포함한 어댑터는 `stt_open_v2`로 모델을 엽니다. 초기화 함수가 다른 조합은 시작 시 오류로 종료되므로, 업그레이드할 때 확장 ZIP 전체를 새 디렉터리에 설치하세요.

```powershell
python -c "import sysconfig; print(sysconfig.get_platform())"
$destination = Join-Path $env:LOCALAPPDATA 'RedVoice/STT-Spark'
.\Install-VoiceTray.ps1 -Destination $destination -Python python.exe -Profile SparkCUDA
$env:VOICE_SERVICE_TOKEN = $null
$env:VOICE_SERVICE_TOKEN_FILE = (Resolve-Path ../example-secrets/stt-token).Path
$env:STT_MODEL = (Resolve-Path ../example-models/ggml-tiny.bin).Path
$env:STT_WHISPER_CPP_DIR = (Resolve-Path ../example-runtime/Release).Path
Start-Process (Join-Path $destination 'RedVoiceSTT.exe')
```

트레이는 가상환경의 아키텍처에 맞춰 설치한 어댑터 경로를 워커에 전달합니다. 서비스 토큰, 모델, 런타임 경로를 설정한 세션에서 EXE를 시작하세요. 두 봇이 발화를 동시에 보낼 수 있으면 시작 전에 `$env:STT_MAX_CONCURRENCY = '2'`를 지정합니다. 두 요청을 받아 한 모델에서 차례로 전사합니다. 다른 작업 디렉터리에서 시작·재시작해도 같은 파일을 열도록 예제는 절대 경로를 전달합니다. 트레이 메뉴 또는 `RedVoiceSTT.exe --status`로 준비 상태를 확인하고 인증된 한국어 WAV를 보냅니다. 자동화에서도 동일한 설치 명령과 환경을 구성하고 EXE의 `--start`, `--status`, `--restart`, `--stop`을 사용합니다. 독립 서비스로 실행할 때의 어댑터 지정 방법과 HTTP 점검 예제는 [STT 운영 문서](README-stt.md)에 있습니다.

## 기존 트레이의 실행과 인증

STT와 TTS는 각자 다른 Bearer 토큰을 사용합니다. 워커 계정만 읽을 수 있는 폴더에 ASCII 텍스트 파일로 준비하고 봇의 해당 역할에도 같은 값을 구성합니다. 각 파일에는 공백 없는 출력 가능 ASCII 값 하나를 넣습니다. 두 트레이 모두 `VOICE_SERVICE_TOKEN_FILE`을 요구합니다. 토큰은 1바이트 이상이며 상한은 STT 8183바이트, TTS 4096바이트입니다. 실행 전에 원문 환경 변수를 해제합니다. CLOVA용 파일은 TTS 워커만 읽습니다. 기본 주소는 loopback이며 기본 포트는 STT `8765`, TTS `8766`입니다.

역할별로 별도의 PowerShell 창에서 실행합니다. 아래 폴더와 모델 이름은 예시입니다.

```powershell
# STT 창
$env:VOICE_SERVICE_TOKEN = $null
# whisper.cpp CLI에서 사용하던 셸을 기존 CPU/CUDA 트레이용으로 전환한다.
$env:STT_BACKEND = $null
$env:STT_DEVICE = $null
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

## 기존 트레이 운영

트레이 메뉴에서 상태를 보고 워커를 시작·중지·재시작하거나 트레이를 종료할 수 있습니다. 실행 중인 워커의 인증된 `GET /health`가 HTTP 200을 반환하면 준비 상태로 표시됩니다. 트레이 메뉴에서 재시작한 워커는 트레이를 처음 실행할 때의 환경을 상속합니다. 비밀 파일은 워커 시작 때마다 다시 읽습니다. 파일 내용만 교체한 경우에는 워커 재시작으로 반영됩니다. 파일 경로나 환경 변수 자체를 바꾼 경우 트레이를 종료하고 새 환경에서 EXE를 다시 실행합니다.

위임받은 자동화도 같은 설치 스크립트와 EXE를 사용합니다. 사람이 트레이 메뉴를 누를 때와 같은 처리 경로를 사용하며 실행 중인 사용자의 Windows 세션에서 명령을 보냅니다. 동시 설치는 디렉터리별 잠금으로 보호하고 설치된 EXE의 덮어쓰기를 거부합니다. 스크립트에서는 명령 종료를 기다려 코드를 읽습니다.

```powershell
$tray = "$env:LOCALAPPDATA\RedVoice\STT\RedVoiceSTT.exe"
(Start-Process -FilePath $tray -ArgumentList '--status' -Wait -PassThru).ExitCode
```

`--status`는 준비되면 0, 그 외에는 1을 반환합니다. 표준 출력을 캡처하면 트레이 메뉴와 같은 상태 설명을 읽을 수 있습니다. `--start`, `--stop`, `--restart`, `--exit`도 같은 역할의 트레이를 제어합니다. `--start`와 `--restart`는 프로세스 생성에 성공하면 0, 비밀 파일 누락이나 포트 충돌 등으로 시작에 실패하면 1을 반환합니다. 모델 로딩과 HTTP 준비 완료는 `--status`로 확인합니다. 작업 도중 중지하거나 종료하면 해당 워커가 처리하던 요청도 중단됩니다. 다른 역할의 트레이는 계속 동작합니다.

준비 상태가 되지 않으면 토큰, 설치 경로의 `.venv\Scripts\python.exe` 및 역할별 워커 파일, 포트 충돌, 선택한 모델·백엔드 설정 순서로 확인합니다. 트레이는 워커의 표준 출력과 표준 오류를 저장하지 않습니다. 상태와 오류 분류를 보고 문제를 구분할 수 있습니다.

## 기존 트레이의 모델 없는 실행 확인

같은 역할의 트레이가 이미 실행 중이면 중복 실행 검사에서 종료 코드 2가 반환됩니다. 두 트레이를 사용하지 않는 Windows 사용자 세션에서, 저장소 루트의 빌드 명령을 실행한 뒤 아래 검사를 진행합니다. 테스트는 임시 설치 디렉터리와 loopback 포트에서 HTTP 대역을 구동합니다.

```powershell
python tools/voice_services/windows/tests/smoke_tray.py --build-dir dist/voice-windows
```

확장 프로필까지 검사하려면 `Build-VoiceTray.ps1 -Role All -WithWhisperCpp`로 두 역할 ZIP을 빌드한 뒤 같은 검사에 `--with-whisper-cpp`를 추가합니다.

이 검사는 Windows EXE와 자식 프로세스의 수명, 상태 확인 및 제어를 검증합니다. 실제 Discord 통화, 모델 인식·합성 품질, GPU 처리량, CLOVA 계정 연동은 별도로 확인해야 합니다.
