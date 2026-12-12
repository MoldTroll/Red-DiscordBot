#requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateSet('All', 'STT', 'TTS')][string] $Role = 'All',
    [string] $OutputDirectory,
    [switch] $WithWhisperCpp,
    [switch] $WinUI,
    [ValidateSet('CPU', 'CUDA', 'Vulkan')][string] $QwenDevice = 'CPU',
    [ValidateSet('x64', 'arm64')][string] $Architecture = 'x64',
    [ValidatePattern('\A(0|[1-9][0-9]{0,4})(\.(0|[1-9][0-9]{0,4})){2}\z')]
    [string] $Version = '0.2.1'
)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/Invoke-VoiceBuild.ps1"
$release = $PSBoundParameters.ContainsKey('Version')
if ($release -and -not $WinUI) { throw '-Version requires -WinUI.' }
if ($WithWhisperCpp -and $Role -eq 'TTS') { throw '-WithWhisperCpp requires STT.' }
foreach ($part in $Version.Split('.')) {
    if ([int]$part -gt 65534) { throw 'Each version component must be between 0 and 65534.' }
}
$arch = $Architecture.ToLowerInvariant()
$platform = if ($arch -eq 'x64') { 'x64' } else { 'ARM64' }
$serviceRoot = Split-Path -Parent $PSScriptRoot
$repo = (Get-Item -LiteralPath $serviceRoot).Parent.Parent.FullName
if (-not $OutputDirectory) {
    $OutputDirectory = if ($WinUI) { "$repo/dist/voice-winui" } else { "$repo/dist/voice-windows" }
}
$out = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDirectory)
[void][IO.Directory]::CreateDirectory($out)
$roles = if ($Role -eq 'All') { 'STT', 'TTS' } else { $Role.ToUpperInvariant() }
$common = @('-c', 'Release', '-r', "win-$arch", '--self-contained', 'true', '--disable-build-servers',
    '-p:UseSharedCompilation=false', "-p:Version=$Version")
$stage = Join-Path $out ([Guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($stage)
try {
    $worker = "$stage/worker"
    Invoke-VoiceBuild dotnet.exe (@('publish', "$PSScriptRoot/worker/RedVoice.Worker.csproj", '-o', $worker) + $common)
    if ($WinUI) {
        Invoke-VoiceBuild dotnet.exe (@('publish', "$PSScriptRoot/updater/RedVoice.Update.csproj", '-o', "$stage/updater") + $common)
    }
    foreach ($name in $roles) {
        $slug = $name.ToLowerInvariant()
        $bundle = "RedVoice$name"
        $package = Join-Path $stage $bundle
        $desktop = "$package/desktop"
        [void][IO.Directory]::CreateDirectory($desktop)
        $files = @("$PSScriptRoot/Install-VoiceTray.ps1", "$repo/LICENSE", "$serviceRoot/WINDOWS.md", "$serviceRoot/README-$slug.md")
        if ($WinUI) {
            $parameters = @('publish', "$PSScriptRoot/winui/RedVoice.csproj", "-p:Platform=$platform", "-p:Role=$name",
                "-p:BaseIntermediateOutputPath=$stage/$slug-obj/", "-p:BaseOutputPath=$stage/$slug-bin/", '-o', $desktop)
            Invoke-VoiceBuild dotnet.exe ($parameters + $common)
            $assembly = [Reflection.AssemblyName]::GetAssemblyName("$desktop/$bundle.dll")
            if ($assembly.Version.ToString() -ne "$Version.0") { throw 'Incorrect WinUI version.' }
            Copy-Item -LiteralPath "$stage/updater" -Destination $desktop -Recurse
            $manifest = [ordered]@{ version = $Version; role = $name; arch = $arch }
            if ($name -eq 'STT') { $manifest['whisperAbi'] = 1 }
            [IO.File]::WriteAllText("$desktop/voice-release.json", ($manifest | ConvertTo-Json -Compress))
        } else {
            $compiler = Join-Path $env:WINDIR 'Microsoft.NET/Framework/v4.0.30319/csc.exe'
            $sources = @(Get-ChildItem -LiteralPath "$PSScriptRoot/tray" -Filter '*.cs' -File | Sort-Object Name | ForEach-Object { $_.FullName })
            $parameters = @('/nologo', '/target:winexe', '/platform:anycpu', '/optimize+', '/codepage:65001',
                '/reference:System.dll', '/reference:System.Core.dll', '/reference:System.Windows.Forms.dll',
                '/reference:System.Drawing.dll', "/out:$package/$bundle.exe", "/define:$name")
            Invoke-VoiceBuild $compiler ($parameters + $sources)
        }
        Copy-Item -LiteralPath $worker -Destination $desktop -Recurse
        & "$PSScriptRoot/Write-VoiceNotices.ps1" -Desktop $desktop
        Get-ChildItem -LiteralPath "$desktop/worker" -Filter '*.lib' -File | Remove-Item
        if ($name -eq 'STT') {
            $native = "$stage/whisper"
            & "$PSScriptRoot/native/Build-WhisperBridge.ps1" -Architecture $arch -OutputDirectory $native
            Copy-Item -LiteralPath "$native/RedVoiceWhisper.dll" -Destination "$package/RedVoiceWhisper-$arch.dll"
            $files += @("$PSScriptRoot/native/whisper-LICENSE.txt", "$PSScriptRoot/native/silero-LICENSE.txt",
                "$PSScriptRoot/native/silero-vad.psd1")
            $vad = Import-PowerShellDataFile -LiteralPath "$PSScriptRoot/native/silero-vad.psd1"
            $target = "$package/ggml-silero-v6.2.0.bin"
            Invoke-WebRequest -UseBasicParsing -Uri $vad.ModelUri -OutFile $target
            if ((Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash -ne $vad.SHA256) {
                throw 'Silero VAD model failed SHA-256 verification.'
            }
        } else {
            $native = "$stage/qwen"
            & "$PSScriptRoot/native/Build-Qwen.ps1" -Architecture $arch -OutputDirectory $native -Device $QwenDevice
            foreach ($asset in 'qwen.dll', 'qwen-LICENSE.txt', 'ggml-LICENSE.txt') {
                Copy-Item -LiteralPath "$native/$asset" -Destination "$desktop/worker"
            }
            $files += @("$PSScriptRoot/worker/Prepare-Qwen.ps1", "$PSScriptRoot/worker/Prepare-Piper.ps1",
                "$PSScriptRoot/worker/README-qwen.md")
        }
        Copy-Item -LiteralPath $files -Destination $package
        $zipName = if ($release) { "$bundle-win-$arch.zip" } else { "$bundle.zip" }
        # 새로 만든 패키지 폴더만 압축한다. 이전 빌드의 DLL이나 설치본의 설정은 포함하지 않는다.
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [IO.Compression.ZipFile]::CreateFromDirectory($package, "$stage/$zipName")
        Move-Item -LiteralPath "$stage/$zipName" -Destination "$out/$zipName" -Force
        Write-Output "$out/$zipName"
    }
} finally {
    $item = Get-Item -LiteralPath $stage -Force
    if ($item.Parent.FullName -eq (Get-Item -LiteralPath $out).FullName -and
        -not ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        Remove-Item -LiteralPath $item.FullName -Recurse -Force
    }
}
