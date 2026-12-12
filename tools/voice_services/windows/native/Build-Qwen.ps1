#requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('x64', 'arm64')][string] $Architecture,
    [Parameter(Mandatory)][string] $OutputDirectory,
    [ValidateSet('CPU', 'CUDA', 'Vulkan')][string] $Device = 'CPU'
)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/../Invoke-VoiceBuild.ps1"
$cmake = Get-VoiceCMake
$out = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDirectory)
$source = Join-Path $out 'source'
$build = Join-Path $out 'build'
$commit = '2edb35f87b709a070b2d5379f77e5c52a1daa585'
$platform = if ($Architecture -eq 'arm64') { 'ARM64' } else { 'x64' }

function Invoke-QwenGit {
    & git -C $source -c core.autocrlf=false @args
    if ($LASTEXITCODE) { throw 'Cannot prepare qwentts.cpp sources.' }
}
if (Test-Path -LiteralPath $source) { throw 'Use a fresh output folder.' }
[void][IO.Directory]::CreateDirectory($source)
Invoke-QwenGit init --quiet
Invoke-QwenGit fetch --quiet --no-tags --depth 1 https://github.com/ServeurpersoCom/qwentts.cpp.git $commit
Invoke-QwenGit checkout --quiet --detach $commit
Invoke-QwenGit submodule update --init --depth 1 ggml

# 이전 가속 워커처럼 기준 대사·화자 임베딩·음성 코드가 모두 있을 때만 Base에 감정 지시를 보낸다.
# 이 버전의 prompt-builder는 기준 음성 앞에 지시를 넣을 수 있지만 공개 진입점은 이를 거부한다.
$api = Join-Path $source 'src/qwen.cpp'
$content = [IO.File]::ReadAllText($api)
$guard = 'if (params->instruct && mt == "base")'
if (!$content.Contains($guard)) { throw 'Unexpected Qwen voice clone parameters.' }
$clone = 'params->ref_spk_emb && params->ref_spk_dim > 0 && params->ref_codes && params->ref_T > 0 && params->ref_text && params->ref_text[0]'
[IO.File]::WriteAllText($api, $content.Replace($guard, ('if (params->instruct && mt == "base" && !(' + $clone + '))')))

# MSVC가 오류 메시지의 __FILE__에 넣는 빌드 계정과 작업 트리 경로를 배포하지 않는다.
foreach ($relative in 'include/ggml.h', 'src/ggml-cuda/common.cuh',
        'src/ggml-vulkan/ggml-vulkan.cpp', 'src/ggml-vulkan/ggml-vulkan-types.h') {
    $file = Join-Path $source "ggml/$relative"
    $content = [IO.File]::ReadAllText($file)
    if (!$content.Contains('__FILE__')) { throw 'Unexpected GGML diagnostic source.' }
    [IO.File]::WriteAllText($file, $content.Replace('__FILE__', ('"ggml/' + $relative + '"')))
}

# 고정 버전 GGML의 Apple 링커 검사는 MSVC에 잘못된 플래그를 전달하므로 Windows 소스에서만 생략한다.
$cmakeFile = Join-Path $source 'ggml/src/CMakeLists.txt'
$content = [IO.File]::ReadAllText($cmakeFile)
$start = $content.IndexOf('# this version of Apple ld64 is buggy')
$end = $content.IndexOf('# architecture specific')
if ($start -lt 0 -or $end -le $start) { throw 'Unexpected GGML linker check.' }
[IO.File]::WriteAllText($cmakeFile, $content.Remove($start, $end - $start))

# 정적 GGML 등록만 사용한다. 설치 루트와 외부 경로에서 추가 플러그인을 탐색하지 않는다.
$backend = Join-Path $source 'src/backend.h'
$content = [IO.File]::ReadAllText($backend)
if (!$content.Contains('ggml_backend_load_all();')) { throw 'Unexpected GGML loading code.' }
[IO.File]::WriteAllText($backend, $content.Replace('ggml_backend_load_all();', ''))

# MSVC에서 사용하지 않는 pthread 탐색용 실패 빌드는 생략한다. GGML은 워커 DLL에 정적으로 연결한다.
$options = @('-DGIT_EXE=OFF', '-DGGML_BUILD_COMMIT=ef4555b-redvoice', '-DQWEN_SHARED=ON', '-DBUILD_SHARED_LIBS=OFF', '-DGGML_NATIVE=OFF', '-DGGML_AVX512=OFF',
    '-DGGML_OPENMP=OFF', '-DGGML_CCACHE=OFF', '-DCMAKE_HAVE_LIBC_PTHREAD=0',
    '-DCMAKE_HAVE_PTHREADS_CREATE=0', '-DCMAKE_HAVE_PTHREAD_CREATE=0')
if ($Device -eq 'CUDA') { $options += '-DGGML_CUDA=ON' }
if ($Device -eq 'Vulkan') { $options += '-DGGML_VULKAN=ON' }
Invoke-VoiceBuild $cmake (@('-S', $source, '-B', $build, '-A', $platform) + $options)
Invoke-VoiceBuild $cmake @('--build', $build, '--config', 'Release', '--target', 'qwen', '--parallel', '8')
$library = Join-Path $build 'Release/qwen.dll'
$bytes = [IO.File]::ReadAllBytes($library)
foreach ($encoding in [Text.Encoding]::UTF8, [Text.Encoding]::Unicode) {
    $binary = $encoding.GetString($bytes).Replace('\', '/')
    if ($binary.IndexOf($out.Replace('\', '/'), [StringComparison]::OrdinalIgnoreCase) -ge 0) {
        throw 'Build path found in qwen.dll.'
    }
}
Copy-Item -LiteralPath $library -Destination $out
Copy-Item -LiteralPath (Join-Path $source 'LICENSE') -Destination (Join-Path $out 'qwen-LICENSE.txt')
Copy-Item -LiteralPath (Join-Path $source 'ggml/LICENSE') -Destination (Join-Path $out 'ggml-LICENSE.txt')
