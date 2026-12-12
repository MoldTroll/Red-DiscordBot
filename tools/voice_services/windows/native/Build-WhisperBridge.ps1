#requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [ValidateSet('x64', 'arm64')] [string] $Architecture,
    [Parameter(Mandatory)] [string] $OutputDirectory
)

$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/../Invoke-VoiceBuild.ps1"
$cmake = Get-VoiceCMake
$out = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDirectory)
$build = Join-Path $out "obj-$Architecture"
$platform = if ($Architecture -eq 'arm64') { 'ARM64' } else { 'x64' }
Invoke-VoiceBuild $cmake @('-S', $PSScriptRoot, '-B', $build, '-A', $platform)
Invoke-VoiceBuild $cmake @('--build', $build, '--config', 'Release', '--target', 'RedVoiceWhisper')
Copy-Item -LiteralPath (Join-Path $build 'Release/RedVoiceWhisper.dll') -Destination (Join-Path $out 'RedVoiceWhisper.dll') -Force
