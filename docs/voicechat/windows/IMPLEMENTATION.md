# Windows 트레이와 C# 음성 워커

## 설치 및 프로세스 경계

[운영 안내](../../../tools/voice_services/WINDOWS.md)와 [배포 절차](../../../tools/voice_services/RELEASES.md)는 0.2.0 형식의 ZIP을 기준으로 한다. Windows에서 음성 처리를 하는 PC에는 봇이나 개발 환경을 설치할 필요가 없다. 기존 Linux에서 별도로 실행하는 서비스는 유지한다.

- 트레이가 `desktop/worker/RedVoice.Worker.exe`에 `STT` 또는 `TTS`를 전달한다. WinUI와 기존 .NET Framework 트레이 모두 생성 시점에 자식 프로세스를 Windows 작업 개체에 할당한다. 시작 전 포트 충돌을 확인하고 작업 개체에 속한 연결임을 확인한 뒤 인증된 `/health`를 호출한다. 추론 로그와 표준 오류는 저장하지 않는다.
- 워커는 수신 주소를 직접 지정하고 설정 파일과 환경에서 별도의 Kestrel 엔드포인트를 읽지 않는다. 토큰은 파일에서 한 번 읽는다. 요청마다 단일 Bearer 헤더를 검사하며 오디오와 서비스 응답은 메모리에서 처리한다. [STT](../stt/IMPLEMENTATION.md)는 발화별 기록 동의와 최대 10분의 진단 구간을 모두 확인한다. [TTS](../tts/IMPLEMENTATION.md)는 합성 중 작업을 직렬화하고 오디오 블록 크기와 총 길이를 제한한다.
- 기본 화자와 캐릭터를 다른 봇과 공유할 수 있도록 HTTP 계약과 역할별 주소를 유지했다. 합성 프로세스가 캐릭터의 기준 음성과 튜닝값을 읽을 때 트레이가 표시한 값과 일치해야 한다. 캐릭터 생성은 같은 워커의 `--character` 모드에서 실행하며 서비스 토큰 파일을 전달하지 않는다.
- 설치 스크립트가 ZIP의 대상 아키텍처와 역할, 필수 실행 파일과 STT의 VAD 해시를 확인한다. 앱은 새 경로에 설치하고 기존 설정과 모델을 제자리에서 덮어쓰지 않는다. 기존 WinUI와 설치 구조가 달라져 처음 한 번 수동 전환해야 한다.

## 설정과 업데이트

설정 창·CLI·MCP는 같은 검증 함수, 설치 잠금과 설정 파일 버전을 사용한다. CLI와 MCP는 읽은 버전이 일치할 때만 요청한 항목을 병합한다. 변경된 파일은 같은 디렉터리의 임시 파일로 교체한다. 서비스 토큰과 CLOVA 인증에는 파일 경로만 지정한다. MCP 설정 조회에서는 각 경로의 지정 여부만 반환한다. 예약 작업은 같은 사용자와 실행 경로의 일반 권한 단일 실행 작업만 허용한다.

업데이트를 시작하면 실행 중인 앱을 바꿀 수 있도록 자체 포함형 C# 도우미를 설치 루트 하위의 새 폴더로 복사한다. 도우미는 설치·설정 잠금을 잡고 ZIP의 해시, 경로, 역할과 버전, 아키텍처, STT 어댑터 호환성을 검사한다. 사용자가 추가한 파일이 누락되거나 모델·인증 파일이 교체 대상과 겹치면 중단한다. 트레이가 상태를 재확인하고 승인을 전달한 뒤 종료해야 설치한다. 새 워커가 준비되지 않으면 이전 파일로 복원한다. 워커가 종료됐는지 확인할 수 없는 경우 백업을 보존한다. 변경된 공식 파일 목록에 과거 파일이 빠져 있어도 사용자 자료와 구분할 수 없어 수동 설치를 안내한다.

0.2.1부터는 상태 연결의 시간 초과만으로 종료를 판정하지 않는다. 호스트가 워커를 해제한 뒤 닫는 단일 제어 파이프를 독점할 수 있어야 한다. 부팅 모드에서는 실행 경로·계정·인수를 확인한 동일 작업이 준비 상태이고 실행 중인 인스턴스가 없어야 한다. 기존 설치의 도우미가 업데이트를 시작하므로 이 추가 확인은 0.2.1 이상에서 시작하는 교체와 복구에 적용된다.

## 재검증

저장소 루트에서 PowerShell 7로 실행한다. CMake 구성과 실제 빌드, 게시와 테스트 컴파일은 모두 Incredibuild를 거친다. MSVC에서 지원하지 않는 버전 탐색 명령이 처음 CMake 구성에서 실패하면 생성된 캐시로 한 번 더 구성한다. 이 단계도 성공해야 빌드를 시작한다. GGML 소스의 Apple 전용 링커 검사와 동적 플러그인 탐색을 Windows용 빌드에서 제거하고 정적으로 연결한 백엔드만 사용한다.

```powershell
$windows = 'tools/voice_services/windows'
. "$windows/Invoke-VoiceBuild.ps1"
foreach ($project in 'worker/WorkerChecks','releases/Releases','updater/UpdaterChecks') {
    Invoke-VoiceBuild dotnet.exe @('build', "$windows/tests/$project.csproj", '-c', 'Release', '--disable-build-servers', '-p:UseSharedCompilation=false')
}
dotnet "$windows/tests/worker/bin/Release/net10.0-windows/WorkerChecks.dll"
dotnet "$windows/tests/releases/bin/Release/net10.0/Releases.dll"
```

업데이트는 [도우미와 배포 ZIP 검사](../../../tools/voice_services/RELEASES.md#업데이트-검증)를 실행한다. 다음은 미리 준비한 시험 모델과 합성 샘플만 사용하는 설치 검사 예시다. 각 경로는 준비한 모델에 맞춘다. `Smoke-Tray.ps1`은 STT와 TTS를 따로 검사할 수도 있다. 진단 검사는 새 시험 기록 하나를 생성하고 해당 파일만 지운다.

```powershell
$stt = 'dist/voice-winui/RedVoiceSTT.zip'
$tts = 'dist/voice-winui/RedVoiceTTS.zip'
& "$windows/tests/Smoke-Tray.ps1" -SttZip $stt -Model models/ggml-tiny.bin -Runtime runtime/Release -Device cpu
& "$windows/tests/Smoke-Tray.ps1" -TtsZip $tts -PiperDirectory models/piper-plus
& "$windows/tests/Smoke-Qwen.ps1" -TtsZip $tts -CacheRoot models/huggingface -Characters
```

## 배포 준비

0.2.1에서는 GGML 오류 메시지의 빌드 폴더를 소스 상대 경로로 바꿨다. 네이티브 빌드에서 출력 경로를 확인하고 게시 ZIP 검사에서 Qwen DLL의 사용자 경로를 다시 확인한다. WinUI 트레이와 자체 포함형 워커의 게시 종속성으로 `desktop/THIRD-PARTY-NOTICES.html`을 생성한다. 0.2.0의 업데이트 도우미도 이 파일을 받아들인다. 필수 고지가 없거나 지원하지 않는 종속성이 추가되면 배포 준비를 중단한다.

## Windows x64 검증 결과

- 0.2.0으로 WinUI STT·TTS를 게시하고 기존 메뉴 트레이도 두 역할 모두 컴파일했다. 컴파일과 게시는 Incredibuild를 사용했다. 최종 ZIP을 만든 빌드 기록에는 원격 Helper가 수행한 작업이 없었다. 두 ZIP의 매니페스트·업데이트 도우미를 검사했고 Python 런타임·스크립트가 포함되지 않았음을 확인했다.
- 워커 회귀 검사에서 인증, 동의 여부와 기록 만료, WAV 경계, 동시 요청 제한, 잘못된 합성 입력, 시간·분당 한도와 PCM 종료 표시를 확인했다. 릴리스 조회와 업데이트 도우미 검사에서 설치 잠금, 중단, 설정과 모델 보존, 실패 시 복귀를 확인했다.
- 빈 폴더에 설치한 STT에서 CPU·Vulkan 한국어 전사와 명시적으로 동의한 발화의 기록을 확인했다. TTS에서는 Piper 한국어 WAV, Qwen 화자 선택과 캐릭터 생성, PCM 스트리밍, 재시작과 종료를 검사했다. MCP 읽기·쓰기 권한 구분, CLI·MCP의 오래된 버전 거부와 잘못된 화자 거부를 확인했다.
- 0.1.1 STT에서 기존 설치를 별도 폴더에 보존하고 같은 실행 경로로 전환했다. 새 설치에서 Vulkan 런타임과 다국어 small 모델을 유지했고 기존 부팅 작업에서 C# 워커가 시작됐다. 새 MCP 연결에서 로그인 자동 시작, 부팅 작업, 준비 상태와 설정 버전 일치를 확인했다. 기록을 끈 채 기존 포트에 합성 한국어 시험 발화를 보내 전사를 검증했다. 업데이트로 종료된 stdio MCP 연결은 클라이언트에서 다시 열어야 한다.
- 0.2.0의 실제 업데이트 도우미와 0.2.1 후보 ZIP으로 격리한 STT Vulkan·TTS Qwen 트레이의 정상 교체와 기동 실패 복구를 확인했다. 두 역할에서 설정 버전과 모든 파일 해시를 대조했다. 종료 판정 변경 후 다시 게시한 두 역할의 CLI에서 제어 파이프 해제와 예약 작업 불일치·누락 시 거부를 확인했다. 릴리스 회귀 검사에서 제어 파이프가 사용 중인 경우와 예약 작업이 실행·대기 중인 경우를 검증했다.
- 재부팅과 실제 Discord 통화, 유료 CLOVA 호출, GPU용 Qwen과 ARM64는 [후속 검증](TODO.md)에 남겼다.
