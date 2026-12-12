#requires -Version 7.4
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string] $TtsZip,
    [Parameter(Mandatory)][string] $CacheRoot,
    [switch] $Characters
)
$ErrorActionPreference = 'Stop'
$cache = (Resolve-Path -LiteralPath $CacheRoot).Path
$temp = [IO.Directory]::CreateTempSubdirectory('RedVoice-qwen-')
$install = Join-Path $temp.FullName 'TTS install'
$secret = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32))
$sequence = 0
$server = $tray = $null

function Start-QwenTestProcess([string[]] $Options) {
    $info = [Diagnostics.ProcessStartInfo]::new($program)
    $info.UseShellExecute = $false
    $info.WorkingDirectory = $install
    $info.CreateNoWindow = $true
    $info.RedirectStandardInput = $info.RedirectStandardOutput = $info.RedirectStandardError = $true
    $info.StandardInputEncoding = $info.StandardOutputEncoding = [Text.UTF8Encoding]::new($false)
    foreach ($name in @($info.Environment.Keys)) {
        if ($name -match '^(VOICE_|REDVOICE_|TTS_|CLOVA_|HF_|GGML_)') { [void]$info.Environment.Remove($name) }
    }
    $info.Environment['PATH'] = [Environment]::SystemDirectory
    foreach ($value in $Options) { $info.ArgumentList.Add($value) }
    return [Diagnostics.Process]::Start($info)
}

function Invoke-QwenRpc([string]$Method, [hashtable]$Parameters) {
    $script:sequence++
    $rpc = @{ jsonrpc='2.0'; id=$sequence; method=$Method; params=$Parameters }
    $server.StandardInput.WriteLine(($rpc | ConvertTo-Json -Compress -Depth 10))
    $line = $server.StandardOutput.ReadLineAsync().WaitAsync([TimeSpan]::FromSeconds(30)).GetAwaiter().GetResult()
    if (!$line -or $line.Contains($secret)) { throw 'MCP 응답 오류' }
    $reply = $line | ConvertFrom-Json -Depth 30
    if ($reply.id -ne $sequence -or $reply.error) { throw "MCP 호출 실패 $Method" }
    return $reply.result
}

function Invoke-QwenTool([string]$Tool, [hashtable]$Values=@{}, [switch]$Reject) {
    $reply = Invoke-QwenRpc 'tools/call' @{ name=$Tool; arguments=$Values }
    if ([bool]$reply.isError -ne [bool]$Reject) { throw "도구 결과 오류 $Tool" }
    if (!$Reject) { return ($reply.content[0].text | ConvertFrom-Json) }
}

function Start-QwenMcp([string[]]$Options) {
    $script:server = Start-QwenTestProcess $Options
    [void](Invoke-QwenRpc 'initialize' @{ protocolVersion='2025-11-25'; capabilities=@{}; clientInfo=@{name='test';version='1'} })
    $server.StandardInput.WriteLine('{"jsonrpc":"2.0","method":"notifications/initialized"}')
    return (Invoke-QwenRpc 'tools/list' @{}).tools
}

function Stop-QwenTestProcess($Child) {
    if (!$Child) { return }
    try {
        $Child.StandardInput.Close()
        if (!$Child.WaitForExit(5000)) { $Child.Kill($true); $Child.WaitForExit() }
    } finally { $Child.Dispose() }
}

try {
    $source = Join-Path $temp.FullName 'source'
    [IO.Compression.ZipFile]::ExtractToDirectory((Resolve-Path -LiteralPath $TtsZip).Path, $source)
    $program = & "$source/Install-VoiceTray.ps1" -Destination $install -Profile Local
    [IO.File]::WriteAllText("$install/.voice-updates-disabled", '')
    [IO.File]::WriteAllText("$install/worker.token", $secret)
    $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
    $listener.Start()
    try { $port = $listener.LocalEndpoint.Port } finally { $listener.Stop() }

    $tools = Start-QwenMcp '--mcp'
    if ($tools.Count -ne 3 -or 'voice_apply' -in $tools.name) { throw '읽기 전용 MCP 권한 오류' }
    Stop-QwenTestProcess $server
    $server = $null
    $tools = Start-QwenMcp @('--mcp','--write')
    $schema = ($tools | Where-Object name -eq 'voice_apply').inputSchema.properties.patch.properties
    if ($schema.TTS_QWEN_SPEAKER.enum.Count -ne 9 -or 'voice_design' -notin $tools.name) { throw '음성 스키마 오류' }
    $revision = (Invoke-QwenTool voice_settings).revision
    $patch = @{ VOICE_PORT="$port"; VOICE_SERVICE_TOKEN_FILE='worker.token'; TTS_BACKEND='qwen'
        TTS_QWEN_SPEAKER='Sohee'; HF_HOME=$cache; TTS_TIMEOUT_SECONDS='120' }
    $current = (Invoke-QwenTool voice_apply @{ expected_revision=$revision; patch=$patch }).revision
    Invoke-QwenTool voice_apply @{ expected_revision=$revision; patch=@{TTS_QWEN_SPEAKER='Vivian'} } -Reject
    Invoke-QwenTool voice_apply @{ expected_revision=$current; patch=@{TTS_QWEN_SPEAKER='invalid'} } -Reject
    $settings = Invoke-QwenTool voice_settings
    if (!$settings.valid -or $settings.revision -ne $current -or $settings.paths.HF_HOME -isnot [bool] -or
        $settings.values.TTS_QWEN_SPEAKER -ne 'Sohee') { throw '설정 검증 실패' }
    if ($Characters) {
        $design = Invoke-QwenTool voice_design @{description='부드럽고 차분한 한국어 목소리.'; text='안녕하세요. 오늘 날씨가 참 좋네요.'}
        $clock = [Diagnostics.Stopwatch]::StartNew()
        do {
            Start-Sleep -Milliseconds 500
            $preview = Invoke-QwenTool voice_preview @{id=$design.id}
        } while ($preview.state -eq 'generating' -and $clock.Elapsed.TotalSeconds -lt 240)
        if ($preview.state -ne 'ready' -or !(Test-Path -LiteralPath $preview.preview_path)) { throw '캐릭터 생성 실패' }
        if ((Invoke-QwenTool voice_settings).revision -ne $current) { throw '캐릭터 생성 중 설정이 변경되었습니다.' }
    }
    $tray = Start-QwenTestProcess '--tray'
    $clock = [Diagnostics.Stopwatch]::StartNew()
    do {
        Start-Sleep -Milliseconds 500
        $status = Invoke-QwenTool voice_status
    } while ($status.state -ne 'ready' -and !$tray.HasExited -and $clock.Elapsed.TotalSeconds -lt 120)
    if ($status.state -ne 'ready' -or $status.voice.speaker -ne 'Sohee') { throw 'Qwen 시작 실패' }
    $headers = @{ Authorization="Bearer $secret"; Accept='application/vnd.redvoice.pcm-v1, audio/wav;q=0.9' }
    $body = [Text.Encoding]::UTF8.GetBytes('{"text":"오늘 날씨가 좋네요.","tone":"happy"}')
    $result = Invoke-WebRequest -Uri "http://127.0.0.1:$port/synthesize" -Method Post -Body $body -Headers $headers -NoProxy -MaximumRedirection 0 -TimeoutSec 150 -ContentType 'application/json'
    $pcm = $result.Content
    $i = 0
    while ($i + 4 -le $pcm.Length) {
        $n = [Net.IPAddress]::NetworkToHostOrder([BitConverter]::ToInt32($pcm,$i))
        $i += 4
        if (!$n) { break }
        if ($n -lt 0 -or $n -gt 65536 -or $n % 2) { throw 'PCM 블록 크기 오류' }
        $i += $n
    }
    if ($n -ne 0 -or $i -ne $pcm.Length -or $i -lt 4800) { throw 'PCM 종료 오류' }
    $exit = Start-QwenTestProcess '--exit'
    try {
        if (!$exit.WaitForExit(10000) -or $exit.ExitCode -ne 0 -or !$tray.WaitForExit(15000)) { throw '트레이 종료 오류' }
    } finally { $exit.Dispose() }
    Write-Output 'Qwen 설치, MCP 권한·동시 편집·선택 화자, WinUI 트레이, PCM 스트리밍과 종료 검사 통과'
} finally {
    Stop-QwenTestProcess $server
    Stop-QwenTestProcess $tray
    $item = Get-Item -LiteralPath $temp.FullName
    if ($item.Name -like 'RedVoice-qwen-*' -and $item.Parent.FullName -eq [IO.Path]::TrimEndingDirectorySeparator([IO.Path]::GetTempPath()) -and
        !($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        # 트레이 종료 직후 워커의 런타임 DLL 잠금이 풀릴 때까지 잠시 기다린다.
        for ($retry = 0; $retry -le 20; $retry++) {
            try {
                Remove-Item -LiteralPath $item.FullName -Force -Recurse -ErrorAction Stop
                break
            } catch {
                if ($retry -eq 20) { throw }
                Start-Sleep -Milliseconds 250
            }
        }
    }
}
