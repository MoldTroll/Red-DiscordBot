#requires -Version 7.4
[CmdletBinding()]
param(
    [string]$SttZip,
    [string]$Model,
    [string]$Runtime,
    [ValidateSet('cpu','cuda','vulkan')][string]$Device = 'cpu',
    [string]$TtsZip,
    [string]$PiperDirectory
)
$ErrorActionPreference = 'Stop'
if ((!$SttZip -and !$TtsZip) -or ($SttZip -and (!$Model -or !$Runtime)) -or ($TtsZip -and !$PiperDirectory)) {
    throw 'STT는 -SttZip, -Model, -Runtime을, TTS는 -TtsZip, -PiperDirectory를 함께 지정하세요.'
}

function Start-TestTray([string[]]$Options) {
    $info = [Diagnostics.ProcessStartInfo]::new($program)
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.WorkingDirectory = $install
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.StandardOutputEncoding = $info.StandardErrorEncoding = [Text.Encoding]::UTF8
    # 실제 봇의 연결 설정과 자격 증명, 런타임 실행 옵션을 상속하지 않는다.
    $info.Environment.Clear()
    foreach ($name in 'SystemRoot','windir','SystemDrive','ProgramData','ProgramFiles','USERPROFILE',
        'APPDATA','LOCALAPPDATA','TMP','TEMP','PROCESSOR_ARCHITECTURE','NUMBER_OF_PROCESSORS') {
        $info.Environment[$name] = [Environment]::GetEnvironmentVariable($name)
    }
    $info.Environment['PATH'] = [Environment]::SystemDirectory
    foreach ($option in $Options) { $info.ArgumentList.Add($option) }
    return [Diagnostics.Process]::Start($info)
}

function Invoke-TestTray([int]$Expected, [string[]]$Options) {
    $child = Start-TestTray $Options
    try {
        $stdout = $child.StandardOutput.ReadToEndAsync()
        $stderr = $child.StandardError.ReadToEndAsync()
        if (!$child.WaitForExit(20000)) { $child.Kill($true); throw "CLI 시간 초과 $($Options[0])" }
        $output = $stdout.GetAwaiter().GetResult().Trim()
        $errorText = $stderr.GetAwaiter().GetResult()
        if (($output + $errorText).Contains($secret)) { throw 'CLI 출력에 시험 토큰이 포함되었습니다.' }
        if ($Expected -lt 0) { return $child.ExitCode }
        if ($child.ExitCode -ne $Expected) { throw "$Role $($Options[0]) 종료 코드 $($child.ExitCode)" }
        return $output
    } finally { $child.Dispose() }
}

function Wait-TestTray {
    $clock = [Diagnostics.Stopwatch]::StartNew()
    while (!$background.HasExited -and $clock.Elapsed.TotalSeconds -lt 120) {
        if ((Invoke-TestTray -1 '--status') -eq 0) { return }
        Start-Sleep -Milliseconds 500
    }
    throw "$Role 워커가 준비되지 않았습니다."
}

function Get-TestWave {
    # 저장소의 합성 미리듣기를 24 kHz에서 16 kHz로 변환한다.
    $source = [IO.File]::ReadAllBytes("$PSScriptRoot/../winui/Previews/Sohee-neutral.wav")
    if ([BitConverter]::ToInt32($source, 24) -ne 24000 -or
        [BitConverter]::ToInt32($source, 40) -ne $source.Length - 44) { throw '미리듣기 형식이 달라졌습니다.' }
    $stream = [IO.MemoryStream]::new()
    $writer = [IO.BinaryWriter]::new($stream)
    try {
        $size = [int][Math]::Floor(($source.Length - 44) / 6) * 4
        $writer.Write($source, 0, 44)
        $stream.Position = 4; $writer.Write([int]($size + 36))
        $stream.Position = 24; $writer.Write(16000); $writer.Write(32000)
        $stream.Position = 40; $writer.Write([int]$size)
        for ($i = 44; $i + 5 -lt $source.Length; $i += 6) {
            $writer.Write([BitConverter]::ToInt16($source, $i))
            $writer.Write([int16](([BitConverter]::ToInt16($source, $i + 2) + [BitConverter]::ToInt16($source, $i + 4)) / 2))
        }
        return ,$stream.ToArray()
    } finally { $writer.Dispose(); $stream.Dispose() }
}

function Test-Transcription {
    $wave = Get-TestWave
    $status = Invoke-TestTray 0 '--debug-status' | ConvertFrom-Json
    if ($status.active) { throw '워커가 원문 기록을 켠 상태로 시작했습니다.' }
    $start = Invoke-TestTray 0 '--debug-start' | ConvertFrom-Json
    if (!$start.active -or $start.remaining_seconds -notin (1..600) -or
        $start.file -cnotmatch '\A[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}\.jsonl\z') { throw '진단 시작 실패' }
    try {
        $headers['X-RedVoice-Record'] = '0'
        foreach ($flag in '0','1') {
            $headers['X-RedVoice-Record'] = $flag
            $reply = Invoke-RestMethod @http -Uri "$url/v2/transcribe" -Headers $headers -Method Post -Body $wave -ContentType 'application/vnd.redvoice.wav-v2'
            if ($reply.text -notmatch '정말') { throw '한국어 전사 실패' }
        }
        [void](Invoke-RestMethod @http -Uri "$url/transcribe" -Headers $headers -Method Post -Body $wave -ContentType 'audio/wav')
    } finally {
        $end = Invoke-TestTray 0 '--debug-stop' | ConvertFrom-Json
        if ($end.active -or $end.file -cne $start.file) { throw '진단 종료 실패' }
        # 워커가 방금 생성한 시험 기록 하나만 확인하고 삭제한다.
        $parent = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'RedVoice'
        $folder = Join-Path $parent 'STT-Diagnostics'
        $row = Join-Path $folder $start.file
        foreach ($path in $parent,$folder,$row) {
            if ((Get-Item -LiteralPath $path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw '진단 경로를 확인하세요.'
            }
        }
        try {
            $records = [IO.File]::ReadAllLines($row)
            if ($records.Count -ne 1 -or ($records[0] | ConvertFrom-Json).text -cne $reply.text) {
                throw '발화별 기록 동의 확인 실패'
            }
        } finally { Remove-Item -LiteralPath $row -Force }
    }
}

function Test-VoicePackage([string]$Role, [string]$Zip) {
    $source = Join-Path $temp.FullName "$Role-source"
    $install = Join-Path $temp.FullName "$Role install"
    [IO.Compression.ZipFile]::ExtractToDirectory((Resolve-Path -LiteralPath $Zip).Path, $source)
    $profile = if ($Role -eq 'STT') { 'CPU' } else { 'Piper' }
    $program = & "$source/Install-VoiceTray.ps1" -Destination $install -Profile $profile
    if (!(Test-Path -LiteralPath "$install/desktop/RedVoice$Role.exe") -or
        (Get-ChildItem -LiteralPath $install -File -Recurse -Include '*.py','python*.dll','python*.exe')) {
        throw '설치본에 WinUI 실행 파일이 없거나 Python 파일이 포함되었습니다.'
    }
    $secret = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32))
    $tokenFile = Join-Path $temp.FullName "$Role.token"
    [IO.File]::WriteAllText($tokenFile, $secret)
    $reservation = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
    $reservation.Start()
    try { $port = $reservation.LocalEndpoint.Port } finally { $reservation.Stop() }
    $patch = @{ VOICE_SERVICE_TOKEN_FILE = $tokenFile; VOICE_PORT = "$port"; VOICE_HOST = '127.0.0.1' }
    if ($Role -eq 'STT') {
        $patch.STT_MODEL = (Resolve-Path -LiteralPath $Model).Path
        $patch.STT_WHISPER_CPP_DIR = (Resolve-Path -LiteralPath $Runtime).Path
        $patch.STT_DEVICE = $Device.ToLowerInvariant()
    } else {
        foreach ($file in 'piper-plus.onnx','piper-plus.onnx.json','emotion/emotion_resonance.json') {
            $target = Join-Path "$install/piper-plus" $file
            [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($target))
            Copy-Item -LiteralPath (Join-Path $PiperDirectory $file) -Destination $target
        }
        $patch.TTS_PIPER_SPEAKER = '소라'
    }
    $before = Invoke-TestTray 0 '--revision'
    [void](Invoke-TestTray 1 '--check')
    $file = Join-Path $install 'patch.json'
    [IO.File]::WriteAllText($file, ($patch | ConvertTo-Json))
    $current = Invoke-TestTray 0 @('--apply',$file,'--expect',$before)
    [void](Invoke-TestTray 0 '--check')
    [void](Invoke-TestTray 1 @('--apply',$file,'--expect',$before))
    if ($before -eq $current -or $current -ne (Invoke-TestTray 0 '--revision')) { throw '설정 충돌 검증 실패' }

    $background = Start-TestTray '--background'
    try {
        Wait-TestTray
        $http = @{ NoProxy = $true; MaximumRedirection = 0; TimeoutSec = 120 }
        $headers = @{ Authorization = "Bearer $secret" }
        $url = "http://127.0.0.1:$port"
        $health = Invoke-RestMethod @http -Uri "$url/health" -Headers $headers
        if ($health.status -ne 'ok') { throw '준비 상태 실패' }
        if ($Role -eq 'STT') {
            if ($health.transcription -ne 'redvoice-v2') { throw '전사 프로토콜 오류' }
            Test-Transcription
        } else {
            $body = [Text.Encoding]::UTF8.GetBytes('{"text":"안녕하세요. 오늘 날씨가 참 좋네요.","tone":"happy"}')
            $audio = (Invoke-WebRequest @http -Uri "$url/synthesize" -Headers $headers -Method Post -Body $body -ContentType 'application/json').Content
            if ($audio.Length -lt 22050 -or [BitConverter]::ToInt32($audio,24) -ne 22050 -or
                [BitConverter]::ToInt32($audio,40) -ne $audio.Length - 44) { throw 'Piper 합성 실패' }
        }
        [void](Invoke-TestTray 0 '--restart')
        Wait-TestTray
        [void](Invoke-TestTray 0 '--exit')
        if (!$background.WaitForExit(15000) -or $background.ExitCode -ne 0) { throw '제어기 종료 실패' }
        [void](Invoke-TestTray 1 '--status')
        Write-Output "$Role 설치, 설정 충돌 처리, 음성 요청, 재시작과 종료 검사 통과"
    } finally {
        if (!$background.HasExited) { $background.Kill($true); $background.WaitForExit() }
        $background.Dispose()
    }
}

$temp = [IO.Directory]::CreateTempSubdirectory('RedVoice-test-')
try {
    if ($SttZip) { Test-VoicePackage STT $SttZip }
    if ($TtsZip) { Test-VoicePackage TTS $TtsZip }
} finally {
    $item = Get-Item -LiteralPath $temp.FullName -Force
    if ($item.Name -like 'RedVoice-test-*' -and $item.Parent.FullName -eq (Get-Item -LiteralPath ([IO.Path]::GetTempPath())).FullName.TrimEnd('\') -and
        !($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        Remove-Item -LiteralPath $item.FullName -Recurse -Force
    }
}
