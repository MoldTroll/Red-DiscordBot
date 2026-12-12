# Windows Qwen3-TTS 모델 준비

WinUI 트레이의 TTS `Local` 프로필은 C# 워커가 [qwentts.cpp](https://github.com/ServeurpersoCom/qwentts.cpp/tree/2edb35f87b709a070b2d5379f77e5c52a1daa585)의 `qwen.dll`을 직접 호출한다. 모델은 [Serveurperso의 고정 GGUF 변환본](https://huggingface.co/Serveurperso/Qwen3-TTS-GGUF/tree/b7ee2e8c7459c3bea99da23e3d178125a7d1713c)을 사용한다. 기존 PyTorch용 safetensors 캐시는 그대로 둔다. 이 캐시와 별도로 GGUF를 준비해야 한다.

## 설치와 설정

1. ZIP의 `WINDOWS.md`에 따라 TTS를 설치한 뒤 설치 루트에서 워커 실행 계정으로 PowerShell을 연다. 워커 계정과 운영자만 캐시 폴더를 변경할 수 있게 한다.
2. 기본 화자만 필요하면 `.\Prepare-Qwen.ps1`을 실행한다. 캐릭터를 만들거나 기존 캐릭터로 말하게 하려면 `.\Prepare-Qwen.ps1 -IncludeCharacters`를 사용한다. 두 명령을 순서대로 실행해도 검증에 통과한 파일은 다시 받지 않는다.
3. 트레이의 **음성 합성**에서 Qwen3-TTS와 화자를 선택하고 **연결 및 인증**에서 봇과 공유할 토큰 파일을 지정한 뒤 저장하고 재시작한다. 기본 화자는 `Sohee`다. 인증한 `GET /health`가 성공하면 `README-tts.md`의 **봇 연결과 HTTP 확인**에 있는 짧은 합성 요청으로 소리를 확인한다.

| 구성 | 파일 | 전체 용량 |
| --- | --- | --- |
| 기본 화자 | 1.7B CustomVoice Q8_0과 12 Hz BF16 토크나이저 | 약 2.4 GB |
| 기본 화자와 캐릭터 | 위 두 파일에 1.7B VoiceDesign Q8_0과 Base Q8_0 추가 | 약 6.5 GB |

캐시 루트는 기본적으로 사용자 홈의 `.cache/huggingface`다. 다른 위치를 쓰려면 준비 명령의 `-CacheRoot`와 트레이 설정의 `HF_HOME`에 같은 폴더를 지정한다. 실제 파일은 그 아래의 `redvoice/qwen-1.7b-gguf`에 둔다. 상대 경로를 사용할 때는 준비 명령과 워커의 작업 디렉터리를 설치 루트로 통일한다.

오프라인 설치에는 다른 장비에서 위 명령으로 준비한 GGUF 파일을 폴더 하나에 모아 옮긴다. 아래 예시는 기본 캐시 루트에 캐릭터까지 설치한다.

```powershell
$env:HF_HUB_OFFLINE = '1'
.\Prepare-Qwen.ps1 -SourceDirectory .\models -IncludeCharacters
```

준비 명령은 원본과 기존 파일의 SHA-256을 검사한다. 중단된 경우 명령을 다시 실행한다. 기존 파일이 손상되었으면 워커를 중지하고 해당 파일만 다른 위치로 옮긴 뒤 재실행한다. 워커는 매번 로드할 모델의 SHA-256을 확인하며 실행 중 모델을 내려받지 않는다. 준비 명령에는 서비스 토큰이 필요 없다.

기본 빌드는 CPU용이다. CUDA 또는 Vulkan으로 빌드한 ZIP은 해당 드라이버와 호환 런타임이 필요하다. 워커는 `desktop/worker`와 Windows 시스템 폴더에서 DLL을 찾는다. GPU 빌드가 해당 장치에서 실제로 실행되는지는 별도로 확인한다.

## 화자와 감정

`TTS_BACKEND=qwen`에서 `TTS_QWEN_SPEAKER`는 `Sohee`, `Vivian`, `Serena`, `Uncle_Fu`, `Dylan`, `Eric`, `Ryan`, `Aiden`, `Ono_Anna` 중 하나다. 한국어를 명시하고 [CustomVoice](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice)에 기존 네 감정 지시를 전달한다. 봇이 지정할 수 있는 값은 `neutral`, `happy`, `sad`, `angry`다. 양자화 방식과 샘플링으로 인해 같은 문장의 억양과 길이는 달라질 수 있다.

캐릭터를 만들면 VoiceDesign이 설명에 맞는 기준 음성을 생성한다. `TTS_BACKEND=qwen-character`에서는 `TTS_QWEN_CHARACTER`에 저장한 캐릭터 ID를 지정한다. Base가 시작할 때 기준 음성과 대사를 분석하고 그 말투를 재사용한다. 기본 감정은 기준 음성의 말투를 그대로 사용한다. 기쁨·슬픔·분노에는 기존 가속 워커처럼 지시를 추가한다. 이 기능은 고정된 네이티브 라이브러리의 기준 대사·화자 임베딩·음성 코드가 있는 경우에만 켰다. 캐릭터 감정은 실험적이며 문장에 따라 음색과 억양이 달라질 수 있다. 음높이와 속도 보정이 필요한 캐릭터는 SoX로 합성 후 보정하므로 WAV로만 응답한다. 기본 화자와 보정 없는 캐릭터는 요청에 따라 24 kHz 모노 PCM16 스트림 또는 WAV로 응답한다.

사람과 위임받은 자동화 모두 같은 설치 루트와 캐시를 사용한다. CLI와 MCP에서 설정을 바꾸기 전에 현재 설정 버전을 읽고 변경할 항목만 전달한다. 버전 충돌 시 최신 설정을 다시 확인한다. 인증에는 파일 경로만 전달한다. 사용하는 장비에서 긴 문장이 제한 시간을 넘기면 답변 길이를 줄이거나 클라이언트와 워커의 제한 시간을 함께 점검한다.
