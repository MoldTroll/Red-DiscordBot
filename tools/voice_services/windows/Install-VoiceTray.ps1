#requires -Version 5.1
[CmdletBinding()]
param(
    [string] $Destination,
    [Alias('Profile')]
    [ValidateSet('CPU', 'CUDA', 'WhisperCppCPU', 'WhisperCppVulkan', 'SparkCUDA', 'CLOVA', 'Local', 'Piper')]
    [string] $WorkerProfile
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
if ($launchers.Count -ne 1) { throw 'Extract one complete ZIP into its own directory.' }
$role = $launchers[0].Role
$winUI = $launchers[0].Relative.StartsWith('desktop/')
$profiles = if ($role -eq 'STT') { 'CPU','CUDA','WhisperCppCPU','WhisperCppVulkan','SparkCUDA' } else { 'Local','CLOVA','Piper' }
if (-not $WorkerProfile) { $WorkerProfile = $profiles[0] }
if ($profiles -notcontains $WorkerProfile) { throw "Invalid profile for $role." }

$desktop = Join-Path $PSScriptRoot 'desktop'
$worker = Join-Path $desktop 'worker'
$deps = Get-Content -LiteralPath "$worker/RedVoice.Worker.deps.json" -Raw -Encoding UTF8 | ConvertFrom-Json
$arch = switch -Wildcard ($deps.runtimeTarget.name) {
    '*/win-x64' { 'x64' }
    '*/win-arm64' { 'arm64' }
    default { throw 'Unknown worker architecture.' }
}
if (($WorkerProfile -eq 'SparkCUDA' -and $arch -ne 'arm64') -or
    ($WorkerProfile -eq 'WhisperCppVulkan' -and $arch -ne 'x64')) { throw 'Wrong ZIP architecture for profile.' }
$required = @('worker/RedVoice.Worker.exe','worker/RedVoice.Worker.dll','worker/RedVoice.Worker.runtimeconfig.json',
    'worker/coreclr.dll','worker/hostfxr.dll','THIRD-PARTY-NOTICES.html')
if ($winUI) {
    $required += @("RedVoice$role.dll", "RedVoice$role.runtimeconfig.json", "RedVoice$role.deps.json", "$role.ico",
        'coreclr.dll', 'Microsoft.UI.Xaml.dll', 'App.xbf', "RedVoice$role.pri", 'updater/RedVoice.Update.exe')
    $release = Get-Content -LiteralPath "$desktop/voice-release.json" -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($release.role -cne $role -or $release.arch -cne $arch -or
        ($role -eq 'STT' -and $release.whisperAbi -ne 1)) { throw 'Wrong release manifest.' }
}
$files = @('LICENSE','WINDOWS.md',('README-' + $role.ToLowerInvariant() + '.md'))
if ($role -eq 'STT') {
    $files += 'silero-vad.psd1','ggml-silero-v6.2.0.bin','whisper-LICENSE.txt','silero-LICENSE.txt'
    $vad = Import-PowerShellDataFile -LiteralPath "$PSScriptRoot/silero-vad.psd1"
    if ((Get-FileHash -LiteralPath "$PSScriptRoot/ggml-silero-v6.2.0.bin" -Algorithm SHA256).Hash -ne $vad.SHA256) {
        throw 'Invalid Silero model.'
    }
} else {
    $required += 'worker/qwen.dll','worker/onnxruntime.dll'
    $files += 'Prepare-Piper.ps1','Prepare-Qwen.ps1','README-qwen.md'
}
foreach ($file in $required) {
    if (-not (Test-Path -LiteralPath (Join-Path $desktop $file) -PathType Leaf)) { throw "Missing $file." }
}
if (-not $Destination) { $Destination = Join-Path $env:LOCALAPPDATA "RedVoice/$role" }
$dest = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Destination)
[void][IO.Directory]::CreateDirectory($dest)
$lockName = '.install-redvoice.lock'
$lock = [IO.FileStream]::new((Join-Path $dest $lockName), [IO.FileMode]::CreateNew, [IO.FileAccess]::ReadWrite,
    [IO.FileShare]::None, 4096, [IO.FileOptions]::DeleteOnClose)
try {
    if (@(Get-ChildItem -LiteralPath $dest -Force | Where-Object Name -ne $lockName).Count) {
        throw 'Choose an empty role-specific destination. Existing files were not changed.'
    }
    $stage = Join-Path $dest ([guid]::NewGuid().ToString('N'))
    [void][IO.Directory]::CreateDirectory($stage)
    try {
        foreach ($file in $files) {
            Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination $stage
        }
        if ($role -eq 'STT') {
            Copy-Item -LiteralPath "$PSScriptRoot/RedVoiceWhisper-$arch.dll" -Destination "$stage/RedVoiceWhisper.dll"
        }
        [IO.File]::WriteAllText("$stage/voice-profile.txt", $WorkerProfile)
        Copy-Item -LiteralPath $desktop -Destination $stage -Recurse
        if (-not $winUI) { Copy-Item -LiteralPath "$PSScriptRoot/RedVoice$role.exe" -Destination $stage }
        # 실행 파일이 있는 항목은 다른 파일을 모두 배치한 다음 공개한다.
        $last = if ($winUI) { 'desktop' } else { "RedVoice$role.exe" }
        foreach ($item in Get-ChildItem -LiteralPath $stage -Force | Sort-Object { $_.Name -eq $last }) {
            $target = Join-Path $dest $item.Name
            if ($item.PSIsContainer) { [IO.Directory]::Move($item.FullName, $target) }
            else { [IO.File]::Move($item.FullName, $target) }
        }
    } finally {
        $item = Get-Item -LiteralPath $stage -Force
        if ($item.Parent.FullName -eq (Get-Item -LiteralPath $dest).FullName -and
            -not ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            Remove-Item -LiteralPath $item.FullName -Recurse -Force
        }
    }
    Write-Output (Join-Path $dest $launchers[0].Relative)
} finally { $lock.Dispose() }
