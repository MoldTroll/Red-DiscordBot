#requires -Version 5.1
function Invoke-VoiceBuild {
    param(
        [Parameter(Mandatory)][string] $Executable,
        [Parameter(Mandatory)][string[]] $Arguments
    )
    $ib = (Get-Command IBConsole.exe -CommandType Application -ErrorAction Stop).Source
    $program = (Get-Command $Executable -CommandType Application -ErrorAction Stop).Source
    $parts = foreach ($item in @($program) + $Arguments) {
        if ($item.Contains('"')) { throw 'Invalid compiler argument.' }
        if ($item -match '\s') { '"' + $item + '"' } else { $item }
    }
    & $ib ('/Command=' + ($parts -join ' ')) '/NoLogo' '/ShowAgent'
    # 최초 구성 때 컴파일러 탐색용 하위 작업만 실패해도 IBConsole이 1을 반환한다.
    # 캐시를 사용한 구성도 Incredibuild에서 성공해야 실제 빌드를 시작한다.
    if ($LASTEXITCODE -eq 1 -and $Arguments[0] -eq '-S' -and
        (Test-Path -LiteralPath (Join-Path $Arguments[3] 'CMakeCache.txt'))) {
        & $ib ('/Command=' + ($parts -join ' ')) '/NoLogo' '/ShowAgent'
    }
    if ($LASTEXITCODE -ne 0) { throw "Incredibuild failed ($LASTEXITCODE): $Executable" }
}

function Get-VoiceCMake {
    $cmake = Get-Command cmake.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source
    if (-not $cmake) {
        $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio/Installer/vswhere.exe'
        $cmake = & $vswhere -latest -products '*' -find 'Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin\cmake.exe' | Select-Object -First 1
    }
    if (-not $cmake) { throw 'Install Visual Studio C++ tools, Windows SDK and CMake for Windows.' }
    return $cmake
}
