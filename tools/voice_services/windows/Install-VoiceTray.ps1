#requires -Version 5.1
[CmdletBinding()]
param(
    [string] $Destination,
    [string] $WorkerSource,
    [string] $Python = 'python.exe',
    [Alias('Profile')]
    [ValidateSet('CPU', 'CUDA', 'WhisperCppCPU', 'WhisperCppVulkan', 'SparkCUDA', 'CLOVA', 'Local', 'Piper')]
    [string] $WorkerProfile,
    [string] $Wheelhouse,
    [switch] $UseExistingVenv
)

$ErrorActionPreference = 'Stop'
$launchers = @(
    foreach ($name in 'STT', 'TTS') {
        foreach ($relative in "RedVoice$name.exe", "desktop/RedVoice$name.exe") {
            if (Test-Path -LiteralPath (Join-Path $PSScriptRoot $relative) -PathType Leaf) {
                [pscustomobject]@{ Role = $name; Relative = $relative }
            }
        }
    }
)
if ($launchers.Count -ne 1) {
    throw 'Run the installer from a ZIP extracted into its own role-specific directory.'
}

$role = $launchers[0].Role
$winUI = $launchers[0].Relative.StartsWith('desktop/')
if ($winUI) {
    $desktop = Join-Path $PSScriptRoot 'desktop'
    foreach ($asset in "RedVoice$role.dll", "RedVoice$role.runtimeconfig.json", "RedVoice$role.deps.json",
        "$role.ico", 'coreclr.dll', 'Microsoft.UI.Xaml.dll', 'App.xbf', "RedVoice$role.pri") {
        if (-not (Test-Path -LiteralPath (Join-Path $desktop $asset) -PathType Leaf)) {
            throw "Missing $asset. Extract the complete WinUI ZIP before installing."
        }
    }
}
$slug = $role.ToLowerInvariant()
$profiles = if ($role -eq 'STT') { 'CPU', 'CUDA', 'WhisperCppCPU', 'WhisperCppVulkan', 'SparkCUDA' } else { 'CLOVA', 'Local', 'Piper' }
if (-not $WorkerProfile) { $WorkerProfile = $profiles[0] }
if ($profiles -notcontains $WorkerProfile) {
    throw "Valid $role profiles are $($profiles -join ', ')."
}

# 확장 WinUI ZIP은 CPU·CUDA 기본값을 유지하면서 설정에서 Vulkan으로 전환하는 데 필요한 파일도 설치한다.
$dualStt = $winUI -and $WorkerProfile -in @('CPU', 'CUDA') -and (
    (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'silero-vad.psd1')) -or
    (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'RedVoiceWhisper-x64.dll'))
)
$nativeStt = $WorkerProfile -in @('WhisperCppCPU', 'WhisperCppVulkan', 'SparkCUDA')
if ($dualStt -or $nativeStt) {
    # Python 자동화가 PowerShell 7의 PSModulePath를 상속한 Windows PowerShell 5.1에서도 검증한다.
    Import-Module -Name (Join-Path $PSHOME 'Modules/Microsoft.PowerShell.Utility') -ErrorAction Stop
}
if ($winUI -and ($dualStt -or $WorkerProfile -eq 'WhisperCppVulkan')) {
    $deps = Get-Content -LiteralPath (Join-Path $desktop 'RedVoiceSTT.deps.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($deps.runtimeTarget.name -notlike '*/win-x64') {
        if ($WorkerProfile -eq 'WhisperCppVulkan') { throw 'WhisperCppVulkan requires the x64 WinUI ZIP.' }
        if ($deps.runtimeTarget.name -notlike '*/win-arm64') { throw 'Unknown WinUI architecture.' }
        $dualStt = $false
    }
}
$nativeStt = $nativeStt -or $dualStt
$manifests = @("requirements-${slug}.txt")
$files = @("service_${slug}.py")
if ($nativeStt) {
    if (-not $dualStt) { $manifests = @() }
    $manifests += 'requirements-stt-whispercpp.txt'
    $files += 'whisper_cpp_backend.py'
    $vadName = 'ggml-silero-v6.2.0.bin'
    $nativeAssets = @('whisper-LICENSE.txt', 'silero-LICENSE.txt', 'silero-vad.psd1')
    foreach ($asset in @($vadName) + $nativeAssets) {
        if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot $asset) -PathType Leaf)) {
            throw 'Use the STT ZIP built with -WithWhisperCpp for this profile.'
        }
    }
    $vad = Import-PowerShellDataFile -LiteralPath (Join-Path $PSScriptRoot 'silero-vad.psd1')
    $vadSource = Join-Path $PSScriptRoot $vadName
    if ((Get-FileHash -LiteralPath $vadSource -Algorithm SHA256).Hash -ne $vad.SHA256) {
        throw 'Packaged Silero VAD model failed SHA-256 verification.'
    }
} elseif ($WorkerProfile -eq 'Local') {
    $files += $manifests
    $manifests = @('requirements-tts-local.txt')
} elseif ($WorkerProfile -eq 'Piper') {
    $files += $manifests
    $files += 'piper_plus.py'
    $manifests = @('requirements-tts-piper.txt')
}
$files += $manifests
if ($winUI -and $role -eq 'STT') { $files += 'stt_diagnostics.py' }
if (-not $WorkerSource) { $WorkerSource = $PSScriptRoot }
$source = (Get-Item -LiteralPath $WorkerSource).FullName
if ($WorkerProfile -eq 'Local' -and ($winUI -or (Test-Path -LiteralPath (Join-Path $source 'voice_character.py')))) {
    $files += 'voice_character.py'
}
if ($WorkerProfile -eq 'Local' -and (Test-Path -LiteralPath (Join-Path $source 'piper_plus.py'))) {
    $files += 'piper_plus.py', 'requirements-tts-piper.txt'
}
foreach ($file in $files) {
    if (-not (Test-Path -LiteralPath (Join-Path $source $file) -PathType Leaf)) {
        throw "Missing $file. Supply the matching worker release with -WorkerSource."
    }
}
if ($Wheelhouse) {
    if (-not (Test-Path -LiteralPath $Wheelhouse -PathType Container)) {
        throw 'The wheelhouse directory is missing.'
    }
    $Wheelhouse = (Get-Item -LiteralPath $Wheelhouse).FullName
}

if (-not $Destination) { $Destination = Join-Path $env:LOCALAPPDATA "RedVoice/$role" }
$dest = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Destination)
$venv = Join-Path $dest '.venv'
$venvPython = Join-Path $venv 'Scripts/python.exe'
if ($UseExistingVenv -and -not (Test-Path -LiteralPath $venvPython -PathType Leaf)) {
    throw 'Prepare the venv at <Destination>/.venv before using -UseExistingVenv.'
}
if (-not $UseExistingVenv) {
    $pythonExe = (Get-Command -Name $Python -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
}

[void][IO.Directory]::CreateDirectory($dest)
$lockName = '.install-redvoice.lock'
$lockPath = Join-Path $dest $lockName
$lock = [IO.FileStream]::new($lockPath, [IO.FileMode]::CreateNew, [IO.FileAccess]::ReadWrite,
    [IO.FileShare]::None, 4096, [IO.FileOptions]::DeleteOnClose)
try {
    $exeName = "RedVoice$role.exe"
    $destExe = Join-Path $dest $launchers[0].Relative
    $destDesktop = Join-Path $dest 'desktop'
    if ((Test-Path -LiteralPath (Join-Path $dest $exeName)) -or (Test-Path -LiteralPath $destDesktop)) {
        throw 'This role is already installed. Choose a new directory to install another version.'
    }

    # 설치가 중단되면 같은 역할만 이 경로에서 재시도할 수 있다.
    $markerPath = Join-Path $dest ".install-redvoice-$slug"
    if (-not (Test-Path -LiteralPath $markerPath -PathType Leaf)) {
        $allowed = @($lockName)
        if ($UseExistingVenv) { $allowed += '.venv' }
        if (@(Get-ChildItem -LiteralPath $dest -Force | Where-Object { $_.Name -notin $allowed }).Count) {
            throw 'Choose an empty role-specific destination. -UseExistingVenv also permits a prepared .venv there.'
        }
        [IO.File]::WriteAllText($markerPath, $role)
    }

    if (-not $UseExistingVenv) {
        & $pythonExe -m venv $venv
        if ($LASTEXITCODE -ne 0) { throw "Could not create the $role virtual environment." }
    }
    & $venvPython -c 'import sys; sys.exit(int(sys.prefix == sys.base_prefix))'
    if ($LASTEXITCODE -ne 0) { throw 'The selected Python interpreter is not a virtual environment.' }

    if ($nativeStt) {
        # 실행 셸의 아키텍처와 가상환경의 Python 아키텍처가 다를 수 있다.
        $platform = & $venvPython -I -c 'import sysconfig; print(sysconfig.get_platform())'
        if ($LASTEXITCODE -ne 0) { throw 'Could not determine the architecture of the STT virtual environment.' }
        if ($WorkerProfile -eq 'SparkCUDA' -and $platform -ne 'win-arm64') {
            throw 'SparkCUDA requires native Windows ARM64 Python.'
        }
        if (($dualStt -or $WorkerProfile -eq 'WhisperCppVulkan') -and $platform -ne 'win-amd64') {
            throw 'WhisperCppVulkan requires Windows x64 Python.'
        }
        $architecture = switch ($platform) {
            'win-arm64' { 'arm64' }
            'win-amd64' { 'x64' }
            default { throw 'whisper.cpp requires Windows x64 or ARM64 Python.' }
        }
        $adapter = Join-Path $PSScriptRoot "RedVoiceWhisper-$architecture.dll"
        if (-not (Test-Path -LiteralPath $adapter -PathType Leaf)) {
            throw 'The matching whisper.cpp adapter is missing. Use an STT ZIP built with -WithWhisperCpp.'
        }
    }

    $pipArgs = @('-m', 'pip', '--isolated', '--disable-pip-version-check', '--no-input',
        'install', '--only-binary=:all:')
    if ($Wheelhouse -or $UseExistingVenv) { $pipArgs += '--no-index' }
    if ($Wheelhouse) { $pipArgs += @('--find-links', $Wheelhouse) }
    foreach ($manifest in $manifests) {
        $pipArgs += @('-r', (Join-Path $source $manifest))
    }
    if ($winUI -and $role -eq 'STT') { $pipArgs += 'pywin32==312' }
    & $venvPython @pipArgs
    if ($LASTEXITCODE -ne 0) {
        throw 'Worker dependencies could not be satisfied by compatible wheels or installed packages. Retry with a complete wheelhouse or a prepared venv.'
    }
    & $venvPython -m pip --isolated --disable-pip-version-check check
    if ($LASTEXITCODE -ne 0) { throw 'The worker virtual environment has conflicting requirements.' }

    foreach ($file in $files) {
        Copy-Item -LiteralPath (Join-Path $source $file) -Destination $dest -Force
    }
    if ($nativeStt) {
        $installedName = if ($WorkerProfile -eq 'SparkCUDA') { 'RedVoiceWhisper-arm64.dll' } else { 'RedVoiceWhisper.dll' }
        Copy-Item -LiteralPath $adapter -Destination (Join-Path $dest $installedName) -Force
        foreach ($asset in $nativeAssets) {
            Copy-Item -LiteralPath (Join-Path $PSScriptRoot $asset) -Destination $dest -Force
        }
        $vadDest = Join-Path $dest $vadName
        $pendingVad = "$vadDest.installing"
        try {
            Copy-Item -LiteralPath $vadSource -Destination $pendingVad -Force
            if ((Get-FileHash -LiteralPath $pendingVad -Algorithm SHA256).Hash -ne $vad.SHA256) {
                throw 'Installed Silero VAD model failed SHA-256 verification.'
            }
            Move-Item -LiteralPath $pendingVad -Destination $vadDest -Force
        } finally {
            [IO.File]::Delete($pendingVad)
        }
    }
    $runbook = "README-${slug}.md"
    if (Test-Path -LiteralPath (Join-Path $source $runbook) -PathType Leaf) {
        Copy-Item -LiteralPath (Join-Path $source $runbook) -Destination $dest -Force
    }
    foreach ($doc in @('WINDOWS.md', 'LICENSE')) {
        if (Test-Path -LiteralPath (Join-Path $PSScriptRoot $doc) -PathType Leaf) {
            Copy-Item -LiteralPath (Join-Path $PSScriptRoot $doc) -Destination $dest -Force
        }
    }
    Set-Content -LiteralPath (Join-Path $dest 'voice-profile.txt') -Value $WorkerProfile -Encoding ascii
    if ($winUI) {
        # 설치가 끝날 때까지 EXE와 런타임이 부분적으로 노출되지 않게 한다.
        $stage = Join-Path $dest ([IO.Path]::GetRandomFileName())
        New-Item -ItemType Directory -Path $stage | Out-Null
        try {
            Copy-Item -LiteralPath $desktop -Destination $stage -Recurse
            [IO.Directory]::Move((Join-Path $stage 'desktop'), $destDesktop)
        } finally {
            if ((Get-Item -LiteralPath $stage).Parent.FullName -eq (Get-Item -LiteralPath $dest).FullName) {
                Remove-Item -LiteralPath $stage -Recurse -Force
            }
        }
    } else {
        $pendingExe = "$destExe.installing"
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot $exeName) -Destination $pendingExe -Force
        [IO.File]::Move($pendingExe, $destExe)
    }
    Write-Output $destExe
} finally {
    $lock.Dispose()
}
