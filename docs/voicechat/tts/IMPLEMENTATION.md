# 한국어 TTS 워커 구현 기록

운영·설치 명령은 [TTS 워커 안내](../../../tools/voice_services/README-tts.md)에 있다. 구현 진입점은 `tools/voice_services/service_tts.py`다.

| 결정 | 이유 |
| --- | --- |
| 같은 인증 HTTP 계약에 CLOVA Premium과 Qwen CustomVoice를 연결한다. | 두 봇이 원격 워커를 공유하고, GPU 패키지는 로컬 추론을 선택한 워커에만 설치할 수 있다. |
| 한 번에 한 건만 합성하며 두 봇이 분당 한도를 공유한다. | 이미 시작한 GPU 추론이나 과금 요청이 HTTP 타임아웃 뒤 중복 실행되는 것을 제한한다. |
| 성공 음성을 모노 PCM16 WAV, 8 MiB와 120초 이내로 제한한다. | 정상 합성된 음성을 Cog가 길이 때문에 버리던 31초 사례를 방지한다. |
| CLI와 자동 실행기가 같은 `Config.from_env()`와 `--check-config`를 사용한다. | 검증 결과를 재현할 수 있고 모델 준비나 과금 없이 구성 오류를 찾을 수 있다. |
| 토큰·공급자 키는 시작 시 운영자가 지정한 일반 파일에서만 읽는다. | 명령행과 환경 설정에는 경로만 남는다. 워커가 공유 설정이나 비밀 파일을 쓰지 않으므로 다른 사용자의 편집도 보존한다. |

## 선택형 모델 로딩

`qwen-tts==0.1.1`은 모델·프로세서·음성 토크나이저를 별도로 초기화한다. 따라서 워커가 먼저 공식 커밋의 파일 11개를 같은 스냅샷에 준비하고, 필요한 파일이 모두 있는지 확인한 뒤 그 로컬 경로를 로더에 전달한다. 온라인 최초 준비와 오프라인 기동 모두 모의 파일로 검사했다. 공식 JSON 구성 7개의 외부 로딩 설정을 확인했고 원격 코드나 다른 저장소 경로 지정은 발견하지 못했다. [고정한 모델 커밋](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice/tree/0c0e3051f131929182e2c023b9537f8b1c68adfe)

PyTorch와 torchaudio를 2.10.0으로 맞춰 해당 체크포인트 보안 권고의 수정 버전을 사용한다. Qwen 패키지가 요구하는 Transformers 4.57.3은 모델 구성 관련 권고의 영향 범위에 있다. 고정된 공식 구성과 safetensors만 허용하고 워커 계정이 통제하는 캐시에서 로드한다. 이 조치는 배포 시 읽는 모델의 출처를 제한한다. 라이브러리 자체의 수정 버전 도입은 [후속 검증](TODO.md)에 남겼다. [PyTorch 권고](https://github.com/advisories/GHSA-63cw-57p8-fm3p) · [Transformers 권고](https://github.com/advisories/GHSA-29pf-2h5f-8g72)

## 검증 기록

Windows Python 3.11의 독립된 기본 환경과 전체 선택 의존성을 설치한 CPU 환경에서 `python -m unittest discover -s tools/voice_services/tests -p test_service_tts.py -v`를 실행했다. 기본 환경에서는 15개가 통과했고 NumPy 선택 테스트 1개를 건너뛰었다. PyTorch·torchaudio 2.10.0 CPU 환경에서는 16개 모두 통과했다. 두 환경의 `python -m pip check`도 통과했다.

- 인증·요청 한도·네 감정의 CLOVA 폼·상류 오류와 로그 비노출·타임아웃 후 슬롯 보존을 로컬 HTTP mock으로 검증했다.
- 31초·120초 WAV 수락과 120초를 한 프레임 초과한 WAV 거부, Qwen 모의 파형의 PCM16 범위를 확인했다.
- 파일 입력은 LF·CRLF·마지막 개행 없음, 빈 값·여러 줄·비 ASCII·누락·원문 환경 변수와의 충돌을 확인했다. 검증 전용 CLI에서는 백엔드를 생성하지 않는다.
- 실제 Hub 라이브러리를 오프라인으로 실행해 임시 모의 스냅샷을 찾고, 모델 로더만 mock으로 교체해 PCM16 WAV 생성을 확인했다. 직접 CLI 실행에서도 설정 검사 성공·실패와 인증된 health 200을 확인했다.
- 설치 예시에 쓰는 기본·Qwen 가상환경과 비밀 파일 디렉터리가 저장소의 기존 Git 제외 규칙에 포함되는지 `git check-ignore --no-index`로 확인했다.
- 초기 기능 커밋과 공개 PR 설명에서 개인 장비를 특정할 수 있는 문구를 발견해 현재 문서와 PR 설명에서 일반화했다. 초기 커밋 이력은 보존했다. 변경분의 자격 증명 문자열은 모의 값으로 확인했다.

실제 환경에서 확인할 항목은 [후속 검증](TODO.md)에 정리했다.
