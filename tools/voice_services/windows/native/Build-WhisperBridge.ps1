#requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [ValidateSet('x64', 'arm64')] [string] $Architecture,
    [Parameter(Mandatory)] [string] $OutputDirectory
)

$ErrorActionPreference = 'Stop'
$cmake = Get-Command cmake.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source
if (-not $cmake) {
    $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio/Installer/vswhere.exe'
    if (Test-Path -LiteralPath $vswhere) {
        $cmake = & $vswhere -latest -products '*' -find 'Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin\cmake.exe' | Select-Object -First 1
    }
}
if (-not $cmake) { throw 'Install Visual Studio C++ tools, Windows SDK and CMake for Windows.' }
$out = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDirectory)
$build = Join-Path $out "obj-$Architecture"
$platform = if ($Architecture -eq 'arm64') { 'ARM64' } else { 'x64' }
& $cmake -S $PSScriptRoot -B $build -A $platform
if ($LASTEXITCODE) { throw "Cannot configure whisper.cpp bridge for $Architecture (Visual Studio C++ tools required)." }
& $cmake --build $build --config Release --target RedVoiceWhisper
if ($LASTEXITCODE) { throw "Cannot build whisper.cpp bridge for $Architecture." }
Copy-Item -LiteralPath (Join-Path $build 'Release/RedVoiceWhisper.dll') -Destination (Join-Path $out 'RedVoiceWhisper.dll') -Force
