[CmdletBinding()]
param([string]$Directory = (Join-Path $PSScriptRoot 'piper-plus'))

$ErrorActionPreference = 'Stop'
$worker = Join-Path $PSScriptRoot 'desktop\worker\RedVoice.Worker.exe'
if (!(Test-Path -LiteralPath $worker -PathType Leaf)) {
    throw '설치한 RedVoiceTTS 폴더에서 Prepare-Piper.ps1을 실행하세요.'
}
& $worker --previews $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Directory)
if ($LASTEXITCODE -ne 0) { throw 'Piper Plus 모델 또는 미리듣기 준비에 실패했습니다.' }
