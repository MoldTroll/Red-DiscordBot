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

기존 Python 워커가 설치된 앱은 새 ZIP 구성을 인식하지 못합니다. C# 워커를 처음 배포할 때는 두 역할 모두 [Windows 설치 안내](WINDOWS.md)에 따라 별도 폴더에 새로 설치하고 설정과 모델 경로를 확인하도록 릴리스 노트에 적으세요. C# 워커 설치본끼리는 트레이의 **지금 업데이트**로 교체할 수 있습니다.

Windows, .NET 10 SDK와 Incredibuild가 필요합니다. 승인된 커밋을 새로 체크아웃한 저장소 루트에서 실행하세요. 아래는 x64 STT와 TTS를 함께 배포하는 예입니다.

```powershell
$version = '0.2.1'
$tag = "redvoice-v$version"
$repo = 'MoldTroll/Red-DiscordBot'
$out = ".\dist\$tag\x64"
.\tools\voice_services\windows\Build-VoiceTray.ps1 -WinUI -Version $version -Role All -Architecture x64 -OutputDirectory $out
$assets = @("$out\RedVoiceSTT-win-x64.zip", "$out\RedVoiceTTS-win-x64.zip")
```

- 한 앱만 배포하려면 `-Role STT` 또는 `-Role TTS`를 지정하고 `$assets`에도 해당 ZIP만 남깁니다. ARM64는 `-Architecture arm64`와 별도 출력 폴더를 지정해 빌드한 다음 필요한 ZIP 경로를 `$assets`에 추가합니다.
- STT 배포본의 `desktop/voice-release.json`에 있는 `whisperAbi` 값 1은 설치된 whisper.cpp 어댑터와 음성 감지 모델을 계속 사용할 수 있다는 선언입니다. 호환성이 깨지면 이 값을 변경하고 수동 설치 절차를 제공하세요. 게시 전에는 기존 어댑터와 실제 GPU로 전환 및 전사를 검증하세요.
- 게시용 빌드에는 `-Version`을 명시하세요. 예시의 버전을 게시 전에 사용하지 않은 상위 버전으로 바꾸세요.

각 ZIP을 `$out/RedVoiceSTT` 또는 `$out/RedVoiceTTS`라는 새 폴더에 풀어 아래 항목을 확인하세요.

1. 최상위에 설치 스크립트와 안내 문서가 있습니다. `desktop`에는 트레이 앱, `worker/RedVoice.Worker.exe`, `updater/RedVoice.Update.exe`, `voice-release.json`이 있습니다. JSON의 `version`, `role`, `arch`가 태그와 ZIP 이름에 맞고 앱 어셈블리 버전은 `X.Y.Z.0`입니다.
2. 토큰·인증서·개인 키, `secrets`, 사용자 설정, 로그, 녹음, 모델 캐시, Python 실행 환경과 스크립트가 들어 있지 않습니다. 설치 폴더를 직접 압축하지 마세요. 포함된 코드와 리소스의 배포 허가, `desktop/THIRD-PARTY-NOTICES.html`과 네이티브 라이브러리 고지도 확인하세요. `qwen.dll`을 비롯한 바이너리의 빌드 계정 경로도 검사합니다.
3. [Windows 설치 안내](WINDOWS.md)에 따라 대상 아키텍처의 별도 시험 환경에서 설치, 앱 실행, 워커 시작·종료를 확인합니다. 의존성이나 네이티브 구성 요소가 바뀌어 수동 설치가 필요하면 릴리스 노트에 절차를 적습니다.

## 업데이트 검증

빌드한 Windows x64 앱을 사용해 다음 검사를 실행하세요. 테스트는 모의 ZIP으로 파일 보호와 실패 복구를 확인하고 게시한 업데이트 도우미로 실제 설치 잠금과 승인 전 취소를 검사합니다. `--package` 검사는 각 배포 ZIP을 임시 폴더에서 검사하며 설치된 앱을 변경하지 않습니다.

```powershell
. ./tools/voice_services/windows/Invoke-VoiceBuild.ps1
$checks = 'tools/voice_services/windows/tests/updater'
Invoke-VoiceBuild dotnet.exe @('build', "$checks/UpdaterChecks.csproj", '-c', 'Release', '--disable-build-servers', '-p:UseSharedCompilation=false')
$program = "$checks/bin/Release/net10.0/UpdaterChecks.dll"
dotnet $program "$out/RedVoiceSTT/desktop/updater/RedVoice.Update.exe"
if ($LASTEXITCODE) { throw '도우미 검사 실패' }
foreach ($role in 'STT', 'TTS') {
    dotnet $program --package "$out/RedVoice$role-win-x64.zip" $role x64 $version
    if ($LASTEXITCODE) { throw "$role 배포본 검사 실패" }
}
```

최종 시험에서는 이전 버전과 같은 역할·아키텍처의 새 릴리스를 설치하세요. 승인 전에 취소하면 기존 트레이와 워커가 계속 실행되어야 합니다. 새 워커의 시작을 실패시켰을 때 이전 버전으로 돌아가고 설정·토큰·모델이 보존되는지 확인하세요. 워커 정지를 확인할 수 없으면 설치 루트의 `.voice-update-*` 폴더에 남은 백업을 보존하고, 해당 프로세스의 종료를 확인한 뒤 복구하세요.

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
