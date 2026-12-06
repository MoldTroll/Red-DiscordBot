# Windows 음성 앱 릴리스

STT·TTS WinUI 앱은 [MoldTroll/Red-DiscordBot의 GitHub Releases](https://github.com/MoldTroll/Red-DiscordBot/releases)에서 업데이트를 찾습니다. 공개 배포 승인을 받은 앱과 아키텍처만 게시하세요. 일반 Red 릴리스의 **Latest** 표시를 유지하기 위해 음성 앱에는 항상 `--latest=false`를 지정합니다.

## 버전과 배포 대상

태그는 `redvoice-vX.Y.Z`입니다. 각 숫자는 0~65534이며 앞에 불필요한 0을 붙이지 않습니다. 이미 공개한 태그나 파일을 교체하지 말고 수정본에는 더 높은 버전을 사용하세요.

| 앱 | x64 | ARM64 |
| --- | --- | --- |
| STT | `RedVoiceSTT-win-x64.zip` | `RedVoiceSTT-win-arm64.zip` |
| TTS | `RedVoiceTTS-win-x64.zip` | `RedVoiceTTS-win-arm64.zip` |

한 릴리스에 표의 파일 중 일부만 올려도 됩니다. 앱은 최근 릴리스 100개에서 현재 앱과 프로세스 아키텍처에 맞는 ZIP이 있는 가장 높은 버전을 찾습니다. 현재 버전 이하, 초안, 시험판, 400 MiB를 초과한 파일과 GitHub의 SHA-256 `digest`가 없는 파일은 제외합니다.

## 빌드와 검토

캐릭터 기능을 처음 배포하는 TTS 릴리스 노트에는 Local·Piper·CLOVA 모두 [한 번의 수동 교체](WINDOWS.md#새-버전-알림과-업데이트)가 필요하다고 안내하세요. 이전 업데이터는 `voice_character.py`가 들어 있는 ZIP을 거부합니다.

Windows와 .NET 10 SDK가 필요합니다. 승인된 커밋을 새로 체크아웃한 저장소 루트에서 실행하세요. 아래는 x64 STT와 TTS를 함께 배포하는 예입니다.

```powershell
$version = '0.1.1'
$tag = "redvoice-v$version"
$repo = 'MoldTroll/Red-DiscordBot'
$out = ".\dist\$tag\x64"
.\tools\voice_services\windows\Build-VoiceTray.ps1 -WinUI -Version $version -Role All -Architecture x64 -OutputDirectory $out
$assets = @("$out\RedVoiceSTT-win-x64.zip", "$out\RedVoiceTTS-win-x64.zip")
```

- 한 앱만 배포하려면 `-Role STT` 또는 `-Role TTS`를 지정하고 `$assets`에도 해당 ZIP만 남깁니다. ARM64는 `-Architecture arm64`와 별도 출력 폴더를 지정해 빌드한 다음 필요한 ZIP 경로를 `$assets`에 추가합니다.
- whisper.cpp 신규 설치를 지원하려면 STT 빌드에 `-WithWhisperCpp`를 추가합니다. 기존 설치본 업데이트는 설치된 네이티브 DLL과 VAD 모델을 유지합니다.
- x64 Vulkan 설치본을 갱신할 ZIP에는 두 엔진의 워커와 의존성 목록이 필요합니다. `desktop/voice_update.py`의 첫 4096바이트 안에 있는 `STT_VULKAN_ABI = 1`은 b5454 어댑터의 장치 번호 2와 엔진별 모델 경로를 계속 지원한다는 선언입니다. 해당 호환성이 깨지면 이 값을 변경하고 수동 설치 절차를 제공하세요. 게시 전에는 기존 어댑터와 실제 GPU로 전환 및 전사를 검증하세요.
- `-Version`을 생략한 WinUI 빌드는 버전 `0.1.0`과 기존 파일명 `RedVoiceSTT.zip`, `RedVoiceTTS.zip`을 사용합니다. 게시용 빌드에는 버전을 명시해야 하며, 저장소에 포함된 워커를 사용해야 합니다.

ZIP을 각각 새 폴더에 풀어 아래 항목을 확인하세요.

1. 최상위에 설치 스크립트와 해당 역할의 워커·의존성 목록이 있습니다. `desktop`에는 실행 파일, `voice_update.py`, `voice-release.json`이 있습니다. JSON의 `version`, `role`, `arch`가 태그와 ZIP 이름에 맞고 앱 어셈블리 버전은 `X.Y.Z.0`입니다.
2. 토큰·인증서·개인 키, `secrets`, 사용자 설정, 로그, 녹음, 모델 캐시, `.venv`가 들어 있지 않습니다. 설치 폴더를 직접 압축하지 마세요. 포함된 코드와 리소스의 배포 허가 및 라이선스도 확인하세요.
3. [Windows 설치 안내](WINDOWS.md)에 따라 대상 아키텍처의 별도 시험 환경에서 설치, 앱 실행, 워커 시작·종료를 확인합니다. 의존성이나 네이티브 구성 요소가 바뀌어 수동 설치가 필요하면 릴리스 노트에 절차를 적습니다.

## GitHub에 게시하기

GitHub CLI에 게시 권한이 있는 계정으로 로그인합니다. `origin`이 위 저장소를 가리키고 `HEAD`가 검토한 빌드 커밋인지 확인하세요. 같은 PowerShell 세션에서 아래 명령을 한 줄씩 실행하고 오류가 나면 중단하세요. 태그를 푸시하면 릴리스가 초안 상태여도 태그 자체는 공개됩니다.

```powershell
git tag -a $tag -m "Windows 음성 앱 $version 배포"
git push origin "refs/tags/$tag"
gh release create $tag @assets --repo $repo --verify-tag --draft --latest=false --title "RedVoice $version" --notes "Windows 음성 앱 $version"
```

초안에 변경 사항과 지원하는 앱·아키텍처를 기록하세요. 검토한 로컬 ZIP과 GitHub에 올라간 파일의 이름, 크기, SHA-256이 모두 일치하는지 확인합니다.

```powershell
$releases = gh api "repos/$repo/releases?per_page=100" | ConvertFrom-Json
$draft = @($releases | Where-Object { $_.draft -and $_.tag_name -ceq $tag })
if ($draft.Count -ne 1 -or $draft[0].assets.Count -ne $assets.Count) { throw '초안 또는 파일 목록을 확인하세요.' }
foreach ($path in $assets) {
    $file = Get-Item -LiteralPath $path -ErrorAction Stop
    $hash = (Get-FileHash -LiteralPath $path -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant()
    $uploaded = @($draft[0].assets | Where-Object { $_.name -ceq $file.Name })
    if ($uploaded.Count -ne 1 -or $uploaded[0].state -cne 'uploaded' -or
        $uploaded[0].size -ne $file.Length -or $uploaded[0].digest -cne "sha256:$hash") {
        throw "업로드한 파일을 확인하세요. $($file.Name)"
    }
}
```

해시 대조는 파일이 동일한지 확인합니다. 게시자의 신원과 코드의 안전성은 별도로 검토해야 합니다. 검증에 실패하거나 승인되지 않은 파일이 있으면 게시하지 마세요. 검토가 끝나면 다음 명령으로 공개합니다.

```powershell
gh release edit $tag --repo $repo --draft=false --latest=false
```

공개 후에는 이전 버전의 시험용 앱에서 업데이트를 확인하고, 표시된 버전과 파일이 맞을 때만 설치를 승인하세요.
