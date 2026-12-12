# 한국어 TTS 워커 구현 기록

운영·설치 명령은 [TTS 워커 안내](../../../tools/voice_services/README-tts.md)에 있다. Windows 트레이의 진입점은 `tools/voice_services/windows/worker/Program.cs`다. 기존 Linux용 Python 워커는 별도 실행 경로로 유지한다.

## Windows C# 워커

인증된 `GET /health`와 `POST /synthesize`를 유지해 기존 봇과 MoldVoiceBot이 같은 워커를 공유한다. 요청은 8 KiB 이내, 공백 제거 후 유니코드 1~200자와 네 감정 중 하나를 받는다. 워커마다 한 번에 한 건을 처리하며 분당 한도는 봇 간에 공유한다. 합성 중 취소되면 네이티브 작업이 끝나야 슬롯을 반환한다. 부분 전송에 실패하면 PCM 종료 표시를 생략하고 연결을 닫아 불완전한 합성과 정상 완료를 구분한다.

| 경로 | 구현 결정 |
| --- | --- |
| Qwen3-TTS | [고정한 qwentts.cpp ABI 6](https://github.com/ServeurpersoCom/qwentts.cpp/blob/2edb35f87b709a070b2d5379f77e5c52a1daa585/src/qwen.h)과 [GGUF 1.7B](../../../tools/voice_services/windows/worker/README-qwen.md)를 사용한다. 설정은 화자·파일 이름·크기를 확인한다. 워커는 공유 읽기 잠금을 유지하면서 SHA-256을 검증한 후 DLL에 경로를 전달한다. |
| 기본 화자 | 아홉 화자 이름과 네 감정 지시를 유지한다. 언어는 한국어로 고정한다. 24 kHz 모노 PCM16을 합성하면서 보내거나 동일한 출력으로 WAV를 구성한다. |
| 캐릭터 | VoiceDesign으로 기준 WAV를 생성한다. Base의 화자 임베딩과 음성 코드는 시작할 때 추출한다. 기준 대사를 함께 사용하며 워커가 종료되면 모델과 함께 해제한다. 기본 말투는 기준 음성에서 가져온다. 고정 qwentts.cpp의 `prompt-builder.h`에서 지시 토큰과 기준 음성 입력을 함께 처리하므로 기준 대사·화자 임베딩·음성 코드가 모두 있을 때만 Base 지시를 허용했다. 기존 가속 모드와 같은 기쁨·슬픔·분노 지시를 사용하며 캐릭터의 감정 표현은 실험적이다. 음높이·속도 보정을 요청할 때만 SoX로 처리한 WAV를 보낸다. |
| Piper Plus | [watchpen의 Piper Plus](https://github.com/wacthpen/piper-plus) 모델·설정·공명표를 검증하고 ONNX Runtime으로 실행한다. 자모와 감정 벡터는 C#에서 계산한다. 비상업용으로만 무료이며 상업적 사용에는 저작자의 사전 허가가 필요하다. |
| CLOVA Premium | 자격 증명 파일을 기동할 때 읽고 HTTP로 공급자에 직접 요청한다. 자동 리디렉션과 프록시를 끈다. 외부 합성은 과금될 수 있다. |

### Windows 검증

Windows x64에서 Incredibuild로 Release 검사 프로그램을 컴파일했다. Windows PowerShell 5.1로 토크나이저 다운로드와 기존 모델 검증을 실행했다. 오프라인 준비 명령으로 GGUF 네 개를 검증해 한글 경로에 설치했다. 별도 캐시에서 오프라인 모드의 누락 파일 거부와 손상된 기존 파일 보존을 확인했다.

- CPU에서 아홉 기본 화자 모두 한국어 입력으로 무음이 아닌 24 kHz WAV를 생성했다. Sohee로 같은 문장을 네 감정으로 합성한 결과 길이는 3.04~3.52초였다. 16 kHz 모노로 변환한 네 결과 모두 Vulkan의 whisper.cpp 다국어 small에서 구두점을 제외하고 원문과 일치했다.
- 첫 PCM 블록 3,840바이트를 받은 뒤 취소하고 같은 모델로 다시 합성했다. 고정 지시가 한국어 대사에 섞여 읽히지 않는 것도 확인했다. 과거 PyTorch 출력과 파형이 같다는 보장은 없다.
- `windows/tests/worker/QwenChecks.cs`의 선택 검사를 실행해 첫 블록 취소 후 기본 화자의 네 감정 WAV 생성과 VoiceDesign 음성을 기준으로 한 Base 캐릭터의 네 감정 WAV 생성을 확인했다. 전용 검사에서 기본 화자와 캐릭터의 감정별 지시가 일치하고 캐릭터의 기본 감정에는 추가 지시가 없는지 대조했다. 재검증 시 검사 실행 파일 옆에 해당 아키텍처의 `qwen.dll`을 두고 `HF_HOME`을 준비한 캐시로 맞춘다. 기본 화자는 `REDVOICE_CHECK_QWEN=1`, 캐릭터는 `REDVOICE_CHECK_QWEN_CHARACTER=1`로 켠다. 검사는 Discord와 유료 합성 API에 연결하지 않는다.
- [Prepare-Piper.ps1](../../../tools/voice_services/windows/worker/Prepare-Piper.ps1)로 검증한 모델을 다시 열어 여섯 화자와 네 감정 조합의 미리듣기 24개를 생성했다. 실제 C# 워커에서 소라 화자의 네 감정을 HTTP로 요청해 각각 22,050 Hz 모노 PCM16 WAV를 확인했다. [EngineChecks.cs](../../../tools/voice_services/windows/tests/worker/EngineChecks.cs)는 모델 없이 입력 정규화, 문장 길이 제한, 공명 벡터 배치와 같은 크기의 손상 파일 거부를 검사한다.
- WinUI x64 ZIP의 Piper 프로필로 설정 검사, 버전 충돌 거부, 백그라운드 기동, 인증된 WAV 합성, 재시작과 종료를 확인했다.

설치 ZIP은 PowerShell 7.4 이상에서 저장소 루트를 기준으로 검사한다. `-PiperDirectory`에는 모델과 설정·공명표를 준비한 폴더를 지정한다. 검사 중 필요한 세 파일만 임시 설치본에 복사하며 기존 설정이나 토큰을 사용하지 않는다.

```powershell
./tools/voice_services/windows/tests/Smoke-Tray.ps1 -TtsZip ./dist/voice-winui/RedVoiceTTS.zip `
    -PiperDirectory ../example-models/piper-plus
```

## 기존 Linux용 Python 워커

진입점은 `tools/voice_services/service_tts.py`다. 이 절의 Python 의존성과 과거 검증 결과는 기존 워커에만 해당한다.

| 결정 | 이유 |
| --- | --- |
| 같은 인증 HTTP 계약에 CLOVA Premium과 Qwen CustomVoice를 연결한다. | 두 봇이 원격 워커를 공유하고, GPU 패키지는 로컬 추론을 선택한 워커에만 설치할 수 있다. |
| 한 번에 한 건만 합성하며 두 봇이 분당 한도를 공유한다. | 이미 시작한 GPU 추론이나 과금 요청이 HTTP 타임아웃 뒤 중복 실행되는 것을 제한한다. |
| 성공 음성을 모노 PCM16 WAV, 8 MiB와 120초 이내로 제한한다. | 정상 합성된 음성을 Cog가 길이 때문에 버리던 31초 사례를 방지한다. |
| CLI와 자동 실행기가 같은 `Config.from_env()`와 `--check-config`를 사용한다. | 검증 결과를 재현할 수 있고 모델 준비나 과금 없이 구성 오류를 찾을 수 있다. |
| 토큰·공급자 키는 시작 시 운영자가 지정한 일반 파일에서만 읽는다. | 명령행과 환경 설정에는 경로만 남는다. 워커가 공유 설정이나 비밀 파일을 쓰지 않으므로 다른 사용자의 편집도 보존한다. |

### 선택형 모델 로딩

`qwen-tts==0.1.1`은 모델·프로세서·음성 토크나이저를 별도로 초기화한다. 따라서 워커가 먼저 공식 커밋의 파일 11개를 같은 스냅샷에 준비하고, 필요한 파일이 모두 있는지 확인한 뒤 그 로컬 경로를 로더에 전달한다. 온라인 최초 준비와 오프라인 기동 모두 모의 파일로 검사했다. 공식 JSON 구성 7개의 외부 로딩 설정을 확인했고 원격 코드나 다른 저장소 경로 지정은 발견하지 못했다. [고정한 모델 커밋](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice/tree/0c0e3051f131929182e2c023b9537f8b1c68adfe)

PyTorch와 torchaudio를 2.10.0으로 맞춰 해당 체크포인트 보안 권고의 수정 버전을 사용한다. Qwen 패키지가 요구하는 Transformers 4.57.3은 모델 구성 관련 권고의 영향 범위에 있다. 고정된 공식 구성과 safetensors만 허용하고 워커 계정이 통제하는 캐시에서 로드한다. 이 조치는 배포 시 읽는 모델의 출처를 제한한다. 라이브러리 자체의 수정 버전 도입은 [후속 검증](TODO.md)에 남겼다. [PyTorch 권고](https://github.com/advisories/GHSA-63cw-57p8-fm3p) · [Transformers 권고](https://github.com/advisories/GHSA-29pf-2h5f-8g72)

### 이전 Python 워커 검증 기록

Windows Python 3.11의 독립된 기본 환경과 전체 선택 의존성을 설치한 CPU 환경에서 `python -m unittest discover -s tools/voice_services/tests -p test_service_tts.py -v`를 실행했다. 기본 환경에서는 15개가 통과했고 NumPy 선택 테스트 1개를 건너뛰었다. PyTorch·torchaudio 2.10.0 CPU 환경에서는 16개 모두 통과했다. 두 환경의 `python -m pip check`도 통과했다.

- 인증·요청 한도·네 감정의 CLOVA 폼·상류 오류와 로그 비노출·타임아웃 후 슬롯 보존을 로컬 HTTP mock으로 검증했다.
- 31초·120초 WAV 수락과 120초를 한 프레임 초과한 WAV 거부, Qwen 모의 파형의 PCM16 범위를 확인했다.
- 파일 입력은 LF·CRLF·마지막 개행 없음, 빈 값·여러 줄·비 ASCII·누락·원문 환경 변수와의 충돌을 확인했다. 검증 전용 CLI에서는 백엔드를 생성하지 않는다.
- 실제 Hub 라이브러리를 오프라인으로 실행해 임시 모의 스냅샷을 찾고, 모델 로더만 mock으로 교체해 PCM16 WAV 생성을 확인했다. 직접 CLI 실행에서도 설정 검사 성공·실패와 인증된 health 200을 확인했다.
- 설치 예시에 쓰는 기본·Qwen 가상환경과 비밀 파일 디렉터리가 저장소의 기존 Git 제외 규칙에 포함되는지 `git check-ignore --no-index`로 확인했다.
- 초기 기능 커밋과 공개 PR 설명에서 개인 장비를 특정할 수 있는 문구를 발견해 현재 문서와 PR 설명에서 일반화했다. 초기 커밋 이력은 보존했다. 변경분의 자격 증명 문자열은 모의 값으로 확인했다.

실제 환경에서 확인할 항목은 [후속 검증](TODO.md)에 정리했다.
