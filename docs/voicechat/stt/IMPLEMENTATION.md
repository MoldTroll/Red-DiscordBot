# STT 워커 인수인계

## Windows 워커

[설치 및 실행](../../../tools/voice_services/README-stt.md)에 모델·런타임 해시와 설정 예제를 정리했다. Windows에서는 트레이와 독립 실행 모두 같은 .NET 10 워커를 사용한다. 기존 Linux용 `service_stt.py`는 별도 호환 경로로 유지하며 Windows 패키지에 포함하지 않는다.

- CPU·CUDA·Vulkan은 같은 [whisper.cpp 어댑터](../../../tools/voice_services/windows/native/bridge.cpp)를 사용한다. 기존 CTranslate2 모델 폴더 대신 다국어 GGML 파일이 필요하다. 트레이는 설치한 아키텍처의 `RedVoiceWhisper.dll`을 지정한다. WinUI의 설정 창, CLI와 MCP가 백엔드, 장치, 경로와 동시성 검증을 공유한다.
- [Whisper.cs](../../../tools/voice_services/windows/worker/Whisper.cs)는 지정한 런타임과 시스템 폴더에서 DLL을 로드한다. 시작할 때 한국어를 지원하는 GGML 모델과 Silero v6.2.0을 한 번 열고 무음으로 VAD와 디코더를 확인한다. 준비가 끝나야 HTTP 포트를 연다. 실패 시 초기화한 자원까지 해제한다.
- 어댑터는 b5454 헤더와 해당 구조체 ABI에 맞춰 빌드한다. 이 버전은 현재 컨텍스트의 장치를 조회하는 공개 API가 없어 GPU 요청 시 장치 등록, 가중치 할당, 백엔드 선택과 워밍업 성공을 확인한다. Vulkan은 x64 소스 빌드의 버전 및 GGML 커밋도 확인한다. 음성 감지는 CPU에서 실행한다.
- 업로드부터 추론 종료까지 요청 슬롯을 보유한다. 포화 시 `503`과 `Retry-After`를 반환한다. 모델 컨텍스트는 하나다. 차례를 기다리다 연결이 끊긴 요청은 취소하고 이미 시작한 작업은 완료까지 기다린다. 다음 추론과 종료가 결과 포인터를 무효화하기 전에 잠금 안에서 UTF-8을 복사한다.
- 무음은 빈 문자열을 반환하고 비발화는 VAD에서 걸러낸다. 긴 발화를 일부만 읽으면 호출로 잘못 판정할 수 있으므로 원문을 잘라 보내지 않는다. 모델 입력 한도 초과 처리는 호출자가 담당한다.

## 인증과 임시 기록

워커는 시작 시 `VOICE_SERVICE_TOKEN_FILE`에서 한 번 읽은 인증 값으로 상태 확인과 전사를 모두 검증한다. 원문 환경 변수와의 중복을 거부한다. 파일 교체 후에는 워커와 호출자를 함께 재시작한다. HTTP 로그를 끄고 음성은 메모리에서만 처리한다.

[Diagnostics.cs](../../../tools/voice_services/windows/worker/Diagnostics.cs)는 같은 Windows 계정의 해당 트레이 제어기 PID에만 기록 시작·중지·조회 명령을 허용한다. 연결이 실패하면 진단을 사용할 수 없어도 전사는 계속된다. 기록은 매번 꺼진 상태에서 시작하며 중복 시작은 10분 기한을 연장하지 않는다.

인증된 `/v2/transcribe` 요청이 `X-RedVoice-Record: 1`을 한 번만 보낸 경우 본문을 받기 전에 기록 구간을 확인한다. 응답을 준비할 때도 같은 구간이어야 한다. 기존 경로에서는 항상 거부한다. 원문은 소유 계정에만 권한이 있는 JSONL 파일에 시각, 발화 길이와 함께 쓴다. 디렉터리 교체와 재분석 지점을 차단하고 상속된 권한을 거부한다. 쓰기 실패 시 기록을 끄고 오류 상태를 트레이로 돌려준다.

## 검증 기록

Windows x64에서 Incredibuild를 통해 Release로 빌드했다. 입력은 합성 WAV와 인공 신호만 사용했다.

| 점검 | 확인 결과 |
| --- | --- |
| 실제 전사 | b5454 CPU와 다국어 tiny, Radeon Vulkan과 다국어 small 각각에서 인증된 준비 상태와 한국어 연속 전사 두 건을 확인했다. 인증 누락은 401, 잘못된 기록 동의는 400이었다. |
| VAD | [VadChecks.cs](../../../tools/voice_services/windows/tests/worker/VadChecks.cs)로 두 런타임에서 DC, 60 Hz, 440 Hz, 백색 잡음, 팬 소음의 빈 응답과 저음량 한국어 두 건의 예상 단어를 확인했다. |
| 합성과 전사 연계 | Vulkan에서 Qwen3-TTS Sohee 네 감정의 합성 문구를 문장부호를 제외하고 그대로 인식했다. Piper Plus 여섯 화자의 기본 어조는 모두 예상 단어를 포함했고 두 화자에서 어미 한 곳이 다르게 인식됐다. |
| 진단 | [EngineChecks.cs](../../../tools/voice_services/windows/tests/worker/EngineChecks.cs)에서 만료와 중복 시작, 기록 구간이 바뀐 발화, 단독 계정 ACL과 일반 상속 폴더 거부, 원문·무음과 길이 보존을 확인했다. |
| WinUI 설치본 | [Smoke-Tray.ps1](../../../tools/voice_services/windows/tests/Smoke-Tray.ps1)로 빈 폴더에 x64 ZIP을 설치해 CPU와 Vulkan에서 각각 검사했다. CLI의 오래된 설정 버전 거부, 백그라운드 시작, 상태 확인, 재시작과 종료를 검증했다. 동의 거부, 허용, 기존 경로 순서로 보낸 세 건 중 명시적으로 허용한 한 건만 기록됐다. |

[운영 전 점검](TODO.md)에 실제 장치와 통화에서 확인할 조건을 정리했다.
