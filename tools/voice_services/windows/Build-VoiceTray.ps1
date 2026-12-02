#requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateSet('All', 'STT', 'TTS')]
    [string] $Role = 'All',
    [string] $OutputDirectory,
    [string] $WorkerSource,
    [switch] $WithWhisperCpp
)

$ErrorActionPreference = 'Stop'
if (-not $OutputDirectory) { $OutputDirectory = Join-Path $PSScriptRoot '../../../dist/voice-windows' }
$serviceRoot = Split-Path -Parent $PSScriptRoot
$repoRoot = (Get-Item -LiteralPath $serviceRoot).Parent.Parent.FullName
if ($WorkerSource) {
    $workerRoot = (Get-Item -LiteralPath $WorkerSource).FullName
} else {
    $workerRoot = $serviceRoot
}

$framework = Join-Path $env:WINDIR 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
if (-not (Test-Path -LiteralPath $framework -PathType Leaf)) {
    $framework = Join-Path $env:WINDIR 'Microsoft.NET/Framework/v4.0.30319/csc.exe'
}
if (-not (Test-Path -LiteralPath $framework -PathType Leaf)) {
    throw 'Install Windows .NET Framework 4.8 with its C# compiler.'
}

$sources = @(Get-ChildItem -LiteralPath (Join-Path $PSScriptRoot 'tray') -Filter '*.cs' -File |
    Sort-Object Name | ForEach-Object { $_.FullName })
if (-not $sources.Count) { throw 'No tray C# source files found.' }

$roles = if ($Role -eq 'All') { 'STT', 'TTS' } else { $Role.ToUpperInvariant() }
if ($WithWhisperCpp -and $Role -eq 'TTS') { throw '-WithWhisperCpp requires the STT role.' }
foreach ($name in $roles) {
    $slug = $name.ToLowerInvariant()
    $worker = Join-Path $workerRoot "service_${slug}.py"
    $requirements = Join-Path $workerRoot "requirements-${slug}.txt"
    $includeWorker = Test-Path -LiteralPath $worker -PathType Leaf
    $includeRequirements = Test-Path -LiteralPath $requirements -PathType Leaf
    if (($includeWorker -ne $includeRequirements) -or ($WorkerSource -and -not $includeWorker)) {
        throw "Packaging requires service_${slug}.py and requirements-${slug}.txt in the worker source."
    }

    $bundle = "RedVoice$name"
    $outPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath(
        (Join-Path $OutputDirectory $bundle)
    )
    $out = [IO.Directory]::CreateDirectory($outPath).FullName
    $exe = Join-Path $out "$bundle.exe"
    $compilerArgs = @('/nologo', '/target:winexe', '/platform:anycpu', '/optimize+', '/codepage:65001',
        '/reference:System.dll', '/reference:System.Core.dll', '/reference:System.Windows.Forms.dll',
        '/reference:System.Drawing.dll', "/out:$exe")
    if ($name -eq 'STT') { $compilerArgs += '/define:STT' }

    & $framework @compilerArgs @sources
    if ($LASTEXITCODE -ne 0) { throw "C# compiler failed for $name (exit $LASTEXITCODE)." }

    $installer = Join-Path $out 'Install-VoiceTray.ps1'
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'Install-VoiceTray.ps1') -Destination $installer -Force
    $files = @($exe, $installer, (Join-Path $repoRoot 'LICENSE'), (Join-Path $serviceRoot 'WINDOWS.md'))
    if ($includeWorker) {
        $files += @($worker, $requirements)
        $runbook = Join-Path $workerRoot "README-${slug}.md"
        if (Test-Path -LiteralPath $runbook -PathType Leaf) { $files += $runbook }
        $local = Join-Path $workerRoot 'requirements-tts-local.txt'
        if ($name -eq 'TTS' -and (Test-Path -LiteralPath $local -PathType Leaf)) { $files += $local }
    } else {
        Write-Host "$bundle is a launcher-only package. Supply -WorkerSource during installation."
    }

    if ($WithWhisperCpp -and $name -eq 'STT') {
        # 다른 PowerShell 버전에서 상속된 PSModulePath와 관계없이 현재 호스트의 해시 도구를 쓴다.
        Import-Module -Name (Join-Path $PSHOME 'Modules/Microsoft.PowerShell.Utility') -ErrorAction Stop
        $files += Join-Path $PSScriptRoot 'native/whisper-LICENSE.txt'
        $vadManifest = Join-Path $PSScriptRoot 'native/silero-vad.psd1'
        $vad = Import-PowerShellDataFile -LiteralPath $vadManifest
        $vadPath = Join-Path $out 'ggml-silero-v6.2.0.bin'
        if (-not (Test-Path -LiteralPath $vadPath -PathType Leaf) -or
            (Get-FileHash -LiteralPath $vadPath -Algorithm SHA256).Hash -ne $vad.SHA256) {
            $pendingVad = "$vadPath.downloading"
            try {
                Invoke-WebRequest -UseBasicParsing -Uri $vad.ModelUri -OutFile $pendingVad
                if ((Get-FileHash -LiteralPath $pendingVad -Algorithm SHA256).Hash -ne $vad.SHA256) {
                    throw 'Downloaded Silero VAD model failed SHA-256 verification.'
                }
                Move-Item -LiteralPath $pendingVad -Destination $vadPath -Force
            } finally {
                [IO.File]::Delete($pendingVad)
            }
        }
        $files += @($vadPath, $vadManifest, (Join-Path $PSScriptRoot 'native/silero-LICENSE.txt'))
        foreach ($file in @('whisper_cpp_backend.py', 'requirements-stt-whispercpp.txt')) {
            $extra = Join-Path $workerRoot $file
            if (-not (Test-Path -LiteralPath $extra -PathType Leaf) -or -not $includeWorker) {
                throw "The extended STT ZIP requires a complete whisper.cpp worker source, including $file."
            }
            $files += $extra
        }
        foreach ($architecture in @('x64', 'arm64')) {
            $nativeOut = Join-Path $out "native-$architecture"
            & (Join-Path $PSScriptRoot 'native/Build-WhisperBridge.ps1') -Architecture $architecture -OutputDirectory $nativeOut
            $adapter = Join-Path $out "RedVoiceWhisper-$architecture.dll"
            Copy-Item -LiteralPath (Join-Path $nativeOut 'RedVoiceWhisper.dll') -Destination $adapter -Force
            $files += $adapter
        }
    }
    $zip = Join-Path (Split-Path -Parent $out) "$bundle.zip"
    Compress-Archive -LiteralPath $files -DestinationPath $zip -Force
    Write-Output $exe
    Write-Output $zip
}
