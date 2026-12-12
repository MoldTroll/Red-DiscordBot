#requires -Version 5.1
[CmdletBinding()]
param(
    [string] $CacheRoot = $env:HF_HOME,
    [string] $SourceDirectory,
    [switch] $IncludeCharacters
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
if (-not $CacheRoot) {
    $CacheRoot = Join-Path ([Environment]::GetFolderPath('UserProfile')) '.cache/huggingface'
}
$root = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($CacheRoot)
$folder = Join-Path $root 'redvoice/qwen-1.7b-gguf'
$revision = 'b7ee2e8c7459c3bea99da23e3d178125a7d1713c'
$source = "https://huggingface.co/Serveurperso/Qwen3-TTS-GGUF/resolve/$revision"
$files = [ordered]@{
    'qwen-tokenizer-12hz-BF16.gguf' = 'cc04d7352ff4cb339435cdccf59cf38e6e92f3cf789bc94a6a1b467093bafa18'
    'qwen-talker-1.7b-customvoice-Q8_0.gguf' = 'cab2cff67a0a557310febe558dc83076b28ed790e491867eb2751759f4cd89fa'
}
if ($IncludeCharacters) {
    $files['qwen-talker-1.7b-base-Q8_0.gguf'] = '4b9a33a236908dd9435a42f7a396e38038329d053b704342a6413c08544c4fda'
    $files['qwen-talker-1.7b-voicedesign-Q8_0.gguf'] = '575610ab1ddcca4dca6bd9a64bcd859d93bbad8764f9cab24e1dbc0c51f62276'
}

[void][IO.Directory]::CreateDirectory($folder)
foreach ($name in $files.Keys) {
    $target = Join-Path $folder $name
    if (Test-Path -LiteralPath $target) {
        $item = Get-Item -LiteralPath $target -Force
        if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
            (Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash -ne $files[$name]) {
            throw "기존 모델이 손상되었거나 링크입니다. 파일을 확인하세요. $name"
        }
        Write-Output "모델 확인 완료 $name"
        continue
    }

    # 같은 계정의 다른 설치가 먼저 끝났더라도 기존 파일을 교체하지 않는다.
    $partial = Join-Path $folder ([Guid]::NewGuid().ToString('N') + '.partial')
    try {
        Write-Output "모델 준비 중 $name"
        if ($SourceDirectory) {
            Copy-Item -LiteralPath (Join-Path $SourceDirectory $name) -Destination $partial
        } elseif ($env:HF_HUB_OFFLINE -in '1', 'true', 'yes', 'on') {
            throw '오프라인 모드에서는 -SourceDirectory로 준비된 GGUF 폴더를 지정하세요.'
        } else {
            Invoke-WebRequest -UseBasicParsing -Uri "$source/$name" -OutFile $partial
        }
        if ((Get-FileHash -LiteralPath $partial -Algorithm SHA256).Hash -ne $files[$name]) {
            throw "SHA-256 불일치 $name"
        }
        [IO.File]::Move($partial, $target)
    } finally {
        if ([IO.File]::Exists($partial)) { Remove-Item -LiteralPath $partial -Force }
    }
}
